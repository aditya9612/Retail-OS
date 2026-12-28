"""reconcile historical credit note balances to customer wallets and separate idempotency from bank references

Revision ID: l6f7a8b9c0d1
Revises: k6a7b8c9d0e1
Create Date: 2026-12-23

"""
from decimal import Decimal
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.orm import Session


revision: str = "l6f7a8b9c0d1"
down_revision: Union[str, None] = "k6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    # 1. Legacy BillingService.create_refund stored idempotency_key inside refunds.refund_reference.
    #    Move ONLY non-UTR / non-gateway idempotency tokens into refunds.idempotency_key so existing
    #    UPI/bank UTRs and gateway refund references are NEVER overwritten or cleared.
    bind.execute(
        sa.text(
            """
            UPDATE refunds
            SET idempotency_key = refund_reference,
                refund_reference = NULL
            WHERE refund_reference IS NOT NULL
              AND refund_reference <> ''
              AND idempotency_key IS NULL
              AND gateway_refund_id IS NULL
              AND settled_at IS NULL
              AND LOWER(COALESCE(refund_method, '')) <> 'upi'
              AND UPPER(refund_reference) NOT LIKE 'UTR%'
              AND UPPER(refund_reference) NOT LIKE 'RRN%'
              AND LOWER(refund_reference) NOT LIKE 'rfnd_%'
              AND LOWER(refund_reference) NOT LIKE 'pay_%'
              AND UPPER(refund_reference) NOT LIKE 'REF_%'
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE refunds
            SET refund_status = CASE
                WHEN LOWER(status) = 'approved' THEN 'completed'
                WHEN LOWER(status) = 'rejected' THEN 'rejected'
                ELSE 'awaiting_approval'
            END
            WHERE refund_status IS NULL
            """
        )
    )
    refund_cols = {c["name"] for c in sa.inspect(bind).get_columns("refunds")}
    settled_expr = "COALESCE(updated_at, created_at)" if "updated_at" in refund_cols else "created_at"
    bind.execute(
        sa.text(
            f"""
            UPDATE refunds
            SET settled_at = {settled_expr}
            WHERE LOWER(status) = 'approved'
              AND LOWER(COALESCE(refund_status, 'completed')) = 'completed'
              AND settled_at IS NULL
            """
        )
    )

    # 2. Backfill tenant_id on customer_wallets and wallet_transactions cleanly from customers
    session = Session(bind=bind)
    try:
        from app.models.customer import Customer, CustomerWallet, WalletTransaction
        from app.models.credit_note import CreditNote
        from app.services.refund_reconciliation import reconcile_historical_credit_notes

        wallets = session.query(CustomerWallet).filter(CustomerWallet.tenant_id.is_(None)).all()
        cust_tenant_map = {
            cid: tid for cid, tid in session.query(Customer.id, Customer.tenant_id).all()
        }
        wallet_tenant_map = {}
        for w in wallets:
            tid = cust_tenant_map.get(w.customer_id)
            if tid is not None:
                w.tenant_id = tid
                wallet_tenant_map[w.id] = tid
        session.flush()

        for w in session.query(CustomerWallet).all():
            if w.tenant_id is not None:
                wallet_tenant_map[w.id] = w.tenant_id

        txs = session.query(WalletTransaction).filter(WalletTransaction.tenant_id.is_(None)).all()
        for tx in txs:
            tid = wallet_tenant_map.get(tx.wallet_id)
            if tid is not None:
                tx.tenant_id = tid
        session.flush()

        # 3. Reconcile legacy redeemable Credit Notes -> CustomerWallet cleanly (deduped & audit-logged)
        reconcile_historical_credit_notes(session, apply_changes=True)
        session.flush()
    finally:
        session.close()


def downgrade() -> None:
    bind = op.get_bind()
    session = Session(bind=bind)
    try:
        from app.models.credit_note import CreditNote
        from app.models.customer import CustomerWallet, WalletTransaction

        # Reverse only balances explicitly created by MIG-CN-* backfill, blocking unsafe rollback
        # if post-migration wallet debits have already consumed migrated funds.
        mig_txs = (
            session.query(WalletTransaction)
            .filter(
                WalletTransaction.transaction_type == "CREDIT",
                WalletTransaction.reference_no.like("MIG-CN-%"),
            )
            .all()
        )
        wallet_totals: dict[int, Decimal] = {}
        for tx in mig_txs:
            amt = Decimal(str(tx.amount or "0.00")).quantize(Decimal("0.01"))
            wallet_totals[tx.wallet_id] = wallet_totals.get(tx.wallet_id, Decimal("0.00")) + amt

        for w_id, total_mig in wallet_totals.items():
            wallet = session.query(CustomerWallet).filter(CustomerWallet.id == w_id).first()
            cur_bal = Decimal(str(wallet.current_balance or "0.00")).quantize(Decimal("0.01")) if wallet is not None else Decimal("0.00")
            if wallet is None or cur_bal + Decimal("0.01") < total_mig:
                raise RuntimeError(
                    f"Cannot automatically downgrade l6f7a8b9c0d1: wallet #{w_id} balance ({cur_bal}) is below "
                    f"migrated store credit ({total_mig}) because post-migration debits already occurred"
                )

        for tx in mig_txs:
            cn_no = (tx.reference_no or "").replace("MIG-CN-", "", 1)
            amt = Decimal(str(tx.amount or "0.00")).quantize(Decimal("0.01"))
            wallet = session.query(CustomerWallet).filter(CustomerWallet.id == tx.wallet_id).first()
            if wallet is not None:
                wallet.current_balance = max(
                    Decimal("0.00"),
                    Decimal(str(wallet.current_balance or "0.00")).quantize(Decimal("0.01")) - amt,
                )
            cn = (
                session.query(CreditNote)
                .filter(CreditNote.credit_note_no == cn_no, CreditNote.tenant_id == tx.tenant_id)
                .first()
            )
            if cn is not None:
                cn.balance_amount = Decimal(str(cn.balance_amount or "0.00")).quantize(Decimal("0.01")) + amt
                cn.is_redeemable = True
            session.delete(tx)
        session.flush()
    finally:
        session.close()
