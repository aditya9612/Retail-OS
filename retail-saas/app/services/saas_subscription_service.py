from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from dateutil.relativedelta import relativedelta
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.exceptions import (
    AppException,
    ConflictException,
    NotFoundException,
)
from app.models.saas_billing import SaaSPlan, SaaSSubscription
from app.models.tenant import Tenant


CURRENT_SUBSCRIPTION_STATUSES = ["trialing", "active", "past_due"]

STATUS_PROJECTION_MAP = {
    "trialing": "trial",
    "active": "active",
    "past_due": "past_due",
    "cancelled": "cancelled",
    "expired": "expired",
}


class SaaSSubscriptionService:
    def __init__(self, db: Session):
        self.db = db

    def get_current_subscription(
        self,
        tenant_id: int,
    ) -> Optional[SaaSSubscription]:
        """
        Retrieve the current active, trialing, or past_due subscription for a tenant.
        Historical states (cancelled, expired) are not returned.
        Checks authoritative Tenant.current_subscription_id first, then deterministic fallback.
        """
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if tenant and tenant.current_subscription_id:
            sub = (
                self.db.query(SaaSSubscription)
                .filter(
                    SaaSSubscription.id == tenant.current_subscription_id,
                    SaaSSubscription.tenant_id == tenant_id,
                    SaaSSubscription.status.in_(CURRENT_SUBSCRIPTION_STATUSES),
                )
                .first()
            )
            if sub:
                return sub

        return (
            self.db.query(SaaSSubscription)
            .filter(
                SaaSSubscription.tenant_id == tenant_id,
                SaaSSubscription.status.in_(CURRENT_SUBSCRIPTION_STATUSES),
            )
            .order_by(
                SaaSSubscription.created_at.desc(),
                SaaSSubscription.id.desc(),
            )
            .first()
        )

    def get_latest_subscription(
        self,
        tenant_id: int,
    ) -> Optional[SaaSSubscription]:
        """
        Retrieve the latest authoritative subscription for a tenant,
        regardless of status (trialing, active, past_due, cancelled, expired).
        Uses deterministic ordering: created_at DESC, id DESC.
        """
        return (
            self.db.query(SaaSSubscription)
            .filter(SaaSSubscription.tenant_id == tenant_id)
            .order_by(
                SaaSSubscription.created_at.desc(),
                SaaSSubscription.id.desc(),
            )
            .first()
        )

    def resolve_plan(
        self,
        plan_id: Optional[int] = None,
        plan_code: Optional[str] = None,
    ) -> SaaSPlan:
        """
        Resolves an authoritative active SaaSPlan.
        - If both plan_id and plan_code are provided, verifies they resolve to the same plan.
        - If neither is provided, resolves the default active plan with code 'basic'.
        - Validates that the plan exists and is active.
        """
        plan_by_id: Optional[SaaSPlan] = None
        plan_by_code: Optional[SaaSPlan] = None

        if plan_id is not None:
            plan_by_id = (
                self.db.query(SaaSPlan)
                .filter(SaaSPlan.id == plan_id)
                .first()
            )
            if not plan_by_id:
                raise NotFoundException(f"SaaS Plan with id {plan_id} not found")
            if not plan_by_id.is_active:
                raise AppException(f"SaaS Plan '{plan_by_id.name}' is inactive")

        if plan_code is not None:
            clean_code = plan_code.strip().lower()
            plan_by_code = (
                self.db.query(SaaSPlan)
                .filter(func.lower(SaaSPlan.code) == clean_code)
                .first()
            )
            if not plan_by_code:
                raise NotFoundException(f"SaaS Plan with code '{plan_code}' not found")
            if not plan_by_code.is_active:
                raise AppException(f"SaaS Plan '{plan_by_code.name}' is inactive")

        # Conflict check if both provided
        if plan_by_id is not None and plan_by_code is not None:
            if plan_by_id.id != plan_by_code.id:
                raise ConflictException(
                    f"Plan ID ({plan_id}) and Plan code ('{plan_code}') resolve to different plans"
                )
            return plan_by_id

        if plan_by_id is not None:
            return plan_by_id

        if plan_by_code is not None:
            return plan_by_code

        # Default plan fallback: active plan with code 'basic'
        default_plan = (
            self.db.query(SaaSPlan)
            .filter(
                func.lower(SaaSPlan.code) == "basic",
                SaaSPlan.is_active.is_(True),
            )
            .first()
        )
        if not default_plan:
            raise NotFoundException("Active default SaaS plan ('basic') not found")

        return default_plan

    def sync_tenant_projection(
        self,
        subscription: SaaSSubscription,
    ) -> None:
        """
        Synchronizes legacy projection columns on the Tenant model:
        - tenant.plan = plan.code
        - tenant.subscription_status = legacy-mapped status ('trial', 'active', etc.)
        - tenant.subscription_end_date = subscription.current_period_end
        """
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == subscription.tenant_id)
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {subscription.tenant_id} not found")

        plan = (
            self.db.query(SaaSPlan)
            .filter(SaaSPlan.id == subscription.plan_id)
            .first()
        )
        if not plan:
            raise NotFoundException(f"SaaS Plan {subscription.plan_id} not found")

        legacy_status = STATUS_PROJECTION_MAP.get(
            subscription.status,
            subscription.status,
        )

        tenant.plan = plan.code
        tenant.subscription_status = legacy_status
        tenant.subscription_end_date = subscription.current_period_end

    def create_initial_subscription(
        self,
        tenant_id: int,
        plan_id: Optional[int] = None,
        plan_code: Optional[str] = None,
    ) -> SaaSSubscription:
        """
        Creates an initial subscription for a tenant within the caller's transaction boundary.
        1. Locks tenant row using SELECT ... FOR UPDATE.
        2. Validates tenant exists.
        3. Enforces the One Current Subscription Rule using row locking.
        4. Resolves the active SaaS plan from saas_plans (never hardcoded).
        5. Snapshots plan pricing, interval, and currency into the subscription.
        6. Calculates dates and status (trialing if trial_days > 0, active if trial_days == 0).
        7. Synchronizes legacy tenant projection.
        8. Flushes changes to the shared session (does NOT commit or rollback).
        """
        # 1. Lock tenant row
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .with_for_update()
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {tenant_id} not found")

        # 2. Concurrency Safety: One Current Subscription Rule
        existing_sub = (
            self.db.query(SaaSSubscription)
            .filter(
                SaaSSubscription.tenant_id == tenant_id,
                SaaSSubscription.status.in_(CURRENT_SUBSCRIPTION_STATUSES),
            )
            .with_for_update()
            .first()
        )
        if existing_sub:
            raise ConflictException(
                f"Tenant {tenant_id} already has a current subscription (status: {existing_sub.status})"
            )

        # 3. Resolve active plan
        plan = self.resolve_plan(plan_id=plan_id, plan_code=plan_code)

        # 4. Calculate subscription dates and initial status
        start_date = datetime.utcnow()
        current_period_start = start_date

        if plan.trial_days > 0:
            status = "trialing"
            trial_end_date = start_date + timedelta(days=plan.trial_days)
            current_period_end = trial_end_date
        else:
            # Zero-trial plan: enters active immediately
            status = "active"
            trial_end_date = None
            if plan.billing_interval.strip().lower() == "yearly":
                current_period_end = start_date + relativedelta(years=1)
            else:
                current_period_end = start_date + relativedelta(months=1)

        # 5. Snapshot attributes and create subscription record
        subscription = SaaSSubscription(
            tenant_id=tenant.id,
            plan_id=plan.id,
            status=status,
            billing_interval=plan.billing_interval,
            unit_price=plan.price,
            currency=plan.currency,
            start_date=start_date,
            current_period_start=current_period_start,
            current_period_end=current_period_end,
            trial_end_date=trial_end_date,
            cancelled_at=None,
            cancel_at_period_end=False,
        )

        self.db.add(subscription)
        self.db.flush()

        tenant.current_subscription_id = subscription.id

        # 6. Synchronize legacy tenant projection
        self.sync_tenant_projection(subscription)
        self.db.flush()

        return subscription

    def cancel_subscription(
        self,
        tenant_id: int,
        cancel_at_period_end: bool = True,
        reason: Optional[str] = None,
    ) -> SaaSSubscription:
        """
        Cancels the tenant's current subscription.
        - Enforces tenant isolation via row-locking tenant and current subscription.
        - Normal scheduled cancellation:
            * sets cancel_at_period_end = True
            * sets cancelled_at = utcnow()
            * preserves status = active
            * maintains tenant projection active
        - Terminal subscriptions (cancelled, expired) cannot be cancelled (raises 400).
        - Idempotent: repeated calls safely return existing subscription without error.
        - Flushes changes to session (caller owns commit/rollback).
        """
        # Lock tenant
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .with_for_update()
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {tenant_id} not found")

        # Query and lock current subscription
        sub = (
            self.db.query(SaaSSubscription)
            .filter(SaaSSubscription.tenant_id == tenant_id)
            .order_by(
                SaaSSubscription.created_at.desc(),
                SaaSSubscription.id.desc(),
            )
            .with_for_update()
            .first()
        )
        if not sub:
            raise NotFoundException(f"No subscription found for tenant {tenant_id}")

        if sub.status in ("cancelled", "expired"):
            raise AppException(
                f"Cannot cancel a subscription that is already '{sub.status}'"
            )

        now = datetime.utcnow()
        if not sub.cancel_at_period_end:
            sub.cancel_at_period_end = True
            if sub.cancelled_at is None:
                sub.cancelled_at = now

        self.db.flush()
        self.sync_tenant_projection(sub)
        self.db.flush()

        return sub

    def change_plan(
        self,
        tenant_id: int,
        target_plan_id: int,
    ) -> dict:
        """
        Executes a plan change (upgrade or downgrade) according to frozen business decisions:
        - U1=B: Upgrade activates only after payment verification (sub.plan_id not changed now).
        - U2=A: Upgrade requires plan_upgrade invoice and UPI verification.
        - U3=B: No proration credit; charge target plan price.
        - D1=B: Downgrade scheduled at current_period_end (sub.scheduled_plan_id set).
        - D2=B: Downgrade preserves all existing resources.
        - S1=A: Same-plan request rejected with HTTP 400 client error.
        - Concurrency: Acquires exclusive SELECT ... FOR UPDATE on Tenant row.
        - Idempotency: Duplicate upgrade requests safely return the existing unpaid upgrade invoice.
        """
        # 1. Pessimistic lock on tenant row
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .with_for_update()
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {tenant_id} not found")

        # 2. Authoritative current subscription lookup
        if not tenant.current_subscription_id:
            raise AppException("Tenant has no authoritative subscription configured")

        sub = (
            self.db.query(SaaSSubscription)
            .filter(
                SaaSSubscription.id == tenant.current_subscription_id,
                SaaSSubscription.tenant_id == tenant_id,
            )
            .with_for_update()
            .first()
        )
        if not sub:
            raise NotFoundException(f"Current subscription {tenant.current_subscription_id} not found")

        if sub.status in ("cancelled", "expired"):
            raise AppException(f"Cannot change plan for a subscription in '{sub.status}' status")

        # 3. Validate target plan
        target_plan = (
            self.db.query(SaaSPlan)
            .filter(SaaSPlan.id == target_plan_id)
            .first()
        )
        if not target_plan:
            raise NotFoundException(f"SaaS Plan with id {target_plan_id} not found")
        if not target_plan.is_active:
            raise AppException(f"SaaS Plan '{target_plan.name}' is inactive")

        # 4. Frozen Rule S1: Reject same plan with client error
        if target_plan.id == sub.plan_id:
            raise AppException(f"Current subscription is already on plan '{target_plan.name}'")

        # 5. Determine Upgrade vs Downgrade based on price comparison
        is_upgrade = target_plan.price >= sub.unit_price

        if is_upgrade:
            # Upgrade flow (U1=B, U2=A, U3=B)
            from app.models.saas_billing import SaaSInvoice
            from app.services.saas_invoice_service import SaaSInvoiceService
            invoice_service = SaaSInvoiceService(self.db)

            # Idempotency check: see if an unpaid upgrade invoice exists
            existing_invoice = (
                self.db.query(SaaSInvoice)
                .filter(
                    SaaSInvoice.subscription_id == sub.id,
                    SaaSInvoice.tenant_id == tenant_id,
                    SaaSInvoice.billing_reason == "plan_upgrade",
                    SaaSInvoice.status == "unpaid",
                )
                .first()
            )

            if sub.pending_plan_id == target_plan.id and existing_invoice:
                # Idempotent return of existing pending upgrade & invoice
                invoice = existing_invoice
            else:
                # If there was a previous unpaid upgrade invoice for a different plan, cancel it
                if existing_invoice:
                    existing_invoice.status = "cancelled"

                # Store pending_plan_id without modifying sub.plan_id
                sub.pending_plan_id = target_plan.id
                # If there was a scheduled downgrade, clear it
                sub.scheduled_plan_id = None
                self.db.flush()

                # Create plan_upgrade invoice for target_plan.price
                invoice = invoice_service.create_invoice(
                    subscription_id=sub.id,
                    billing_reason="plan_upgrade",
                    amount=target_plan.price,
                    notes=f"Upgrade invoice to {target_plan.name} plan",
                    idempotent=False,
                )
                self.db.flush()

            return {
                "subscription_id": sub.id,
                "current_plan_id": sub.plan_id,
                "target_plan_id": target_plan.id,
                "change_type": "upgrade",
                "status": "pending_payment",
                "effective_timing": "after_payment_verification",
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "amount_due": invoice.total_amount,
                "currency": invoice.currency,
                "message": f"Upgrade to '{target_plan.name}' requested. Please complete payment for invoice {invoice.invoice_number} to activate.",
            }
        else:
            # Downgrade flow (D1=B, D2=B)
            from app.models.saas_billing import SaaSInvoice

            # If there was an unpaid upgrade invoice pending, cancel it
            existing_upgrade_invoice = (
                self.db.query(SaaSInvoice)
                .filter(
                    SaaSInvoice.subscription_id == sub.id,
                    SaaSInvoice.tenant_id == tenant_id,
                    SaaSInvoice.billing_reason == "plan_upgrade",
                    SaaSInvoice.status == "unpaid",
                )
                .first()
            )
            if existing_upgrade_invoice:
                existing_upgrade_invoice.status = "cancelled"

            sub.pending_plan_id = None
            sub.scheduled_plan_id = target_plan.id
            self.db.flush()

            period_end_str = sub.current_period_end.strftime("%Y-%m-%d")
            return {
                "subscription_id": sub.id,
                "current_plan_id": sub.plan_id,
                "target_plan_id": target_plan.id,
                "change_type": "downgrade",
                "status": "scheduled",
                "effective_timing": "period_end",
                "invoice_id": None,
                "invoice_number": None,
                "amount_due": None,
                "currency": None,
                "message": f"Downgrade to '{target_plan.name}' scheduled for the end of the current billing cycle ({period_end_str}).",
            }

    def cancel_pending_change(self, tenant_id: int) -> dict:
        """
        Cancels any pending upgrade or scheduled downgrade for the tenant's current subscription.
        - Enforces tenant isolation via SELECT ... FOR UPDATE.
        - Pending upgrade: clears pending_plan_id and marks unpaid plan_upgrade invoice cancelled.
        - Scheduled downgrade: clears scheduled_plan_id, preserving current active plan.
        """
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .with_for_update()
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {tenant_id} not found")

        if not tenant.current_subscription_id:
            raise AppException("Tenant has no authoritative subscription configured")

        sub = (
            self.db.query(SaaSSubscription)
            .filter(
                SaaSSubscription.id == tenant.current_subscription_id,
                SaaSSubscription.tenant_id == tenant_id,
            )
            .with_for_update()
            .first()
        )
        if not sub:
            raise NotFoundException(f"Current subscription {tenant.current_subscription_id} not found")

        from app.models.saas_billing import SaaSInvoice

        if sub.pending_plan_id is not None:
            sub.pending_plan_id = None
            # Cancel any unpaid upgrade invoice
            unpaid_upgrade_invoice = (
                self.db.query(SaaSInvoice)
                .filter(
                    SaaSInvoice.subscription_id == sub.id,
                    SaaSInvoice.tenant_id == tenant_id,
                    SaaSInvoice.billing_reason == "plan_upgrade",
                    SaaSInvoice.status == "unpaid",
                )
                .first()
            )
            if unpaid_upgrade_invoice:
                unpaid_upgrade_invoice.status = "cancelled"

            self.db.flush()
            return {
                "success": True,
                "message": "Pending plan upgrade has been cancelled.",
                "subscription_id": sub.id,
                "cancelled_change_type": "upgrade",
            }

        if sub.scheduled_plan_id is not None:
            sub.scheduled_plan_id = None
            self.db.flush()
            return {
                "success": True,
                "message": "Scheduled plan downgrade has been cancelled.",
                "subscription_id": sub.id,
                "cancelled_change_type": "downgrade",
            }

        raise AppException("No pending or scheduled plan change found for this subscription")

    def resume_subscription(self, tenant_id: int) -> SaaSSubscription:
        """
        Resumes a subscription that was scheduled for cancellation at period end
        (sets cancel_at_period_end=False and clears cancelled_at).
        """
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .with_for_update()
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {tenant_id} not found")

        sub = (
            self.db.query(SaaSSubscription)
            .filter(SaaSSubscription.tenant_id == tenant_id)
            .order_by(
                SaaSSubscription.created_at.desc(),
                SaaSSubscription.id.desc(),
            )
            .with_for_update()
            .first()
        )
        if not sub:
            raise NotFoundException(f"No subscription found for tenant {tenant_id}")

        if sub.status in ("cancelled", "expired"):
            raise AppException(
                f"Cannot resume a subscription that is already '{sub.status}'"
            )

        if sub.cancel_at_period_end:
            sub.cancel_at_period_end = False
            sub.cancelled_at = None
            self.db.flush()
            self.sync_tenant_projection(sub)
            self.db.flush()

        return sub

    def request_trial_activation(self, tenant_id: int) -> dict:
        """
        Generates or reuses an unpaid trial_conversion invoice so a trialing
        (or past_due) tenant can pay and activate their current plan immediately.
        Free plans (unit_price <= 0) activate immediately without an invoice.
        """
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .with_for_update()
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {tenant_id} not found")

        sub = None
        if tenant.current_subscription_id:
            sub = (
                self.db.query(SaaSSubscription)
                .filter(
                    SaaSSubscription.id == tenant.current_subscription_id,
                    SaaSSubscription.tenant_id == tenant_id,
                )
                .with_for_update()
                .first()
            )
        if not sub:
            sub = (
                self.db.query(SaaSSubscription)
                .filter(SaaSSubscription.tenant_id == tenant_id)
                .order_by(
                    SaaSSubscription.created_at.desc(),
                    SaaSSubscription.id.desc(),
                )
                .with_for_update()
                .first()
            )
        if not sub:
            raise NotFoundException("No subscription found for tenant")

        if sub.status in ("cancelled", "expired"):
            raise AppException(f"Cannot activate a subscription in '{sub.status}' status")

        plan = (
            self.db.query(SaaSPlan)
            .filter(SaaSPlan.id == sub.plan_id)
            .first()
        )
        if not plan or not plan.is_active:
            raise AppException("Current subscription plan is inactive or unavailable")

        from app.models.saas_billing import SaaSInvoice
        from app.services.saas_invoice_service import SaaSInvoiceService

        if sub.status == "active":
            existing_cycle_inv = (
                self.db.query(SaaSInvoice)
                .filter(
                    SaaSInvoice.subscription_id == sub.id,
                    SaaSInvoice.tenant_id == tenant_id,
                    SaaSInvoice.status == "unpaid",
                )
                .order_by(SaaSInvoice.created_at.desc(), SaaSInvoice.id.desc())
                .first()
            )
            if not existing_cycle_inv:
                raise AppException(f"Subscription is already active on plan '{plan.name}'")
            return {
                "subscription_id": sub.id,
                "plan_id": plan.id,
                "plan_name": plan.name,
                "status": "pending_payment",
                "invoice_id": existing_cycle_inv.id,
                "invoice_number": existing_cycle_inv.invoice_number,
                "amount_due": existing_cycle_inv.total_amount,
                "currency": existing_cycle_inv.currency,
                "message": f"Unpaid invoice {existing_cycle_inv.invoice_number} is ready for payment.",
            }

        if sub.unit_price <= Decimal("0.00"):
            now = datetime.utcnow()
            sub.status = "active"
            sub.trial_end_date = None
            sub.current_period_start = now
            if sub.billing_interval.strip().lower() == "yearly":
                sub.current_period_end = now + relativedelta(years=1)
            else:
                sub.current_period_end = now + relativedelta(months=1)
            tenant.current_subscription_id = sub.id
            self.db.flush()
            self.sync_tenant_projection(sub)
            self.db.flush()
            return {
                "subscription_id": sub.id,
                "plan_id": plan.id,
                "plan_name": plan.name,
                "status": "active",
                "invoice_id": None,
                "invoice_number": None,
                "amount_due": Decimal("0.00"),
                "currency": sub.currency,
                "message": f"Subscription activated immediately on free plan '{plan.name}'.",
            }

        existing_unpaid = (
            self.db.query(SaaSInvoice)
            .filter(
                SaaSInvoice.subscription_id == sub.id,
                SaaSInvoice.tenant_id == tenant_id,
                SaaSInvoice.billing_reason.in_(["trial_conversion", "subscription_cycle"]),
                SaaSInvoice.status == "unpaid",
            )
            .order_by(SaaSInvoice.created_at.desc(), SaaSInvoice.id.desc())
            .first()
        )
        if existing_unpaid:
            invoice = existing_unpaid
        else:
            invoice = SaaSInvoiceService(self.db).create_invoice(
                subscription_id=sub.id,
                billing_reason="trial_conversion",
                amount=sub.unit_price,
                notes=f"Early activation invoice for {plan.name} plan",
                idempotent=False,
            )
            self.db.flush()

        return {
            "subscription_id": sub.id,
            "plan_id": plan.id,
            "plan_name": plan.name,
            "status": "pending_payment",
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "amount_due": invoice.total_amount,
            "currency": invoice.currency,
            "message": f"Activation invoice {invoice.invoice_number} generated for '{plan.name}'. Complete UPI payment to activate immediately.",
        }

