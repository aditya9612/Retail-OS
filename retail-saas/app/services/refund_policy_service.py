from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.exceptions import AppException, ForbiddenException, NotFoundException
from app.core.security import is_tenant_wide_authorized, resolve_authorized_store_id, resolve_effective_store_id
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.payment import Payment
from app.models.tenant import Tenant
from app.models.user import User


DEFAULT_REFUND_POLICY: dict[str, Any] = {
    "allowed_refund_methods": ["cash", "upi", "store_credit"],
    "prefer_original_payment_method": True,
    "allow_alternative_methods": True,
    "allow_cash_for_upi_orders": False,
    "allow_cash_for_card_orders": False,
    "allow_cash_for_store_credit_orders": False,
    "allow_upi_for_store_credit_orders": False,
    "allow_store_credit_for_upi_orders": True,
    "allow_upi_for_cash_orders": False,
    "max_cash_refund_amount": None,
    "require_approval": True,
    "auto_approve_below_amount": None,
    "require_customer_consent_for_store_credit": True,
    "require_customer_consent_for_alternative_method": True,
    "store_credit_validity_days": 90,
}


def _normalize_payment_group(mode: Optional[str]) -> Optional[str]:
    m = (mode or "").strip().lower()
    if not m or m == "split":
        return None
    if m == "cash":
        return "cash"
    if m in {"upi", "qr", "net_banking", "bank_transfer"}:
        return "upi"
    if m in {"card", "credit_card", "debit_card"}:
        return "card"
    if m in {"wallet", "store_credit"}:
        return "store_credit"
    if m in {"credit", "khata", "customer_credit"}:
        return "credit"
    return m


