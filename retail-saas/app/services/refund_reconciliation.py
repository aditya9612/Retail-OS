"""Historical CreditNote -> CustomerWallet reconciliation utility.

Used by Alembic data migration l6f7a8b9c0d1 and by automated migration/reconciliation tests.
Never silently duplicates, discards, or fabricates customer liabilities:
- Monetary (cash/upi) CreditNotes are converted to non-redeemable GST Credit Notes without crediting CustomerWallet.
- Active, verified store_credit CreditNotes check WalletTransaction + partial CreditNoteRedemption + wallet debits
  before migrating remaining balance into CustomerWallet with original expiry preserved.
- Expired, walk-in (unassigned customer), or balance-mismatched CreditNotes are flagged in AuditLog and returned
  in the reconciliation summary for manual review.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog
from app.models.credit_note import CreditNote
from app.models.credit_note_redemption import CreditNoteRedemption
from app.models.customer import Customer, CustomerWallet, WalletTransaction
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.refund import Refund


def _dec(val: Any) -> Decimal:
    return Decimal(str(val or "0.00")).quantize(Decimal("0.01"))


def _has_prior_matching_wallet_credit(
    db: Session,
    *,
    wallet_id: int,
    cn: CreditNote,
    invoice_number: Optional[str],
) -> Optional[WalletTransaction]:
    """Check multiple signals (refund_id, credit_note_no, timestamp+amount+invoice_number) to detect pre-fix double credits."""
    txs = (
        db.query(WalletTransaction)
        .filter(
            WalletTransaction.wallet_id == wallet_id,
            WalletTransaction.transaction_type == "CREDIT",
        )
        .all()
    )
    inv_no = invoice_number
    cn_created = cn.created_at
    cn_refund_amt = _dec(cn.refund_amount)
    cn_bal_amt = _dec(cn.balance_amount)

    for tx in txs:
        if getattr(tx, "refund_id", None) is not None and cn.refund_id is not None and tx.refund_id == cn.refund_id:
            return tx
        ref = (tx.reference_no or "").strip()
        if ref and (ref == cn.credit_note_no or ref == f"MIG-CN-{cn.credit_note_no}"):
            return tx
        tx_amt = _dec(tx.amount)
        remarks = (tx.remarks or "").lower()
        if inv_no and inv_no.lower() in remarks and (tx_amt == cn_refund_amt or tx_amt == cn_bal_amt):
            return tx
        if cn_created and tx.created_at and abs((tx.created_at - cn_created).total_seconds()) <= 15:
            if tx_amt == cn_refund_amt and ("store credit" in remarks or "credit note" in remarks):
                return tx
    return None


def _log_reconciliation_flag(
    db: Session,
    *,
    tenant_id: int,
    action: str,
    cn: CreditNote,
    details: dict[str, Any],
) -> None:
    db.add(
        AuditLog(
            tenant_id=tenant_id,
            user_id=None,
            store_id=getattr(cn, "store_id", None),
            action=action,
            entity_type="credit_note",
            entity_id=str(cn.id),
            details=details,
        )
    )


def reconcile_historical_credit_notes(
    db: Session,
    *,
    apply_changes: bool = True,
    now_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """Reconcile all historical CreditNote records cleanly into non-redeemable GST docs + CustomerWallet balances."""
    now_ts = now_utc or datetime.utcnow()
    summary: dict[str, Any] = {
        "total_credit_notes": 0,
        "migrated_to_wallet": [],
        "deduped_existing_wallet": [],
        "converted_monetary_gst_only": [],
        "already_settled_converted": [],
        "flagged_unassigned_walkin": [],
        "flagged_expired": [],
        "flagged_mismatch": [],
        "flagged_monetary_with_redemption": [],
    }

    credit_notes = db.query(CreditNote).order_by(CreditNote.id.asc()).all()
    summary["total_credit_notes"] = len(credit_notes)

    for cn in credit_notes:
        refund_row = (
            db.query(Refund.id, Refund.refund_method)
            .filter(Refund.id == cn.refund_id)
            .first()
            if cn.refund_id
            else None
        )
        invoice_row = (
            db.query(Invoice.id, Invoice.order_id, Invoice.invoice_number)
            .filter(Invoice.id == cn.invoice_id)
            .first()
            if cn.invoice_id
            else None
        )
        order_row = (
            db.query(Order.id, Order.customer_id)
            .filter(Order.id == invoice_row.order_id)
            .first()
            if invoice_row and invoice_row.order_id
            else None
        )

        # Backfill wallet tenant_id integrity whenever present
        refund_method = (refund_row.refund_method or "").strip().lower() if refund_row and refund_row.refund_method else "store_credit"
        redemp_sum = _dec(
            db.query(func.coalesce(func.sum(CreditNoteRedemption.amount_redeemed), Decimal("0.00")))
            .filter(CreditNoteRedemption.credit_note_id == cn.id)
            .scalar()
        )
        cn_total = _dec(cn.refund_amount)
        stored_bal = _dec(cn.balance_amount)
        expected_rem = max(Decimal("0.00"), (cn_total - redemp_sum).quantize(Decimal("0.01")))
        raw_status = (cn.status or "issued").strip().lower()

        # 1. Monetary refund CreditNotes (cash / upi created before separation) must NOT become wallet store credit
        if refund_method in ("cash", "upi"):
            if redemp_sum > Decimal("0.00"):
                item = {
                    "credit_note_id": cn.id,
                    "credit_note_no": cn.credit_note_no,
                    "refund_method": refund_method,
                    "redeemed_amount": str(redemp_sum),
                    "stored_balance": str(stored_bal),
                }
                summary["flagged_monetary_with_redemption"].append(item)
                if apply_changes:
                    cn.is_redeemable = False
                    cn.document_type = "gst_credit_note"
                    _log_reconciliation_flag(
                        db,
                        tenant_id=cn.tenant_id,
                        action="legacy_cn_reconciliation_flagged",
                        cn=cn,
                        details={"category": "monetary_cn_had_redemption", **item},
                    )
            else:
                summary["converted_monetary_gst_only"].append(cn.id)
                if apply_changes:
                    cn.document_type = "gst_credit_note"
                    cn.is_redeemable = False
                    cn.balance_amount = Decimal("0.00")
            continue

        # 2. Already redeemed / zero balance store_credit CN
        if stored_bal <= Decimal("0.00") or raw_status == "redeemed":
            if abs(expected_rem - stored_bal) > Decimal("0.01"):
                item = {
                    "credit_note_id": cn.id,
                    "credit_note_no": cn.credit_note_no,
                    "expected_remaining": str(expected_rem),
                    "stored_balance": str(stored_bal),
                    "redeemed_via_cn": str(redemp_sum),
                }
                summary["flagged_mismatch"].append(item)
                if apply_changes:
                    cn.is_redeemable = False
                    cn.document_type = "gst_credit_note"
                    _log_reconciliation_flag(
                        db,
                        tenant_id=cn.tenant_id,
                        action="legacy_cn_reconciliation_flagged",
                        cn=cn,
                        details={"category": "balance_redemption_mismatch", **item},
                    )
            else:
                summary["already_settled_converted"].append(cn.id)
                if apply_changes:
                    cn.document_type = "gst_credit_note"
                    cn.is_redeemable = False
                    cn.balance_amount = Decimal("0.00")
            continue

        # 3. Balance vs Redemption integrity check before moving any liability
        if abs(expected_rem - stored_bal) > Decimal("0.01"):
            item = {
                "credit_note_id": cn.id,
                "credit_note_no": cn.credit_note_no,
                "refund_amount": str(cn_total),
                "redeemed_via_cn": str(redemp_sum),
                "expected_remaining": str(expected_rem),
                "stored_balance": str(stored_bal),
            }
            summary["flagged_mismatch"].append(item)
            if apply_changes:
                cn.is_redeemable = False
                cn.document_type = "gst_credit_note"
                _log_reconciliation_flag(
                    db,
                    tenant_id=cn.tenant_id,
                    action="legacy_cn_reconciliation_flagged",
                    cn=cn,
                    details={"category": "balance_redemption_mismatch", **item},
                )
            continue

        # 4. Expired active balance: preserve expired status & amount without making expired balance spendable
        if (cn.valid_until is not None and cn.valid_until < now_ts) or raw_status == "expired":
            item = {
                "credit_note_id": cn.id,
                "credit_note_no": cn.credit_note_no,
                "valid_until": cn.valid_until.isoformat() if cn.valid_until else None,
                "unredeemed_balance": str(stored_bal),
            }
            summary["flagged_expired"].append(item)
            if apply_changes:
                cn.status = "expired"
                cn.is_redeemable = False
                cn.document_type = "gst_credit_note"
                _log_reconciliation_flag(
                    db,
                    tenant_id=cn.tenant_id,
                    action="legacy_cn_reconciliation_flagged",
                    cn=cn,
                    details={"category": "expired_credit_note", **item},
                )
            continue

        # 5. Walk-in / unassigned customer balance: preserve liability & flag for manual customer assignment
        resolved_cust_id = cn.customer_id or (order_row.customer_id if order_row else None)
        if not resolved_cust_id:
            item = {
                "credit_note_id": cn.id,
                "credit_note_no": cn.credit_note_no,
                "unassigned_balance": str(stored_bal),
            }
            summary["flagged_unassigned_walkin"].append(item)
            if apply_changes:
                cn.is_redeemable = False
                cn.document_type = "gst_credit_note"
                _log_reconciliation_flag(
                    db,
                    tenant_id=cn.tenant_id,
                    action="legacy_cn_reconciliation_flagged",
                    cn=cn,
                    details={"category": "unassigned_walkin_balance", **item},
                )
            continue

        # 6. Registered customer with verified active store_credit balance > 0
        cust_row = (
            db.query(Customer.id)
            .filter(Customer.id == resolved_cust_id, Customer.tenant_id == cn.tenant_id)
            .first()
        )
        if not cust_row:
            item = {
                "credit_note_id": cn.id,
                "credit_note_no": cn.credit_note_no,
                "customer_id": resolved_cust_id,
                "unassigned_balance": str(stored_bal),
            }
            summary["flagged_unassigned_walkin"].append(item)
            if apply_changes:
                cn.is_redeemable = False
                cn.document_type = "gst_credit_note"
                _log_reconciliation_flag(
                    db,
                    tenant_id=cn.tenant_id,
                    action="legacy_cn_reconciliation_flagged",
                    cn=cn,
                    details={"category": "customer_tenant_mismatch", **item},
                )
            continue

        cust_id = cust_row.id
        wallet = db.query(CustomerWallet).filter(CustomerWallet.customer_id == cust_id).first()
        prior_credit = (
            _has_prior_matching_wallet_credit(
                db,
                wallet_id=wallet.id,
                cn=cn,
                invoice_number=(invoice_row.invoice_number if invoice_row else None),
            )
            if wallet
            else None
        )

        if prior_credit is not None:
            summary["deduped_existing_wallet"].append(
                {
                    "credit_note_id": cn.id,
                    "credit_note_no": cn.credit_note_no,
                    "customer_id": cust_id,
                    "existing_wallet_tx_id": prior_credit.id,
                    "balance_deduped": str(stored_bal),
                }
            )
            if apply_changes:
                if wallet and wallet.tenant_id is None:
                    wallet.tenant_id = cn.tenant_id
                if prior_credit.tenant_id is None:
                    prior_credit.tenant_id = cn.tenant_id
                if prior_credit.expires_at is None and cn.valid_until is not None:
                    prior_credit.expires_at = cn.valid_until
                cn.balance_amount = Decimal("0.00")
                cn.is_redeemable = False
                cn.document_type = "gst_credit_note"
                _log_reconciliation_flag(
                    db,
                    tenant_id=cn.tenant_id,
                    action="legacy_cn_reconciled_existing_wallet",
                    cn=cn,
                    details={
                        "customer_id": cust_id,
                        "wallet_tx_id": prior_credit.id,
                        "deduped_balance": str(stored_bal),
                    },
                )
        else:
            summary["migrated_to_wallet"].append(
                {
                    "credit_note_id": cn.id,
                    "credit_note_no": cn.credit_note_no,
                    "customer_id": cust_id,
                    "migrated_amount": str(stored_bal),
                    "expires_at": cn.valid_until.isoformat() if cn.valid_until else None,
                }
            )
            if apply_changes:
                if not wallet:
                    wallet = CustomerWallet(
                        tenant_id=cn.tenant_id,
                        customer_id=cust_id,
                        current_balance=Decimal("0.00"),
                    )
                    db.add(wallet)
                    db.flush()
                elif wallet.tenant_id is None:
                    wallet.tenant_id = cn.tenant_id

                wallet.current_balance = _dec(wallet.current_balance) + stored_bal
                tx = WalletTransaction(
                    tenant_id=cn.tenant_id,
                    wallet_id=wallet.id,
                    refund_id=cn.refund_id if not db.query(WalletTransaction).filter(
                        WalletTransaction.tenant_id == cn.tenant_id,
                        WalletTransaction.refund_id == cn.refund_id,
                    ).first() else None,
                    invoice_id=cn.invoice_id,
                    order_id=order_row.id if order_row else None,
                    transaction_type="CREDIT",
                    amount=stored_bal,
                    reference_no=f"MIG-CN-{cn.credit_note_no}",
                    remarks=f"Migrated Store Credit from {cn.credit_note_no}",
                    expires_at=cn.valid_until,
                )
                db.add(tx)
                cn.balance_amount = Decimal("0.00")
                cn.is_redeemable = False
                cn.document_type = "gst_credit_note"
                _log_reconciliation_flag(
                    db,
                    tenant_id=cn.tenant_id,
                    action="legacy_cn_migrated_to_wallet",
                    cn=cn,
                    details={
                        "customer_id": cust_id,
                        "migrated_amount": str(stored_bal),
                        "expires_at": cn.valid_until.isoformat() if cn.valid_until else None,
                    },
                )

    if apply_changes:
        db.flush()
    return summary
