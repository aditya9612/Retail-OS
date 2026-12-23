from datetime import date, datetime, time, timedelta
import csv
import io
import json
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi.responses import StreamingResponse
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
from app.models.store_expense import StoreExpense
from app.models.store_transfer import StoreTransfer
from app.models.eod_close import StoreEODClose
from app.models.user import User
from app.schemas.store_operations import (
    CashClosingResponse,
    EODCloseRequest,
    EODCloseResponse,
    EODHistoryItem,
    EODHistoryResponse,
    EODReopenRequest,
    EODReopenResponse,
    EODReportResponse,
    EODStatusResponse,
    PendingMonitoringResponse,
    PendingRefundItem,
    PendingReturnItem,
    PendingTransferItem,
    ShiftClosingSummary,
    SupervisorPINSetRequest,
    SupervisorPINVerifyResponse,
)
from app.services.audit_service import AuditService
from app.utils.pagination import compute_total_pages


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
        actor: Optional[User] = None,
    ) -> SupervisorPINVerifyResponse:
        if actor is not None and store_id is not None:
            enforce_single_store_access(
                self.db,
                actor,
                store_id,
                cross_store_msg="Access denied: cannot verify supervisor PIN for another store",
                not_found_msg="Store not found",
            )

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

        role_name = getattr(supervisor.role, "name", "") if supervisor.role else ""
        if role_name.lower() in ("customer",):
            raise ForbiddenException("Customer accounts cannot be used as supervisor")

        is_sup_tenant_admin = is_tenant_wide_authorized(supervisor, self.db) and supervisor.store_id is None
        if store_id is not None and not is_sup_tenant_admin and supervisor.store_id != store_id:
            raise ForbiddenException("Supervisor is not assigned to this store")

        if not supervisor.pin_hash:
            raise UnauthorizedException("Supervisor has not set a PIN")

        valid = verify_password(pin, supervisor.pin_hash)

        try:
            AuditService(self.db).log(
                tenant_id=tenant_id,
                user_id=actor.id if actor else supervisor.id,
                store_id=store_id or supervisor.store_id,
                action="supervisor_pin_verify",
                resource="store_operations",
                resource_id=supervisor.id,
                details={"supervisor_user_id": supervisor.id, "valid": valid},
                commit=True,
            )
        except Exception:
            pass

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

        role_name = getattr(supervisor.role, "name", "") if supervisor.role else ""
        if role_name.lower() in ("customer",):
            raise ForbiddenException("Customer accounts cannot hold a supervisor PIN")

        supervisor.pin_hash = get_password_hash(data.pin)
        supervisor.pin_set_at = datetime.utcnow()
        self.db.add(supervisor)
        self.db.commit()
        self.db.refresh(supervisor)

        try:
            AuditService(self.db).log(
                tenant_id=tenant_id,
                user_id=actor.id,
                store_id=supervisor.store_id or actor.store_id,
                action="supervisor_pin_set",
                resource="store_operations",
                resource_id=supervisor.id,
                details={"supervisor_user_id": supervisor.id},
                commit=True,
            )
        except Exception:
            pass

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
        movement_cash_sales = Decimal("0.00")
        movement_cash_refunds = Decimal("0.00")

        for m in movements:
            amt = Decimal(str(m.amount or 0))
            m_type = (m.movement_type or "").strip().upper()
            if m_type in ("CASH_DROP", "CASH_DROPS"):
                cash_drops += amt
            elif m_type in ("CASH_PAYOUT", "CASH_PAYOUTS"):
                cash_payouts += amt
            elif m_type in ("CASH_IN", "CASH_ADDITION", "CASH_ADDITIONS"):
                cash_additions += amt
            elif m_type in ("CASH_SALE", "CASH_SALES"):
                movement_cash_sales += amt
            elif m_type in ("CASH_REFUND", "CASH_REFUNDS"):
                movement_cash_refunds += amt

        if not payments and movement_cash_sales > Decimal("0.00"):
            cash_sales = movement_cash_sales
            total_sales_amount += movement_cash_sales
            payment_method_breakdown["cash"] = movement_cash_sales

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
        if not refunds and movement_cash_refunds > Decimal("0.00"):
            cash_refunds = movement_cash_refunds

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

    @staticmethod
    def _variance_status_label(variance: Optional[Decimal]) -> Optional[str]:
        if variance is None:
            return None
        if variance == Decimal("0.00"):
            return "exact"
        return "over" if variance > Decimal("0.00") else "short"

    def _get_day_shifts(self, tenant_id: int, store_id: int, eod_date: date) -> List[POSShift]:
        start_dt, end_dt = self._day_bounds(eod_date)
        return (
            self.db.query(POSShift)
            .filter(
                POSShift.tenant_id == tenant_id,
                POSShift.store_id == store_id,
                or_(
                    (POSShift.opened_at >= start_dt) & (POSShift.opened_at <= end_dt),
                    (POSShift.status == "closed")
                    & (POSShift.closed_at >= start_dt)
                    & (POSShift.closed_at <= end_dt),
                    (POSShift.status == "open") & (POSShift.opened_at <= end_dt),
                ),
            )
            .order_by(POSShift.opened_at.asc())
            .all()
        )

    def _get_pending_counts(self, tenant_id: int, store_id: int) -> tuple[int, int, int]:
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
        return int(pending_refunds_count), int(pending_returns_count), int(pending_transfers_count)

    @staticmethod
    def _build_warnings(
        open_shifts_count: int,
        pending_refunds_count: int,
        pending_returns_count: int,
        pending_transfers_count: int,
    ) -> List[str]:
        warnings: List[str] = []
        if open_shifts_count > 0:
            warnings.append(f"{open_shifts_count} open POS shift(s) must be closed before EOD finalization.")
        if pending_refunds_count > 0:
            warnings.append(f"{pending_refunds_count} pending refund(s) require review.")
        if pending_returns_count > 0:
            warnings.append(f"{pending_returns_count} pending order return(s) require review.")
        if pending_transfers_count > 0:
            warnings.append(f"{pending_transfers_count} active store transfer(s) are pending/in transit.")
        return warnings

    def _get_daily_expenses_total(self, store_id: int, eod_date: date) -> Decimal:
        val = (
            self.db.query(func.coalesce(func.sum(StoreExpense.amount), 0))
            .filter(
                StoreExpense.store_id == store_id,
                StoreExpense.status == "active",
                StoreExpense.expense_date == eod_date,
            )
            .scalar()
            or 0
        )
        return Decimal(str(val))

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

        store = self._get_store(tenant_id, store_id)
        if actor is not None:
            enforce_single_store_access(
                self.db,
                actor,
                store_id,
                cross_store_msg="Access denied: cannot view EOD status for another store",
                not_found_msg="Store not found",
            )

        _, end_dt = self._day_bounds(eod_date)

        eod = (
            self.db.query(StoreEODClose)
            .filter(
                StoreEODClose.tenant_id == tenant_id,
                StoreEODClose.store_id == store_id,
                StoreEODClose.eod_date == eod_date,
            )
            .first()
        )

        shifts = self._get_day_shifts(tenant_id, store_id, eod_date)
        open_shifts = [s for s in shifts if s.status == "open"]
        closed_shifts = [s for s in shifts if s.status == "closed"]

        end_time = end_dt
        expected_cash = Decimal("0.00")
        counted_cash = Decimal("0.00")
        total_sales_amount = Decimal("0.00")
        total_transactions = 0

        for s in closed_shifts:
            f = self._shift_financials(s, end_time)
            expected_cash += f["expected_cash"]
            total_sales_amount += f["total_sales_amount"]
            total_transactions += f["total_transactions"]
            if s.closing_cash_counted is not None:
                counted_cash += s.closing_cash_counted

        use_eod_snapshot = eod is not None and eod.status == "closed"
        eff_expected = eod.expected_cash if use_eod_snapshot and eod.expected_cash is not None else expected_cash
        eff_counted = eod.counted_cash if use_eod_snapshot else counted_cash
        cash_variance = (
            eod.cash_variance
            if use_eod_snapshot and eod.cash_variance is not None
            else (counted_cash - expected_cash)
        )
        variance_status = (
            eod.variance_status
            if use_eod_snapshot and eod.variance_status is not None
            else self._variance_status_label(cash_variance)
        )

        pending_refunds_count, pending_returns_count, pending_transfers_count = self._get_pending_counts(
            tenant_id, store_id
        )

        closed_by_name = None
        if eod and eod.closed_by:
            closer = self.db.query(User).filter(User.id == eod.closed_by).first()
            closed_by_name = closer.full_name if closer else None

        can_close = (eod is None or eod.status in ("open", "reopened")) and len(open_shifts) == 0
        can_reopen = eod is not None and eod.status == "closed"
        warnings = self._build_warnings(
            len(open_shifts), pending_refunds_count, pending_returns_count, pending_transfers_count
        )

        return EODStatusResponse(
            store_id=store_id,
            store_name=store.name,
            eod_date=eod_date,
            status=eod.status if eod else "open",
            closed=bool(eod and eod.status == "closed"),
            closed_by=eod.closed_by if eod else None,
            closed_by_name=closed_by_name,
            closed_at=eod.closed_at if eod else None,
            expected_cash=eff_expected,
            counted_cash=eff_counted,
            cash_variance=cash_variance,
            variance_status=variance_status,
            total_sales_amount=eod.total_sales_amount if use_eod_snapshot else total_sales_amount,
            total_transactions=eod.total_transactions if use_eod_snapshot else total_transactions,
            open_shifts_count=len(open_shifts),
            closed_shifts_count=len(closed_shifts),
            pending_refunds_count=pending_refunds_count,
            pending_returns_count=pending_returns_count,
            pending_transfers_count=pending_transfers_count,
            settlement_reference=eod.settlement_reference if eod else None,
            warnings=warnings,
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

        store = self._get_store(tenant_id, store_id)
        if actor is not None:
            enforce_single_store_access(
                self.db,
                actor,
                store_id,
                cross_store_msg="Access denied: cannot view cash closing for another store",
                not_found_msg="Store not found",
            )

        _, end_time = self._day_bounds(eod_date)
        shifts = self._get_day_shifts(tenant_id, store_id, eod_date)

        raw_open_shifts = [s for s in shifts if s.status == "open"]
        raw_closed_shifts = [s for s in shifts if s.status == "closed"]

        open_shifts = [self._shift_summary(s, end_time) for s in raw_open_shifts]
        closed_shifts = [self._shift_summary(s, end_time) for s in raw_closed_shifts]

        expected_cash = Decimal("0.00")
        counted_cash = Decimal("0.00")
        total_cash_sales = Decimal("0.00")
        total_card_sales = Decimal("0.00")
        total_upi_sales = Decimal("0.00")
        total_other_sales = Decimal("0.00")
        total_sales_amount = Decimal("0.00")
        total_transactions = 0
        tender_breakdown: Dict[str, Decimal] = {}

        for s in raw_closed_shifts:
            f = self._shift_financials(s, end_time)
            expected_cash += f["expected_cash"]
            total_cash_sales += f["cash_sales"]
            total_sales_amount += f["total_sales_amount"]
            total_transactions += f["total_transactions"]
            if s.closing_cash_counted is not None:
                counted_cash += s.closing_cash_counted
            for method, amt in f["payment_method_breakdown"].items():
                tender_breakdown[method] = tender_breakdown.get(method, Decimal("0")) + amt
                if method in ("card", "credit_card", "debit_card"):
                    total_card_sales += amt
                elif method in ("upi", "qr"):
                    total_upi_sales += amt
                elif method != "cash":
                    total_other_sales += amt

        expenses_total = self._get_daily_expenses_total(store_id, eod_date)
        cash_variance = counted_cash - expected_cash
        variance_status = self._variance_status_label(cash_variance)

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
            expenses_total=expenses_total,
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

    # ------------------------------------------------------------------
    # Pending monitoring
    # ------------------------------------------------------------------
    def get_pending_monitoring(
        self,
        tenant_id: int,
        store_id: int,
        actor: Optional[User] = None,
    ) -> PendingMonitoringResponse:
        store = self._get_store(tenant_id, store_id)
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
                store_name=store.name,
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
                store_name=store.name,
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
        eod_date = data.eod_date or date.today()
        if eod_date > date.today():
            raise AppException("Cannot close EOD for a future date", status_code=400)

        store = self._get_store(tenant_id, store_id)

        # Authorization: actor must be authorized for this store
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
            actor=actor,
        )
        if not pin_check.valid:
            raise UnauthorizedException(pin_check.message)

        # Verify supervisor role is manager/admin
        supervisor = self.db.query(User).filter(User.id == data.supervisor_user_id).first()
        role_name = getattr(supervisor.role, "name", "") if supervisor and supervisor.role else ""
        if not is_tenant_wide_authorized(supervisor, self.db) and role_name.lower() != "manager":
            raise ForbiddenException("Only managers or tenant admins can close EOD")

        _, end_time = self._day_bounds(eod_date)

        existing = (
            self.db.query(StoreEODClose)
            .filter(
                StoreEODClose.tenant_id == tenant_id,
                StoreEODClose.store_id == store_id,
                StoreEODClose.eod_date == eod_date,
            )
            .first()
        )
        if existing and existing.status == "closed":
            raise ConflictException(f"EOD for {eod_date} is already closed")

        shifts = self._get_day_shifts(tenant_id, store_id, eod_date)
        open_shifts = [s for s in shifts if s.status == "open"]
        closed_shifts = [s for s in shifts if s.status == "closed"]

        # Business rule: no open shifts allowed at EOD close
        if open_shifts:
            raise ConflictException(
                f"Cannot close EOD: {len(open_shifts)} shift(s) still open. Close all shifts first."
            )

        pending_refunds_count, pending_returns_count, pending_transfers_count = self._get_pending_counts(
            tenant_id, store_id
        )
        if data.require_zero_pending and (
            pending_refunds_count > 0 or pending_returns_count > 0 or pending_transfers_count > 0
        ):
            raise ConflictException(
                f"Cannot close EOD while pending items exist "
                f"(refunds={pending_refunds_count}, returns={pending_returns_count}, transfers={pending_transfers_count})"
            )

        if existing and existing.status in ("open", "reopened"):
            eod = existing
        else:
            eod = StoreEODClose(
                tenant_id=tenant_id,
                store_id=store_id,
                eod_date=eod_date,
                status="open",
            )
            self.db.add(eod)
            self.db.flush()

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
                if method in ("card", "credit_card", "debit_card"):
                    total_card_sales += amt
                elif method in ("upi", "qr"):
                    total_upi_sales += amt
                elif method != "cash":
                    total_other_sales += amt

        expenses_total = self._get_daily_expenses_total(store_id, eod_date)
        cash_variance = counted_cash - expected_cash
        variance_status = self._variance_status_label(cash_variance)

        settlement_reference = f"EOD_{store_id}_{eod_date.isoformat().replace('-', '')}"
        if data.bank_deposit_ref:
            settlement_reference = f"{settlement_reference}_{data.bank_deposit_ref}"[:100]

        note_parts = []
        if data.notes:
            note_parts.append(data.notes)
        if data.safe_deposit_amount and data.safe_deposit_amount > Decimal("0.00"):
            note_parts.append(f"SafeDeposit={data.safe_deposit_amount:.2f}")
        if data.denominations:
            note_parts.append(f"Denominations={json.dumps(data.denominations)}")
        if existing and existing.status == "reopened" and existing.notes:
            note_parts.insert(0, existing.notes)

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
        eod.pending_refunds_count = pending_refunds_count
        eod.pending_returns_count = pending_returns_count
        eod.pending_transfers_count = pending_transfers_count
        eod.settlement_reference = settlement_reference
        eod.notes = "\n".join(note_parts) if note_parts else None

        self.db.add(eod)
        self.db.commit()
        self.db.refresh(eod)

        try:
            AuditService(self.db).log(
                tenant_id=tenant_id,
                user_id=actor.id,
                store_id=store_id,
                action="eod_close",
                resource="store_eod_close",
                resource_id=eod.id,
                details={
                    "eod_date": eod_date.isoformat(),
                    "supervisor_user_id": data.supervisor_user_id,
                    "expected_cash": str(expected_cash),
                    "counted_cash": str(counted_cash),
                    "cash_variance": str(cash_variance),
                    "variance_status": variance_status,
                },
                commit=True,
            )
        except Exception:
            pass

        closer_name = supervisor.full_name if supervisor else "Supervisor"
        warnings = self._build_warnings(0, pending_refunds_count, pending_returns_count, pending_transfers_count)

        return EODCloseResponse(
            eod_date=eod.eod_date,
            store_id=eod.store_id,
            store_name=store.name,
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
            expenses_total=expenses_total,
            total_sales_amount=eod.total_sales_amount,
            total_transactions=eod.total_transactions,
            open_shifts_count=eod.open_shifts_count,
            closed_shifts_count=eod.closed_shifts_count,
            pending_refunds_count=eod.pending_refunds_count,
            pending_returns_count=eod.pending_returns_count,
            pending_transfers_count=eod.pending_transfers_count,
            settlement_reference=eod.settlement_reference,
            warnings=warnings,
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
            actor=actor,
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
        role_name = getattr(supervisor.role, "name", "") if supervisor and supervisor.role else ""
        if not is_tenant_wide_authorized(supervisor, self.db) and role_name.lower() != "manager":
            raise ForbiddenException("Only managers or tenant admins can reopen EOD")

        eod.status = "reopened"
        eod.notes = (eod.notes + "\n" if eod.notes else "") + f"[Reopened by {actor.full_name}: {data.reason}]"
        self.db.add(eod)
        self.db.commit()
        self.db.refresh(eod)

        try:
            AuditService(self.db).log(
                tenant_id=tenant_id,
                user_id=actor.id,
                store_id=store_id,
                action="eod_reopen",
                resource="store_eod_close",
                resource_id=eod.id,
                details={
                    "eod_date": eod_date.isoformat(),
                    "supervisor_user_id": data.supervisor_user_id,
                    "reason": data.reason,
                },
                commit=True,
            )
        except Exception:
            pass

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
    # EOD report & history & export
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

        store = self._get_store(tenant_id, store_id)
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
        use_eod_snapshot = eod is not None and eod.status == "closed"

        return EODReportResponse(
            store_id=store_id,
            store_name=store.name,
            eod_date=eod_date,
            status=eod.status if eod else "open",
            generated_at=datetime.utcnow(),
            generated_by=actor.id if actor else 0,
            generated_by_name=actor.full_name if actor else "System",
            cash_closing=cash_closing,
            pending_monitoring=pending,
            variance_status=eod.variance_status if use_eod_snapshot else cash_closing.variance_status,
            cash_variance=eod.cash_variance if use_eod_snapshot else cash_closing.cash_variance,
            notes=eod.notes if eod else None,
        )

    def get_eod_history(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        status: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
        actor: Optional[User] = None,
    ) -> EODHistoryResponse:
        if store_id is not None:
            self._get_store(tenant_id, store_id)
            if actor is not None:
                enforce_single_store_access(
                    self.db,
                    actor,
                    store_id,
                    cross_store_msg="Access denied: cannot view EOD history for another store",
                    not_found_msg="Store not found",
                )

        query = self.db.query(StoreEODClose).filter(StoreEODClose.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(StoreEODClose.store_id == store_id)
        if date_from is not None:
            query = query.filter(StoreEODClose.eod_date >= date_from)
        if date_to is not None:
            query = query.filter(StoreEODClose.eod_date <= date_to)
        if status:
            query = query.filter(StoreEODClose.status == status.strip().lower())

        total = query.count()
        rows = (
            query.order_by(StoreEODClose.eod_date.desc(), StoreEODClose.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        store_names: Dict[int, str] = {}
        user_names: Dict[int, str] = {}
        items: List[EODHistoryItem] = []
        for row in rows:
            if row.store_id not in store_names:
                s = self.db.query(Store).filter(Store.id == row.store_id).first()
                store_names[row.store_id] = s.name if s else f"Store #{row.store_id}"
            closer_name = None
            if row.closed_by:
                if row.closed_by not in user_names:
                    u = self.db.query(User).filter(User.id == row.closed_by).first()
                    user_names[row.closed_by] = u.full_name if u else f"User #{row.closed_by}"
                closer_name = user_names[row.closed_by]

            items.append(
                EODHistoryItem(
                    id=row.id,
                    store_id=row.store_id,
                    store_name=store_names[row.store_id],
                    eod_date=row.eod_date,
                    status=row.status,
                    closed_by=row.closed_by,
                    closed_by_name=closer_name,
                    closed_at=row.closed_at,
                    expected_cash=row.expected_cash,
                    counted_cash=row.counted_cash,
                    cash_variance=row.cash_variance,
                    variance_status=row.variance_status,
                    total_sales_amount=row.total_sales_amount,
                    total_transactions=row.total_transactions,
                    open_shifts_count=row.open_shifts_count,
                    closed_shifts_count=row.closed_shifts_count,
                    pending_refunds_count=row.pending_refunds_count,
                    pending_returns_count=row.pending_returns_count,
                    pending_transfers_count=row.pending_transfers_count,
                    settlement_reference=row.settlement_reference,
                    notes=row.notes,
                )
            )

        return EODHistoryResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=compute_total_pages(total, page_size),
        )

    def export_eod_report_csv(
        self,
        tenant_id: int,
        store_id: int,
        eod_date: Optional[date] = None,
        actor: Optional[User] = None,
    ) -> StreamingResponse:
        report = self.get_eod_report(tenant_id, store_id, eod_date, actor)
        cc = report.cash_closing
        pm = report.pending_monitoring

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Section", "Metric", "Value"])
        writer.writerow(["EOD Summary", "Store ID", report.store_id])
        writer.writerow(["EOD Summary", "Store Name", report.store_name])
        writer.writerow(["EOD Summary", "EOD Date", report.eod_date.isoformat()])
        writer.writerow(["EOD Summary", "Status", report.status])
        writer.writerow(["EOD Summary", "Total Transactions", cc.total_transactions])
        writer.writerow(["EOD Summary", "Total Sales Amount", f"{cc.total_sales_amount:.2f}"])
        writer.writerow(["EOD Summary", "Cash Sales", f"{cc.total_cash_sales:.2f}"])
        writer.writerow(["EOD Summary", "Card Sales", f"{cc.total_card_sales:.2f}"])
        writer.writerow(["EOD Summary", "UPI Sales", f"{cc.total_upi_sales:.2f}"])
        writer.writerow(["EOD Summary", "Other Sales", f"{cc.total_other_sales:.2f}"])
        writer.writerow(["EOD Summary", "Daily Store Expenses", f"{cc.expenses_total:.2f}"])
        writer.writerow(["Cash Reconciliation", "Expected Cash", f"{cc.expected_cash:.2f}"])
        writer.writerow(["Cash Reconciliation", "Counted Cash", f"{(cc.counted_cash or Decimal('0.00')):.2f}"])
        writer.writerow(["Cash Reconciliation", "Cash Variance", f"{(cc.cash_variance or Decimal('0.00')):.2f}"])
        writer.writerow(["Cash Reconciliation", "Variance Status", cc.variance_status or ""])
        writer.writerow(["Pending Queue", "Pending Refunds", pm.totals.get("pending_refunds", 0)])
        writer.writerow(["Pending Queue", "Pending Returns", pm.totals.get("pending_returns", 0)])
        writer.writerow(["Pending Queue", "Pending Transfers", pm.totals.get("pending_transfers", 0)])

        writer.writerow([])
        writer.writerow(["Shift ID", "Cashier", "Status", "Opening Float", "Cash Sales", "Expected Cash", "Counted Cash", "Variance", "Variance Status"])
        for sh in cc.open_shifts + cc.closed_shifts:
            writer.writerow([
                sh.shift_id,
                sh.cashier_name,
                sh.status,
                f"{sh.opening_cash_float:.2f}",
                f"{sh.cash_sales:.2f}",
                f"{sh.expected_cash:.2f}",
                f"{sh.closing_cash_counted:.2f}" if sh.closing_cash_counted is not None else "",
                f"{sh.cash_variance:.2f}" if sh.cash_variance is not None else "",
                sh.variance_status or "",
            ])

        buf.seek(0)
        filename = f"eod_report_{report.store_id}_{report.eod_date.isoformat()}.csv"
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )


def get_store_operations_service(
    db: Session = None,
) -> StoreOperationsService:
    return StoreOperationsService(db)