class RefundPolicyService:
    def __init__(self, db: Session):
        self.db = db

    def get_policy(
        self,
        tenant_id: int,
        *,
        store_id: Optional[int] = None,
        user: Optional[User] = None,
    ) -> dict[str, Any]:
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view refund policy for another store",
            )
            if user is not None
            else store_id
        )

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        raw_settings = tenant.settings if isinstance(tenant.settings, dict) else {}
        cfg: dict[str, Any] = dict(DEFAULT_REFUND_POLICY)
        global_cfg = raw_settings.get("refund_policy")
        if isinstance(global_cfg, dict):
            cfg.update(global_cfg)

        if effective_store_id is not None:
            by_store = raw_settings.get("refund_policy_by_store")
            if isinstance(by_store, dict) and str(effective_store_id) in by_store:
                store_override = by_store[str(effective_store_id)]
                if isinstance(store_override, dict):
                    cfg.update(store_override)

        max_cash = cfg.get("max_cash_refund_amount")
        auto_below = cfg.get("auto_approve_below_amount")
        val_days = cfg.get("store_credit_validity_days")
        allowed = cfg.get("allowed_refund_methods") or DEFAULT_REFUND_POLICY["allowed_refund_methods"]

        return {
            "allowed_refund_methods": list(dict.fromkeys(str(m).strip().lower() for m in allowed)),
            "prefer_original_payment_method": bool(cfg.get("prefer_original_payment_method", True)),
            "allow_alternative_methods": bool(cfg.get("allow_alternative_methods", True)),
            "allow_cash_for_upi_orders": bool(cfg.get("allow_cash_for_upi_orders", False)),
            "allow_cash_for_card_orders": bool(cfg.get("allow_cash_for_card_orders", False)),
            "allow_cash_for_store_credit_orders": bool(cfg.get("allow_cash_for_store_credit_orders", False)),
            "allow_upi_for_store_credit_orders": bool(cfg.get("allow_upi_for_store_credit_orders", False)),
            "allow_store_credit_for_upi_orders": bool(cfg.get("allow_store_credit_for_upi_orders", True)),
            "allow_upi_for_cash_orders": bool(cfg.get("allow_upi_for_cash_orders", False)),
            "max_cash_refund_amount": Decimal(str(max_cash)) if max_cash is not None else None,
            "require_approval": bool(cfg.get("require_approval", True)),
            "auto_approve_below_amount": Decimal(str(auto_below)) if auto_below is not None else None,
            "require_customer_consent_for_store_credit": bool(
                cfg.get("require_customer_consent_for_store_credit", True)
            ),
            "require_customer_consent_for_alternative_method": bool(
                cfg.get("require_customer_consent_for_alternative_method", True)
            ),
            "store_credit_validity_days": int(val_days) if val_days is not None else None,
            "store_id": effective_store_id,
            "statutory_gst_credit_note_enforced": True,
        }

    def update_policy(
        self,
        tenant_id: int,
        data: Any,
        *,
        user: Optional[User] = None,
    ) -> dict[str, Any]:
        target_store_id = getattr(data, "store_id", None)
        if user is not None:
            if target_store_id is None:
                if not is_tenant_wide_authorized(user, self.db):
                    raise ForbiddenException("Access denied: tenant-wide refund policy requires multi-store access")
            else:
                target_store_id = resolve_authorized_store_id(
                    self.db,
                    user,
                    target_store_id,
                    allow_tenant_default=False,
                    cross_store_msg="Access denied: cannot update refund policy for another store",
                )

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        settings_dict = dict(tenant.settings) if isinstance(tenant.settings, dict) else {}
        payload = data.model_dump(exclude_unset=True)
        payload.pop("store_id", None)

        serializable = {
            k: (str(v) if isinstance(v, Decimal) else v)
            for k, v in payload.items()
        }

        if target_store_id is not None:
            by_store = dict(settings_dict.get("refund_policy_by_store") or {})
            store_cfg = dict(by_store.get(str(target_store_id)) or {})
            store_cfg.update(serializable)
            by_store[str(target_store_id)] = store_cfg
            settings_dict["refund_policy_by_store"] = by_store
        else:
            global_cfg = dict(settings_dict.get("refund_policy") or {})
            global_cfg.update(serializable)
            settings_dict["refund_policy"] = global_cfg

        tenant.settings = settings_dict
        flag_modified(tenant, "settings")
        self.db.commit()
        self.db.refresh(tenant)

        return self.get_policy(tenant_id, store_id=target_store_id, user=user)

    def resolve_original_payment_groups(self, tenant_id: int, invoice: Invoice, order: Optional[Order]) -> set[str]:
        """Collect normalized payment method groups from completed payments (falling back to order.payment_method)."""
        payments_q = self.db.query(Payment).filter(
            Payment.tenant_id == tenant_id,
            Payment.status.in_(["completed", "success", "paid"]),
        )
        if order is not None:
            payments = payments_q.filter(
                (Payment.invoice_id == invoice.id) | (Payment.order_id == order.id)
            ).all()
        else:
            payments = payments_q.filter(Payment.invoice_id == invoice.id).all()

        groups: set[str] = set()
        for p in payments:
            g = _normalize_payment_group(getattr(p, "payment_method", None))
            if g:
                groups.add(g)

        if not groups and order is not None:
            g = _normalize_payment_group(getattr(order, "payment_method", None))
            if g:
                groups.add(g)
        return groups

    def validate_refund_against_policy(
        self,
        tenant_id: int,
        *,
        invoice: Invoice,
        order: Optional[Order],
        refund_method: str,
        refund_amount: Decimal,
        customer_id: Optional[int],
        customer_consent: bool,
        user: Optional[User] = None,
    ) -> dict[str, Any]:
        store_id = invoice.store_id or (order.store_id if order else None)
        policy = self.get_policy(tenant_id, store_id=store_id, user=None)
        method_norm = (refund_method or "").strip().lower()

        if method_norm not in policy["allowed_refund_methods"]:
            raise AppException(
                f"Refund method '{method_norm}' is disabled by store/tenant refund policy",
                status_code=422,
            )

        if method_norm == "store_credit":
            if not customer_id:
                raise AppException(
                    "Store Credit requires a registered customer; please register the walk-in customer before issuing Store Credit",
                    status_code=422,
                )
            if policy["require_customer_consent_for_store_credit"] and not customer_consent:
                raise AppException(
                    "Explicit customer consent is required to issue redeemable Store Credit",
                    status_code=422,
                )

        if method_norm == "cash" and policy["max_cash_refund_amount"] is not None:
            cap = Decimal(str(policy["max_cash_refund_amount"]))
            if refund_amount > cap:
                raise AppException(
                    f"Cash refund amount ({refund_amount:.2f}) exceeds store policy cap ({cap:.2f})",
                    status_code=422,
                )

        orig_groups = self.resolve_original_payment_groups(tenant_id, invoice, order)
        if orig_groups:
            is_original_match = method_norm in orig_groups
            if not is_original_match:
                if policy["prefer_original_payment_method"] and not policy["allow_alternative_methods"]:
                    raise AppException(
                        f"Store policy requires refunding through original payment method(s): {sorted(orig_groups)}",
                        status_code=422,
                    )

                if "upi" in orig_groups and "cash" not in orig_groups:
                    if method_norm == "cash" and not policy["allow_cash_for_upi_orders"]:
                        raise AppException(
                            "Store refund policy does not allow cash refunds for UPI-paid orders without policy override",
                            status_code=422,
                        )
                    if method_norm == "store_credit" and not policy["allow_store_credit_for_upi_orders"]:
                        raise AppException(
                            "Store refund policy does not allow Store Credit refunds for UPI-paid orders",
                            status_code=422,
                        )

                if "card" in orig_groups and "cash" not in orig_groups:
                    if method_norm == "cash" and not policy["allow_cash_for_card_orders"]:
                        raise AppException(
                            "Store refund policy does not allow cash refunds for card-paid orders",
                            status_code=422,
                        )

                if orig_groups == {"cash"} and method_norm == "upi" and not policy["allow_upi_for_cash_orders"]:
                    raise AppException(
                        "Store refund policy does not allow UPI/bank refunds for cash-paid orders",
                        status_code=422,
                    )

                if "store_credit" in orig_groups:
                    if method_norm == "cash" and not policy["allow_cash_for_store_credit_orders"]:
                        raise AppException(
                            "Store refund policy does not allow cashing out Store Credit / wallet-funded purchases",
                            status_code=422,
                        )
                    if method_norm == "upi" and not policy["allow_upi_for_store_credit_orders"]:
                        raise AppException(
                            "Store refund policy does not allow UPI/bank payouts for Store Credit / wallet-funded purchases",
                            status_code=422,
                        )

                if policy["require_customer_consent_for_alternative_method"] and not customer_consent:
                    raise AppException(
                        "Customer consent is required when using an alternative refund method different from original payment",
                        status_code=422,
                    )

        # Prevent cashing out Store Credit / wallet funds on split payments beyond actual monetary tender collected
        if method_norm in ("cash", "upi"):
            payments_q = self.db.query(Payment).filter(
                Payment.tenant_id == tenant_id,
                Payment.status.in_(["completed", "success", "paid"]),
            )
            if order is not None:
                pmt_rows = payments_q.filter((Payment.invoice_id == invoice.id) | (Payment.order_id == order.id)).all()
            else:
                pmt_rows = payments_q.filter(Payment.invoice_id == invoice.id).all()
            if pmt_rows:
                wallet_paid = sum(
                    (Decimal(str(p.amount or 0)) for p in pmt_rows if _normalize_payment_group(p.payment_method) == "store_credit"),
                    Decimal("0.00"),
                )
                monetary_paid = sum(
                    (Decimal(str(p.amount or 0)) for p in pmt_rows if _normalize_payment_group(p.payment_method) != "store_credit"),
                    Decimal("0.00"),
                )
                allow_wallet_cashout = (
                    policy["allow_cash_for_store_credit_orders"]
                    if method_norm == "cash"
                    else policy["allow_upi_for_store_credit_orders"]
                )
                if wallet_paid > Decimal("0.00") and not allow_wallet_cashout:
                    from sqlalchemy import and_, func, or_
                    from app.models.refund import Refund
                    prior_monetary_refunded = Decimal(
                        str(
                            self.db.query(func.coalesce(func.sum(Refund.refund_amount), 0))
                            .filter(
                                Refund.tenant_id == tenant_id,
                                Refund.invoice_id == invoice.id,
                                func.lower(Refund.refund_method).in_(["cash", "upi"]),
                                or_(
                                    func.lower(Refund.status) == "pending",
                                    and_(
                                        func.lower(Refund.status) == "approved",
                                        func.coalesce(func.lower(Refund.refund_status), "completed") != "failed",
                                    ),
                                ),
                            )
                            .scalar()
                            or 0
                        )
                    )
                    if prior_monetary_refunded + refund_amount > monetary_paid:
                        raise AppException(
                            f"Monetary refund ({prior_monetary_refunded + refund_amount:.2f}) exceeds non-wallet paid amount ({monetary_paid:.2f}); refund wallet portion to Store Credit",
                            status_code=422,
                        )

        return policy
