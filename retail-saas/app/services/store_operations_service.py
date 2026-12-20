from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.exceptions import AppException, ConflictException, ForbiddenException, NotFoundException, UnauthorizedException
from app.core.security import (
    get_password_hash,
    verify_password,
    enforce_single_store_access,
    is_tenant_wide_authorized,
)
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.order_return import OrderReturn
from app.models.payment import Payment
from app.models.pos_cash_movement import POSCashMovement
from app.models.pos_shift import POSShift
from app.models.refund import Refund
from app.models.store import Store
from app.models.store_transfer import StoreTransfer
from app.models.eod_close import StoreEODClose
from app.models.user import User
from app.schemas.store_operations import (
    CashClosingResponse,
    EODCloseRequest,
    EODCloseResponse,
    EODReopenRequest,
    EODReopenResponse,
    EODReportResponse,
    EODStatusResponse,
    PendingMonitoringResponse,
    ShiftClosingSummary,
    SupervisorPINSetRequest,
    SupervisorPINVerifyResponse,
)
from app.schemas._decimal import to_decimal_quantity


class StoreOperationsService:
    """Store Operations & End-of-Day (EOD) business logic."""

    def __init__(self, db: Session):
        self.db = db

    # ------------------------------------------------------------------
    # Supervisor PIN
    # ------------------------------------------------------------------
    def verify_supervisor_pin(
        self,
        tenant_id: int,
        supervisor_user_id: int,
        pin: str,
        store_id: Optional[int] = None,
    ) -> SupervisorPINVerifyResponse:
        supervisor = (
            self.db.query(User)
            .filter(
                User.id == supervisor_user_id,
                User.tenant_id == tenant_id,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
            )
            .first()
        )
        if not supervisor:
            raise NotFoundException("Supervisor user not found")

        # Restrict to store-scoped staff roles (manager / cashier / accountant / staff)
        role_name = getattr(supervisor.role, "name", "") if supervisor.role else ""
        if role_name.lower() in ("customer",):
            raise ForbiddenException("Customer accounts cannot be used as supervisor")

        if store_id is not None and supervisor.store_id != store_id:
            raise ForbiddenException("Supervisor is not assigned to this store")

        if not supervisor.pin_hash:
            raise UnauthorizedException("Supervisor has not set a PIN")

        valid = verify_password(pin, supervisor.pin_hash)

        return SupervisorPINVerifyResponse(
            valid=valid,
            supervisor_user_id=supervisor.id,
            supervisor_name=supervisor.full_name,
            store_id=supervisor.store_id,
            message="PIN verified successfully" if valid else "Invalid PIN",
        )

    def set_supervisor_pin(
        self,
        tenant_id: int,
        data: SupervisorPINSetRequest,
        actor: User,
    ) -> SupervisorPINVerifyResponse:
        # Only tenant-wide admins/owners or the supervisor themselves can set a PIN
        is_admin_or_owner = is_tenant_wide_authorized(actor, self.db)
        if not is_admin_or_owner and actor.id != data.supervisor_user_id:
            raise ForbiddenException("Only admins/owners or the supervisor themselves can set a PIN")

        supervisor = (
            self.db.query(User)
            .filter(
                User.id == data.supervisor_user_id,
                User.tenant_id == tenant_id,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
            )
            .first()
        )
        if not supervisor:
            raise NotFoundException("Supervisor user not found")

        supervisor.pin_hash = get_password_hash(data.pin)
        supervisor.pin_set_at = datetime.utcnow()
        self.db.add(supervisor)
        self.db.commit()
        self.db.refresh(supervisor)

        return SupervisorPINVerifyResponse(
            valid=True,
            supervisor_user_id=supervisor.id,
            supervisor_name=supervisor.full_name,
            store_id=supervisor.store_id,
            message="PIN set successfully",
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _get_store(self, tenant_id: int, store_id: int) -> Store:
        store = (
            self.db.query(Store)
            .filter(
                Store.id == store_id,
                Store.tenant_id == tenant_id,
                Store.is_active.is_(True),
            )
            .first()
        )
        if not store:
            raise NotFoundException("Store not found or inactive")
        return store

    def _day_bounds(self, eod_date: date):
        return (
            datetime.combine(eod_date, time.min),
            datetime.combine(eod_date, time.max),
        )

    def _shift_financials(self, shift: POSShift, end_time: datetime) -> Dict[str, Decimal]:
        """Reuse the same cash-reconciliation math as POSShiftService."""
        shift_payments = (
            self.db.query(Payment)
            .join(Order, Payment.order_id == Order.id)
            .filter(
                Payment.tenant_id == shift.tenant_id,
                Payment.shift_id == shift.id,
                Order.store_id == shift.store_id,
                Payment.status.in_(["completed", "success"]),
            )
            .all()
        )

        if shift_payments:
            payments = shift_payments
        else:
            payments = (
                self.db.query(Payment)
                .join(Order, Payment.order_id == Order.id)
                .filter(
                    Payment.tenant_id == shift.tenant_id,
                    Order.store_id == shift.store_id,
                    Order.user_id == shift.cashier_id,
                    Payment.status.in_(["completed", "success"]),
                    Payment.created_at >= shift.opened_at,
                    Payment.created_at <= end_time,
                    Order.status != "cancelled",
                )
                .all()
            )

        cash_sales = Decimal("0.00")
        total_sales_amount = Decimal("0.00")
        payment_method_breakdown: Dict[str, Decimal] = {}
        distinct_order_ids = set()

        for p in payments:
            method = (p.payment_method or "other").strip().lower()
            amt = Decimal(str(p.amount or 0))
            total_sales_amount += amt
            payment_method_breakdown[method] = payment_method_breakdown.get(method, Decimal("0")) + amt
            distinct_order_ids.add(p.order_id)
            if method == "cash":
                cash_sales += amt

        movements = (
            self.db.query(POSCashMovement)
            .filter(POSCashMovement.shift_id == shift.id)
            .all()
        )

        cash_drops = Decimal("0.00")
        cash_payouts = Decimal("0.00")
        cash_additions = Decimal("0.00")

        for m in movements:
            amt = Decimal(str(m.amount or 0))
            m_type = m.movement_type.upper()
            if m_type == "CASH_DROP":
                cash_drops += amt
            elif m_type == "CASH_PAYOUT":
                cash_payouts += amt
            elif m_type == "CASH_IN":
                cash_additions += amt

        shift_refunds = (
            self.db.query(Refund)
            .filter(
                Refund.tenant_id == shift.tenant_id,
                Refund.shift_id == shift.id,
                func.lower(Refund.refund_method) == "cash",
                Refund.status.in_(["approved", "completed"]),
            )
            .all()
        )

        if shift_refunds:
            refunds = shift_refunds
        else:
            refunds = (
                self.db.query(Refund)
                .join(Invoice, Refund.invoice_id == Invoice.id)
                .join(Order, Invoice.order_id == Order.id)
                .filter(
                    Refund.tenant_id == shift.tenant_id,
                    Order.store_id == shift.store_id,
                    Order.user_id == shift.cashier_id,
                    func.lower(Refund.refund_method) == "cash",
                    Refund.status.in_(["approved", "completed"]),
                    Refund.created_at >= shift.opened_at,
                    Refund.created_at <= end_time,
                )
                .all()
            )

        cash_refunds = sum((Decimal(str(r.refund_amount or 0)) for r in refunds), Decimal("0.00"))

        expected_cash = (
            shift.opening_cash_float
            + cash_sales
            + cash_additions
            - cash_drops
            - cash_payouts
            - cash_refunds
        )

        return {
            "cash_sales": cash_sales,
            "total_sales_amount": total_sales_amount,
            "total_transactions": len(distinct_order_ids),
            "payment_method_breakdown": payment_method_breakdown,
            "cash_drops": cash_drops,
            "cash_payouts": cash_payouts,
            "cash_additions": cash_additions,
            "cash_refunds": cash_refunds,
            "expected_cash": expected_cash,
        }

    def _shift_summary(self, shift: POSShift, end_time: datetime) -> ShiftClosingSummary:
        financials = self._shift_financials(shift, end_time)
        expected_cash = financials["expected_cash"]
        closing_counted = shift.closing_cash_counted
        variance = None
        variance_status = None
        if closing_counted is not None:
            variance = closing_counted - expected_cash
            variance_status = (
                "exact"
                if variance == Decimal("0.00")
                else ("over" if variance > Decimal("0.00") else "short")
            )

        cashier = self.db.query(User).filter(User.id == shift.cashier_id).first()

        return ShiftClosingSummary(
            shift_id=shift.id,
            cashier_id=shift.cashier_id,
            cashier_name=cashier.full_name if cashier else "Cashier",
            register_id=shift.register_id,
            opened_at=shift.opened_at,
            closed_at=shift.closed_at,
            status=shift.status,
            opening_cash_float=shift.opening_cash_float,
            cash_sales=financials["cash_sales"],
            cash_additions=financials["cash_additions"],
            cash_drops=financials["cash_drops"],
            cash_payouts=financials["cash_payouts"],
            cash_refunds=financials["cash_refunds"],
            expected_cash=expected_cash,
            closing_cash_counted=closing_counted,
            cash_variance=variance,
            variance_status=variance_status,
        )

    def _aggregate_tender_breakdown(self, shifts: List[POSShift], end_time: datetime) -> Dict[str, float]:
        breakdown: Dict[str, Decimal] = {}
        for shift in shifts:
            financials = self._shift_financials(shift, end_time)
            for method, amt in financials["payment_method_breakdown"].items():
                breakdown[method] = breakdown.get(method, Decimal("0")) + amt
        return {k: float(v) for k, v in breakdown.items()}

    def _variance_status_label(variance: Optional[Decimal]) -> Optional[str]:
        if variance is None:
            return None
        if variance == Decimal("0.00"):
            return "exact"
        return "over" if variance > Decimal("0.00") else "short"

    # ------------------------------------------------------------------
    # EOD status
    # ------------------------------------------------------------------
    def get_eod_status(
        self,
        tenant_id: int,
        store_id: int,
        eod_date: Optional[date] = None,
        actor: Optional[User] = None,
    ) -> EODStatusResponse:
        if eod_date is None:
            eod_date = date.today()

        self._get_store(tenant_id, store_id)
        if actor is not None:
            enforce_single_store_access(
                self.db,
                actor,
                store_id,
                cross_store_msg="Access denied: cannot view EOD status for another store",
                not_found_msg="Store not found",
            )

        start_dt, end_dt = self._day_bounds(eod_date)

        eod = (
            self.db.query(StoreEODClose)
            .filter(
                StoreEODClose.tenant_id == tenant_id,
                StoreEODClose.store_id == store_id,
                StoreEODClose.eod_date == eod_date,
            )
            .first()
        )

        shifts = (
            self.db.query(POSShift)
            .filter(
                POSShift.tenant_id == tenant_id,
                POSShift.store_id == store_id,
                POSShift.opened_at >= start_dt,
                POSShift.opened_at <= end_dt,
            )
            .order_by(POSShift.opened_at.asc())
            .all()
        )

        open_shifts = [s for s in shifts if s.status == "open"]
        closed_shifts = [s for s in shifts if s.status == "closed"]

        end_time = end_dt
        expected_cash = Decimal("0.00")
        counted_cash = Decimal("0.00")
        total_cash_sales = Decimal("0.00")
        total_sales_amount = Decimal("0.00")
        total_transactions = 0

        for s in closed_shifts:
            f = self._shift_financials(s, end_time)
            expected_cash += f["expected_cash"]
            total_cash_sales += f["cash_sales"]
            total_sales_amount += f["total_sales_amount"]
            total_transactions += f["total_transactions"]
            if s.closing_cash_counted is not None:
                counted_cash += s.closing_cash_counted

        cash_variance = counted_cash - expected_cash if eod is None or eod.counted_cash is None else eod.cash_variance
        variance_status = self._variance_status_label(cash_variance)

        # Pending counts
        pending_refunds_count = (
            self.db.query(func.count(Refund.id))
            .join(Invoice, Refund.invoice_id == Invoice.id)
            .join(Order, Invoice.order_id == Order.id)
            .filter(
                Refund.tenant_id == tenant_id,
                Order.store_id == store_id,
                Refund.status == "pending",
            )
            .scalar()
            or 0
        )
        pending_returns_count = (
            self.db.query(func.count(OrderReturn.id))
            .join(Order, OrderReturn.order_id == Order.id)
            .filter(
                OrderReturn.tenant_id == tenant_id,
                Order.store_id == store_id,
                OrderReturn.status == "requested",
            )
            .scalar()
            or 0
        )
        pending_transfers_count = (
            self.db.query(func.count(StoreTransfer.id))
            .filter(
                or_(
                    StoreTransfer.source_store_id == store_id,
                    StoreTransfer.destination_store_id == store_id,
                ),
                StoreTransfer.status.in_(["Draft", "Pending", "Approved", "In Transit"]),
            )
            .scalar()
            or 0
        )

        total_cash = total_cash_sales  # cash tender portion tracked via sales
        total_card = Decimal("0.00")
        total_upi = Decimal("0.00")
        total_other = Decimal("0.00")
        for s in closed_shifts:
            f = self._shift_financials(s, end_time)
            for method, amt in f["payment_method_breakdown"].items():
                if method == "card":
                    total_card += amt
                elif method in ("upi", "qr"):
                    total_upi += amt
                elif method != "cash":
                    total_other += amt

        closer = None
        closed_by_name = None
        if eod and eod.closed_by:
            closer = self.db.query(User).filter(User.id == eod.closed_by).first()
            closed_by_name = closer.full_name if closer else None

        can_close = eod is None or eod.status in ("open", "reopened")
        can_reopen = eod is not None and eod.status == "closed"

        # Build tender breakdown for response consistency (not directly in status, but used)
        _ = self._aggregate_tender_breakdown(closed_shifts, end_time)

        return EODStatusResponse(
            store_id=store_id,
            store_name=self._get_store(tenant_id, store_id).name,
            eod_date=eod_date,
            status=eod.status if eod else "open",
            closed=bool(eod and eod.status == "closed"),
            closed_by=eod.closed_by if eod else None,
            closed_by_name=closed_by_name,
            closed_at=eod.closed_at if eod else None,
            expected_cash=expected_cash if eod is None else (eod.expected_cash or expected_cash),
            counted_cash=eod.counted_cash if eod else counted_cash,
            cash_variance=eod.cash_variance if eod else cash_variance,
            variance_status=eod.variance_status if eod else variance_status,
            total_sales_amount=eod.total_sales_amount if eod else total_sales_amount,
            total_transactions=eod.total_transactions if eod else total_transactions,
            open_shifts_count=len(open_shifts),
            closed_shifts_count=len(closed_shifts),
            pending_refunds_count=int(pending_refunds_count),
            pending_returns_count=int(pending_returns_count),
            pending_transfers_count=int(pending_transfers_count),
            settlement_reference=eod.settlement_reference if eod else None,
            can_close=can_close,
            can_reopen=can_reopen,
        )

    # ------------------------------------------------------------------
    # Cash closing (reconciliation)
    # ------------------------------------------------------------------
    def get_cash_closing(
        self,
        tenant_id: int,
        store_id: int,
        eod_date: Optional[date] = None,
        actor: Optional[User] = None,
    ) -> CashClosingResponse:
        if eod_date is None:
            eod_date = date.today()

        self._get_store(tenant_id, store_id)
        if actor is not None:
            enforce_single_store_access(
                self.db,
                actor,
                store_id,
                cross_store_msg="Access denied: cannot view cash closing for another store",
                not_found_msg="Store not found",
            )

        start_dt, end_dt = self._day_bounds(eod_date)
        end_time = end_dt

        shifts = (
            self.db.query(POSShift)
            .filter(
                POSShift.tenant_id == tenant_id,
                POSShift.store_id == store_id,
                POSShift.opened_at >= start_dt,
                POSShift.opened_at <= end_dt,
            )
            .order_by(POSShift.opened_at.asc())
            .all()
        )

        open_shifts = [self._shift_summary(s, end_time) for s in shifts if s.status == "open"]
        closed_shifts = [self._shift_summary(s, end_time) for s in shifts if s.status == "closed"]

        expected_cash = Decimal("0.00")
        counted_cash = Decimal("0.00")
        total_cash_sales = Decimal("0.00")
        total_card_sales = Decimal("0.00")
        total_upi_sales = Decimal("0.00")
        total_other_sales = Decimal("0.00")
        total_sales_amount = Decimal("0.00")
        total_transactions = 0
        tender_breakdown: Dict[str, Decimal] = {}

        for s in closed_shifts:
            f = self._shift_financials(s, end_time)
            expected_cash += f["expected_cash"]
            total_cash_sales += f["cash_sales"]
            total_sales_amount += f["total_sales_amount"]
            total_transactions += f["total_transactions"]
            if s.closing_cash_counted is not None:
                counted_cash += s.closing_cash_counted
            for method, amt in f["payment_method_breakdown"].items():
                tender_breakdown[method] = tender_breakdown.get(method, Decimal("0")) + amt
                if method == "card":
                    total_card_sales += amt
                elif method in ("upi", "qr"):
                    total_upi_sales += amt
                elif method != "cash":
                    total_other_sales += amt

        cash_variance = counted_cash - expected_cash
        variance_status = self._variance_status_label(cash_variance)

        store = self._get_store(tenant_id, store_id)

        return CashClosingResponse(
            store_id=store_id,
            store_name=store.name,
            eod_date=eod_date,
            open_shifts=open_shifts,
            closed_shifts=closed_shifts,
            expected_cash=expected_cash,
            counted_cash=counted_cash,
            cash_variance=cash_variance,
            variance_status=variance_status,
            total_cash_sales=total_cash_sales,
            total_card_sales=total_card_sales,
            total_upi_sales=total_upi_sales,
            total_other_sales=total_other_sales,
            total_sales_amount=total_sales_amount,
            total_transactions=total_transactions,
            payment_method_breakdown={k: float(v) for k, v in tender_breakdown.items()},
        )

    # ------------------------------------------------------------------
    # Pending monitoring
    # ------------------------------------------------------------------
    def get_pending_monitoring(
        self,
        tenant_id: int,
        store_id: int,
        actor: Optional[User] = None,
    ) -> PendingMonitoringResponse:
        self._get_store(tenant_id, store_id)
        if actor is not None:
            enforce_single_store_access(
                self.db,
                actor,
                store_id,
                cross_store_msg="Access denied: cannot view pending monitoring for another store",
                not_found_msg="Store not found",
            )

        # Pending refunds
        refund_rows = (
            self.db.query(Refund)
            .join(Invoice, Refund.invoice_id == Invoice.id)
            .join(Order, Invoice.order_id == Order.id)
            .filter(
                Refund.tenant_id == tenant_id,
                Order.store_id == store_id,
                Refund.status == "pending",
            )
            .order_by(Refund.created_at.desc())
            .all()
        )
        pending_refunds = [
            PendingRefundItem(
                id=r.id,
                refund_reference=r.refund_reference,
                invoice_number=r.invoice_number,
                order_number=r.invoice.order.order_number if r.invoice and r.invoice.order else None,
                customer_name=r.customer_name,
                amount=float(r.refund_amount),
                status=r.status,
                refund_method=r.refund_method,
                initiated_at=r.initiated_at,
                store_id=r.store_id or store_id,
                store_name=self._get_store(tenant_id, r.store_id or store_id).name if r.store_id else None,
            )
            for r in refund_rows
        ]

        # Pending returns
        return_rows = (
            self.db.query(OrderReturn)
            .join(Order, OrderReturn.order_id == Order.id)
            .filter(
                OrderReturn.tenant_id == tenant_id,
                Order.store_id == store_id,
                OrderReturn.status == "requested",
            )
            .order_by(OrderReturn.created_at.desc())
            .all()
        )
        pending_returns = [
            PendingReturnItem(
                id=r.id,
                return_number=r.return_number,
                order_number=r.order.order_number if r.order else None,
                customer_name=r.customer.name if r.customer else None,
                total_amount=float(r.total_amount),
                refund_amount=float(r.refund_amount),
                status=r.status,
                reason=r.reason,
                created_at=r.created_at,
                store_id=r.order.store_id if r.order else store_id,
                store_name=self._get_store(tenant_id, r.order.store_id if r.order else store_id).name if r.order else None,
            )
            for r in return_rows
        ]

        # Pending transfers
        transfer_rows = (
            self.db.query(StoreTransfer)
            .filter(
                or_(
                    StoreTransfer.source_store_id == store_id,
                    StoreTransfer.destination_store_id == store_id,
                ),
                StoreTransfer.status.in_(["Draft", "Pending", "Approved", "In Transit"]),
            )
            .order_by(StoreTransfer.created_at.desc())
            .all()
        )
        pending_transfers = [
            PendingTransferItem(
                id=t.id,
                transfer_number=t.transfer_number,
                source_store_name=t.source_store_name,
                destination_store_name=t.destination_store_name,
                status=t.status,
                total_items=t.total_items,
                total_quantity=float(t.total_quantity),
                created_at=t.created_at,
                store_id=t.source_store_id,
            )
            for t in transfer_rows
        ]

        totals = {
            "pending_refunds": len(pending_refunds),
            "pending_returns": len(pending_returns),
            "pending_transfers": len(pending_transfers),
            "refund_amount": sum(r.amount for r in pending_refunds),
            "return_amount": sum(r.total_amount for r in pending_returns),
        }

        store = self._get_store(tenant_id, store_id)

        return PendingMonitoringResponse(
            store_id=store_id,
            store_name=store.name,
            pending_refunds=pending_refunds,
            pending_returns=pending_returns,
            pending_transfers=pending_transfers,
            totals=totals,
        )

    # ------------------------------------------------------------------
    # EOD close
    # ------------------------------------------------------------------
    def close_eod(
        self,
        tenant_id: int,
        store_id: int,
        data: EODCloseRequest,
        actor: User,
    ) -> EODCloseResponse:
        if data.eod_date is None:
            data.eod_date = date.today()

        self._get_store(tenant_id, store_id)

        # Authorization: supervisor must be assigned to this store
        enforce_single_store_access(
            self.db,
            actor,
            store_id,
            cross_store_msg="Access denied: cannot close EOD for another store",
            not_found_msg="Store not found",
        )

        # Verify supervisor PIN
        pin_check = self.verify_supervisor_pin(
            tenant_id,
            data.supervisor_user_id,
            data.supervisor_pin,
            store_id=store_id,
        )
        if not pin_check.valid:
            raise UnauthorizedException(pin_check.message)

        # Verify the supervisor (actor or supervisor_user_id) is a manager/admin
        supervisor = self.db.query(User).filter(User.id == data.supervisor_user_id).first()
        role_name = getattr(supervisor.role, "name", "") if supervisor.role else ""
        if not is_tenant_wide_authorized(supervisor, self.db) and role_name.lower() != "manager":
            raise ForbiddenException("Only managers or tenant admins can close EOD")

        start_dt, end_dt = self._day_bounds(data.eod_date)

        existing = (
            self.db.query(StoreEODClose)
            .filter(
                StoreEODClose.tenant_id == tenant_id,
                StoreEODClose.store_id == store_id,
                StoreEODClose.eod_date == data.eod_date,
            )
            .first()
        )
        if existing and existing.status == "closed":
            raise ConflictException(f"EOD for {data.eod_date} is already closed")

        if existing and existing.status in ("open", "reopened"):
            # Re-close: update the existing open record
            eod = existing
        else:
            eod = StoreEODClose(
                tenant_id=tenant_id,
                store_id=store_id,
                eod_date=data.eod_date,
                status="open",
            )
            self.db.add(eod)
            self.db.flush()

        # Compute reconciliation from closed shifts for the day
        shifts = (
            self.db.query(POSShift)
            .filter(
                POSShift.tenant_id == tenant_id,
                POSShift.store_id == store_id,
                POSShift.opened_at >= start_dt,
                POSShift.opened_at <= end_dt,
            )
            .all()
        )
        open_shifts = [s for s in shifts if s.status == "open"]
        closed_shifts = [s for s in shifts if s.status == "closed"]

        end_time = end_dt
        expected_cash = Decimal("0.00")
        counted_cash = data.closing_cash_counted
        total_cash_sales = Decimal("0.00")
        total_card_sales = Decimal("0.00")
        total_upi_sales = Decimal("0.00")
        total_other_sales = Decimal("0.00")
        total_sales_amount = Decimal("0.00")
        total_transactions = 0

        for s in closed_shifts:
            f = self._shift_financials(s, end_time)
            expected_cash += f["expected_cash"]
            total_cash_sales += f["cash_sales"]
            total_sales_amount += f["total_sales_amount"]
            total_transactions += f["total_transactions"]
            for method, amt in f["payment_method_breakdown"].items():
                if method == "card":
                    total_card_sales += amt
                elif method in ("upi", "qr"):
                    total_upi_sales += amt
                elif method != "cash":
                    total_other_sales += amt

        # Business rule: no open shifts allowed at EOD close unless forced
        if open_shifts:
            raise ConflictException(
                f"Cannot close EOD: {len(open_shifts)} shift(s) still open. Close all shifts first."
            )

        cash_variance = counted_cash - expected_cash
        variance_status = self._variance_status_label(cash_variance)

        pending_refunds_count = (
            self.db.query(func.count(Refund.id))
            .join(Invoice, Refund.invoice_id == Invoice.id)
            .join(Order, Invoice.order_id == Order.id)
            .filter(
                Refund.tenant_id == tenant_id,
                Order.store_id == store_id,
                Refund.status == "pending",
            )
            .scalar()
            or 0
        )
        pending_returns_count = (
            self.db.query(func.count(OrderReturn.id))
            .join(Order, OrderReturn.order_id == Order.id)
            .filter(
                OrderReturn.tenant_id == tenant_id,
                Order.store_id == store_id,
                OrderReturn.status == "requested",
            )
            .scalar()
            or 0
        )
        pending_transfers_count = (
            self.db.query(func.count(StoreTransfer.id))
            .filter(
                or_(
                    StoreTransfer.source_store_id == store_id,
                    StoreTransfer.destination_store_id == store_id,
                ),
                StoreTransfer.status.in_(["Draft", "Pending", "Approved", "In Transit"]),
            )
            .scalar()
            or 0
        )

        settlement_reference = f"EOD_{store_id}_{data.eod_date.isoformat().replace('-', '')}"

        eod.status = "closed"
        eod.closed_by = data.supervisor_user_id
        eod.closed_at = datetime.utcnow()
        eod.total_cash_sales = total_cash_sales
        eod.total_card_sales = total_card_sales
        eod.total_upi_sales = total_upi_sales
        eod.total_other_sales = total_other_sales
        eod.total_sales_amount = total_sales_amount
        eod.total_transactions = total_transactions
        eod.expected_cash = expected_cash
        eod.counted_cash = counted_cash
        eod.cash_variance = cash_variance
        eod.variance_status = variance_status
        eod.open_shifts_count = len(open_shifts)
        eod.closed_shifts_count = len(closed_shifts)
        eod.pending_refunds_count = int(pending_refunds_count)
        eod.pending_returns_count = int(pending_returns_count)
        eod.pending_transfers_count = int(pending_transfers_count)
        eod.settlement_reference = settlement_reference
        eod.notes = data.notes

        self.db.add(eod)
        self.db.commit()
        self.db.refresh(eod)

        closer_name = supervisor.full_name if supervisor else "Supervisor"

        return EODCloseResponse(
            eod_date=eod.eod_date,
            store_id=eod.store_id,
            store_name=self._get_store(tenant_id, store_id).name,
            status=eod.status,
            closed_by=eod.closed_by,
            closed_by_name=closer_name,
            closed_at=eod.closed_at,
            expected_cash=eod.expected_cash,
            counted_cash=eod.counted_cash,
            cash_variance=eod.cash_variance,
            variance_status=eod.variance_status,
            total_cash_sales=eod.total_cash_sales,
            total_card_sales=eod.total_card_sales,
            total_upi_sales=eod.total_upi_sales,
            total_other_sales=eod.total_other_sales,
            total_sales_amount=eod.total_sales_amount,
            total_transactions=eod.total_transactions,
            open_shifts_count=eod.open_shifts_count,
            closed_shifts_count=eod.closed_shifts_count,
            pending_refunds_count=eod.pending_refunds_count,
            pending_returns_count=eod.pending_returns_count,
            pending_transfers_count=eod.pending_transfers_count,
            settlement_reference=eod.settlement_reference,
            notes=eod.notes,
        )

    # ------------------------------------------------------------------
    # EOD reopen
    # ------------------------------------------------------------------
    def reopen_eod(
        self,
        tenant_id: int,
        store_id: int,
        eod_date: date,
        data: EODReopenRequest,
        actor: User,
    ) -> EODReopenResponse:
        self._get_store(tenant_id, store_id)

        enforce_single_store_access(
            self.db,
            actor,
            store_id,
            cross_store_msg="Access denied: cannot reopen EOD for another store",
            not_found_msg="Store not found",
        )

        pin_check = self.verify_supervisor_pin(
            tenant_id,
            data.supervisor_user_id,
            data.supervisor_pin,
            store_id=store_id,
        )
        if not pin_check.valid:
            raise UnauthorizedException(pin_check.message)

        eod = (
            self.db.query(StoreEODClose)
            .filter(
                StoreEODClose.tenant_id == tenant_id,
                StoreEODClose.store_id == store_id,
                StoreEODClose.eod_date == eod_date,
            )
            .first()
        )
        if not eod or eod.status != "closed":
            raise NotFoundException("No closed EOD found to reopen")

        supervisor = self.db.query(User).filter(User.id == data.supervisor_user_id).first()
        role_name = getattr(supervisor.role, "name", "") if supervisor.role else ""
        if not is_tenant_wide_authorized(supervisor, self.db) and role_name.lower() != "manager":
            raise ForbiddenException("Only managers or tenant admins can reopen EOD")

        eod.status = "reopened"
        eod.notes = (eod.notes + "\n" if eod.notes else "") + f"[Reopened by {actor.full_name}: {data.reason}]"
        self.db.add(eod)
        self.db.commit()
        self.db.refresh(eod)

        return EODReopenResponse(
            eod_date=eod.eod_date,
            store_id=eod.store_id,
            status=eod.status,
            reopened_by=data.supervisor_user_id,
            reopened_by_name=supervisor.full_name if supervisor else "Supervisor",
            reopened_at=eod.updated_at or datetime.utcnow(),
            reason=data.reason,
            message="EOD reopened successfully",
        )

    # ------------------------------------------------------------------
    # EOD report
    # ------------------------------------------------------------------
    def get_eod_report(
        self,
        tenant_id: int,
        store_id: int,
        eod_date: Optional[date] = None,
        actor: Optional[User] = None,
    ) -> EODReportResponse:
        if eod_date is None:
            eod_date = date.today()

        self._get_store(tenant_id, store_id)
        if actor is not None:
            enforce_single_store_access(
                self.db,
                actor,
                store_id,
                cross_store_msg="Access denied: cannot view EOD report for another store",
                not_found_msg="Store not found",
            )

        cash_closing = self.get_cash_closing(tenant_id, store_id, eod_date, actor)
        pending = self.get_pending_monitoring(tenant_id, store_id, actor)

        eod = (
            self.db.query(StoreEODClose)
            .filter(
                StoreEODClose.tenant_id == tenant_id,
                StoreEODClose.store_id == store_id,
                StoreEODClose.eod_date == eod_date,
            )
            .first()
        )

        return EODReportResponse(
            store_id=store_id,
            store_name=self._get_store(tenant_id, store_id).name,
            eod_date=eod_date,
            status=eod.status if eod else "open",
            generated_at=datetime.utcnow(),
            generated_by=actor.id if actor else 0,
            generated_by_name=actor.full_name if actor else "System",
            cash_closing=cash_closing,
            pending_monitoring=pending,
            variance_status=eod.variance_status if eod else cash_closing.variance_status,
            cash_variance=eod.cash_variance if eod else cash_closing.cash_variance,
            notes=eod.notes if eod else None,
        )


def get_store_operations_service(
    db: Session = None,
) -> StoreOperationsService:
    return StoreOperationsService(db)
