import calendar
import csv
import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import List, Optional

from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_

from app.core.exceptions import (
    AppException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from app.core.security import get_user_assigned_store_ids, resolve_authorized_store_id
from app.models.audit_log import AuditLog
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.order_return import OrderReturn
from app.models.payment import Payment
from app.models.pos_cash_movement import POSCashMovement
from app.models.pos_shift import POSShift
from app.models.refund import Refund
from app.models.store import Store
from app.models.store_target import StoreTarget
from app.models.store_transfer import StoreTransfer
from app.models.user import User
from app.schemas.dashboard import ManagerOverviewMetrics
from app.schemas.manager import (
    CashVarianceReport,
    CashVarianceItem,
    DailySalesItem,
    DailySalesReport,
    ManagerProfileResponse,
    OrderReturnActionRequest,
    OrderReturnApprovalResponse,
    RefundActionRequest,
    RefundApprovalResponse,
    ShiftCloseByManagerRequest,
    ShiftDetailResponse,
    ShiftListItem,
    StoreTargetRequest,
    StoreTargetResponse,
    TransferActionRequest,
    TransferApprovalResponse,
)
from app.repositories.dashboard_repo import DashboardRepository
from app.services.audit_service import AuditService
from app.services.dashboard_service import DashboardService


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    raise ValueError(f"Invalid date: {value!r}")


class ManagerService:
    def __init__(self, db):
        self.db = db
        self.audit = AuditService(db)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _require_manager(self, user: User) -> None:
        if not user.role or user.role.name.lower() != "manager":
            raise ForbiddenException("Only Store Managers can perform this action")

    def _get_manager_store(
        self,
        db,
        user: User,
        requested_store_id: Optional[int] = None,
    ) -> Store:
        self._require_manager(user)
        assigned_ids = get_user_assigned_store_ids(user, db)
        if not user.tenant_id or not assigned_ids:
            raise ForbiddenException("Manager does not have an assigned store")
        eff_store_id = resolve_authorized_store_id(
            db,
            user,
            requested_store_id,
            allow_tenant_default=False,
            require_active=True,
            missing_store_msg="Manager does not have an assigned store",
            cross_store_msg="Access denied: manager is not assigned to this store",
        )
        store = (
            db.query(Store)
            .filter(
                Store.id == eff_store_id,
                Store.tenant_id == user.tenant_id,
                Store.is_active.is_(True),
            )
            .first()
        )
        if not store:
            raise ForbiddenException("Assigned store is unavailable or inactive")
        return store


    def get_manager_profile(self, db, user: User) -> ManagerProfileResponse:
        self._require_manager(user)

        if user.tenant_id is None or user.store_id is None:
            raise NotFoundException("Manager does not have an assigned store")

        store = (
            db.query(Store)
            .filter(
                Store.id == user.store_id,
                Store.tenant_id == user.tenant_id,
            )
            .first()
        )

        if store is None:
            raise NotFoundException("Assigned store not found")

        return ManagerProfileResponse(
            id=user.id,
            full_name=user.full_name,
            email=user.email,
            phone=user.phone,
            profile_photo=user.profile_photo,
            store=store,
        )


    def _get_shift_for_manager(self, db, user: User, shift_id: int) -> POSShift:
        store = self._get_manager_store(db, user)
        shift = (
            db.query(POSShift)
            .filter(
                POSShift.id == shift_id,
                POSShift.tenant_id == user.tenant_id,
                POSShift.store_id == store.id,
            )
            .first()
        )
        if not shift:
            raise NotFoundException("Shift not found for this store")
        return shift

    def _audit(
        self,
        user: User,
        action: str,
        entity_type: str,
        entity_id,
        details: Optional[dict] = None,
        store: Optional[Store] = None,
        commit: bool = True,
    ):
        self.audit.log(
            tenant_id=user.tenant_id,
            user_id=user.id,
            action=action,
            resource=entity_type,
            resource_id=entity_id,
            details=details,
            store_id=store.id if store else None,
            commit=commit,
        )

    # ------------------------------------------------------------------
    # Shift Management
    # ------------------------------------------------------------------
    def list_shifts(
        self,
        db,
        user: User,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        cashier_id: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
    ):
        store = self._get_manager_store(db, user)
        query = (
            db.query(POSShift)
            .filter(
                POSShift.tenant_id == user.tenant_id,
                POSShift.store_id == store.id,
            )
        )
        if status:
            query = query.filter(POSShift.status == status)
        if cashier_id:
            query = query.filter(POSShift.cashier_id == cashier_id)
        query = query.order_by(POSShift.opened_at.desc())
        total = query.count()
        shifts = query.offset(offset).limit(limit).all()

        items = [
            ShiftListItem(
                id=s.id,
                cashier_id=s.cashier_id,
                cashier_name=(s.cashier.full_name if s.cashier else ""),
                register_id=s.register_id,
                opened_at=s.opened_at,
                closed_at=s.closed_at,
                status=s.status,
                opening_cash_float=s.opening_cash_float or Decimal("0.00"),
                closing_cash_counted=s.closing_cash_counted,
                expected_cash=s.expected_cash,
                cash_variance=s.cash_variance,
            )
            for s in shifts
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def get_shift_detail(self, db, user: User, shift_id: int) -> ShiftDetailResponse:
        shift = self._get_shift_for_manager(db, user, shift_id)
        movements = (
            db.query(POSCashMovement)
            .filter(POSCashMovement.shift_id == shift_id)
            .order_by(POSCashMovement.created_at.asc())
            .all()
        )
        cash_movements = [
            {
                "id": m.id,
                "movement_type": m.movement_type,
                "amount": m.amount,
                "reason": m.reason,
                "created_by": m.created_by,
                "created_at": m.created_at,
            }
            for m in movements
        ]
        return ShiftDetailResponse(
            id=shift.id,
            cashier_id=shift.cashier_id,
            cashier_name=(shift.cashier.full_name if shift.cashier else ""),
            register_id=shift.register_id,
            opened_at=shift.opened_at,
            closed_at=shift.closed_at,
            status=shift.status,
            opening_cash_float=shift.opening_cash_float or Decimal("0.00"),
            closing_cash_counted=shift.closing_cash_counted,
            expected_cash=shift.expected_cash,
            cash_variance=shift.cash_variance,
            total_sales=float(shift.expected_cash or Decimal("0.00")),
            cash_movements=cash_movements,
        )

    def close_shift_by_manager(
        self, db, user: User, shift_id: int, data: ShiftCloseByManagerRequest
    ):
        shift = self._get_shift_for_manager(db, user, shift_id)
        store = self._get_manager_store(db, user)

        # Validation: prevent closing an already-closed shift
        if shift.status != "open":
            raise ConflictException("Shift is already closed or not in open status")

        now_ts = datetime.utcnow()

        # Compute expected cash from cash movements on this shift
        movements = (
            db.query(POSCashMovement.movement_type, func.sum(POSCashMovement.amount))
            .filter(POSCashMovement.shift_id == shift_id)
            .group_by(POSCashMovement.movement_type)
            .all()
        )
        movement_totals = {mtype: (amt or Decimal("0.00")) for mtype, amt in movements}
        cash_sales = movement_totals.get("cash_sales", Decimal("0.00"))
        cash_additions = movement_totals.get("cash_additions", Decimal("0.00"))
        cash_drops = movement_totals.get("cash_drops", Decimal("0.00"))
        cash_payouts = movement_totals.get("cash_payouts", Decimal("0.00"))
        cash_refunds = movement_totals.get("cash_refunds", Decimal("0.00"))

        expected_cash = (
            shift.opening_cash_float
            + cash_sales
            + cash_additions
            - cash_drops
            - cash_payouts
            - cash_refunds
        )
        counted_cash = data.closing_cash_counted
        cash_variance = counted_cash - expected_cash
        variance_status = (
            "exact"
            if cash_variance == Decimal("0.00")
            else ("over" if cash_variance > Decimal("0.00") else "short")
        )

        old_values = {
            "status": shift.status,
            "closing_cash_counted": str(shift.closing_cash_counted),
            "expected_cash": str(shift.expected_cash),
            "cash_variance": str(shift.cash_variance),
            "closed_at": str(shift.closed_at) if shift.closed_at else None,
            "closed_by": shift.closed_by,
        }

        shift.closed_at = now_ts
        shift.closed_by = user.id
        shift.status = "closed"
        shift.closing_cash_counted = counted_cash
        shift.closing_denominations = data.denominations
        shift.expected_cash = expected_cash
        shift.cash_variance = cash_variance
        shift.notes = data.notes

        db.add(shift)
        db.commit()
        db.refresh(shift)

        new_values = {
            "status": shift.status,
            "closing_cash_counted": str(shift.closing_cash_counted),
            "expected_cash": str(shift.expected_cash),
            "cash_variance": str(shift.cash_variance),
            "variance_status": variance_status,
            "closed_at": str(shift.closed_at),
            "closed_by": shift.closed_by,
        }

        self._audit(
            user,
            "shift_close",
            "pos_shift",
            shift.id,
            details={
                "old_values": old_values,
                "new_values": new_values,
                "store_id": store.id,
                "closing_cash_counted": str(counted_cash),
                "variance": str(cash_variance),
                "variance_status": variance_status,
            },
            store=store,
            commit=False,
        )

        return {
            "id": shift.id,
            "status": shift.status,
            "closed_at": shift.closed_at,
            "closed_by": shift.closed_by,
            "closing_cash_counted": shift.closing_cash_counted,
            "expected_cash": shift.expected_cash,
            "cash_variance": shift.cash_variance,
            "variance_status": variance_status,
            "message": "Shift closed by manager",
        }

    # ------------------------------------------------------------------
    # Store Targets
    # ------------------------------------------------------------------
    def list_store_targets(
        self, db, user: User, store_id: Optional[int] = None, active_only: bool = True
    ):
        store = self._get_manager_store(db, user)
        query = (
            db.query(StoreTarget)
            .filter(
                StoreTarget.store_id == store.id,
            )
        )
        if active_only:
            query = query.filter(StoreTarget.status == "active")
        query = query.order_by(StoreTarget.created_at.desc())
        targets = query.all()
        return [
            StoreTargetResponse(
                id=t.id,
                store_id=t.store_id,
                store_name=store.name,
                target_type=t.target_type,
                target_value=t.target_value,
                period=t.period,
                start_date=t.start_date,
                end_date=t.end_date,
                status=t.status,
                created_at=t.created_at,
                updated_at=t.updated_at,
            )
            for t in targets
        ]

    def create_store_target(
        self, db, user: User, data: StoreTargetRequest
    ) -> StoreTargetResponse:
        store = self._get_manager_store(db, user)
        start_date = _as_date(data.start_date)
        end_date = _as_date(data.end_date)

        # Validation: prevent overlapping active targets for same store, type, period
        overlapping = (
            db.query(StoreTarget)
            .filter(
                StoreTarget.store_id == store.id,
                StoreTarget.status == "active",
                StoreTarget.target_type == data.target_type.lower(),
                StoreTarget.period == data.period.lower(),
                StoreTarget.start_date <= datetime.combine(end_date, time.max),
                StoreTarget.end_date >= datetime.combine(start_date, time.min),
            )
            .first()
        )
        if overlapping:
            raise ConflictException(
                f"An active {data.target_type} {data.period} target already exists "
                f"for this store overlapping the selected date range "
                f"({overlapping.start_date.date()} to {overlapping.end_date.date()})."
            )

        target = StoreTarget(
            store_id=store.id,
            target_type=data.target_type.lower(),
            target_value=data.target_value,
            period=data.period.lower(),
            start_date=datetime.combine(start_date, time.min),
            end_date=datetime.combine(end_date, time.max),
            status=data.status.lower(),
        )
        db.add(target)
        db.commit()
        db.refresh(target)

        self._audit(
            user,
            "store_target_create",
            "store_target",
            target.id,
            details={
                "store_id": store.id,
                "target_type": target.target_type,
                "target_value": str(target.target_value),
                "period": target.period,
                "start_date": str(target.start_date.date()),
                "end_date": str(target.end_date.date()),
            },
            store=store,
        )

        return StoreTargetResponse(
            id=target.id,
            store_id=target.store_id,
            store_name=store.name,
            target_type=target.target_type,
            target_value=target.target_value,
            period=target.period,
            start_date=target.start_date,
            end_date=target.end_date,
            status=target.status,
            created_at=target.created_at,
            updated_at=target.updated_at,
        )

    def update_store_target(
        self, db, user: User, target_id: int, data: StoreTargetRequest
    ) -> StoreTargetResponse:
        store = self._get_manager_store(db, user)
        target = (
            db.query(StoreTarget)
            .filter(
                StoreTarget.store_id == store.id,
                StoreTarget.id == target_id,
            )
            .first()
        )
        if not target:
            raise NotFoundException("Store target not found")

        start_date = _as_date(data.start_date)
        end_date = _as_date(data.end_date)

        # Validation: prevent overlapping active targets (excluding self)
        overlapping = (
            db.query(StoreTarget)
            .filter(
                StoreTarget.store_id == store.id,
                StoreTarget.status == "active",
                StoreTarget.target_type == data.target_type.lower(),
                StoreTarget.period == data.period.lower(),
                StoreTarget.id != target_id,
                StoreTarget.start_date <= datetime.combine(end_date, time.max),
                StoreTarget.end_date >= datetime.combine(start_date, time.min),
            )
            .first()
        )
        if overlapping:
            raise ConflictException(
                f"An active {data.target_type} {data.period} target already exists "
                f"for this store overlapping the selected date range."
            )

        old_values = {
            "target_type": target.target_type,
            "target_value": str(target.target_value),
            "period": target.period,
            "start_date": str(target.start_date.date()),
            "end_date": str(target.end_date.date()),
            "status": target.status,
        }

        target.target_type = data.target_type.lower()
        target.target_value = data.target_value
        target.period = data.period.lower()
        target.start_date = datetime.combine(start_date, time.min)
        target.end_date = datetime.combine(end_date, time.max)
        target.status = data.status.lower()
        db.add(target)
        db.commit()
        db.refresh(target)

        self._audit(
            user,
            "store_target_update",
            "store_target",
            target.id,
            details={
                "old_values": old_values,
                "new_values": {
                    "target_type": target.target_type,
                    "target_value": str(target.target_value),
                    "period": target.period,
                    "start_date": str(target.start_date.date()),
                    "end_date": str(target.end_date.date()),
                    "status": target.status,
                },
                "store_id": store.id,
            },
            store=store,
        )

        return StoreTargetResponse(
            id=target.id,
            store_id=target.store_id,
            store_name=store.name,
            target_type=target.target_type,
            target_value=target.target_value,
            period=target.period,
            start_date=target.start_date,
            end_date=target.end_date,
            status=target.status,
            created_at=target.created_at,
            updated_at=target.updated_at,
        )

    def deactivate_store_target(self, db, user: User, target_id: int):
        store = self._get_manager_store(db, user)
        target = (
            db.query(StoreTarget)
            .filter(
                StoreTarget.store_id == store.id,
                StoreTarget.id == target_id,
            )
            .first()
        )
        if not target:
            raise NotFoundException("Store target not found")
        if target.status == "inactive":
            raise ConflictException("Target is already inactive")

        target.status = "inactive"
        db.add(target)
        db.commit()

        self._audit(
            user,
            "store_target_deactivate",
            "store_target",
            target.id,
            details={"store_id": store.id, "target_type": target.target_type},
            store=store,
        )

        return {"id": target.id, "status": target.status, "message": "Target deactivated"}

    # ------------------------------------------------------------------
    # Store Transfer Approval
    # ------------------------------------------------------------------
    def list_store_transfers(
        self, db, user: User, status: Optional[str] = None, limit: int = 50, offset: int = 0
    ):
        store = self._get_manager_store(db, user)
        query = (
            db.query(StoreTransfer)
            .filter(
                or_(
                    StoreTransfer.source_store_id == store.id,
                    StoreTransfer.destination_store_id == store.id,
                ),
            )
        )
        if status:
            query = query.filter(StoreTransfer.status == status)
        query = query.order_by(StoreTransfer.created_at.desc())
        total = query.count()
        transfers = query.offset(offset).limit(limit).all()
        items = []
        for t in transfers:
            items.append(
                {
                    "id": t.id,
                    "transfer_number": t.transfer_number,
                    "source_store_id": t.source_store_id,
                    "destination_store_id": t.destination_store_id,
                    "status": t.status,
                    "rejection_reason": t.rejection_reason,
                    "approved_by": t.approved_by,
                    "created_at": t.created_at,
                }
            )
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def _can_act_on_transfer(self, user: User, store: Store, transfer: StoreTransfer) -> bool:
        """A manager can act on a transfer only if their store is source or destination."""
        return (
            transfer.source_store_id == store.id
            or transfer.destination_store_id == store.id
        )

    def approve_transfer(self, db, user: User, transfer_id: int) -> TransferApprovalResponse:
        store = self._get_manager_store(db, user)
        transfer = (
            db.query(StoreTransfer)
            .filter(
                StoreTransfer.id == transfer_id,
            )
            .first()
        )
        if not transfer:
            raise NotFoundException("Store transfer not found")
        if not self._can_act_on_transfer(user, store, transfer):
            raise ForbiddenException(
                "You are not authorized to act on this transfer for your store"
            )

        # Business rule: only the destination store manager can approve (receipt)
        if transfer.destination_store_id != store.id:
            raise ForbiddenException(
                "Only the destination store manager can approve this transfer"
            )

        if transfer.status != "Pending":
            raise ConflictException(f"Transfer already {transfer.status.lower()}, cannot approve")

        transfer.status = "Approved"
        transfer.approved_by = user.id
        transfer.rejection_reason = None
        db.add(transfer)
        db.commit()
        db.refresh(transfer)

        self._audit(
            user,
            "transfer_approve",
            "store_transfer",
            transfer.id,
            details={
                "store_id": store.id,
                "transfer_number": transfer.transfer_number,
                "source_store_id": transfer.source_store_id,
                "destination_store_id": transfer.destination_store_id,
            },
            store=store,
        )

        return TransferApprovalResponse(
            id=transfer.id,
            transfer_number=transfer.transfer_number,
            source_store_id=transfer.source_store_id,
            destination_store_id=transfer.destination_store_id,
            status=transfer.status,
            approved_by=transfer.approved_by,
            approved_by_name=user.full_name,
            approved_at=transfer.created_at,
            rejection_reason=transfer.rejection_reason,
            message="Transfer approved",
        )

    def reject_transfer(
        self, db, user: User, transfer_id: int, data: TransferActionRequest
    ) -> TransferApprovalResponse:
        store = self._get_manager_store(db, user)
        transfer = (
            db.query(StoreTransfer)
            .filter(
                StoreTransfer.id == transfer_id,
            )
            .first()
        )
        if not transfer:
            raise NotFoundException("Store transfer not found")
        if not self._can_act_on_transfer(user, store, transfer):
            raise ForbiddenException(
                "You are not authorized to act on this transfer for your store"
            )

        # Business rule: either source or destination manager can reject
        if transfer.status != "Pending":
            raise ConflictException(f"Transfer already {transfer.status.lower()}, cannot reject")

        transfer.status = "Rejected"
        transfer.rejection_reason = data.reason or "Rejected by store manager"
        db.add(transfer)
        db.commit()
        db.refresh(transfer)

        self._audit(
            user,
            "transfer_reject",
            "store_transfer",
            transfer.id,
            details={
                "store_id": store.id,
                "transfer_number": transfer.transfer_number,
                "rejection_reason": transfer.rejection_reason,
            },
            store=store,
        )

        return TransferApprovalResponse(
            id=transfer.id,
            transfer_number=transfer.transfer_number,
            source_store_id=transfer.source_store_id,
            destination_store_id=transfer.destination_store_id,
            status=transfer.status,
            approved_by=user.id,
            approved_by_name=user.full_name,
            approved_at=transfer.created_at,
            rejection_reason=transfer.rejection_reason,
            message="Transfer rejected",
        )

    # ------------------------------------------------------------------
    # Refund Approval
    # ------------------------------------------------------------------
    def list_pending_refunds(
        self, db, user: User, limit: int = 50, offset: int = 0
    ):
        store = self._get_manager_store(db, user)
        query = (
            db.query(Refund)
            .join(Invoice, Invoice.id == Refund.invoice_id)
            .filter(
                Refund.tenant_id == user.tenant_id,
                Invoice.store_id == store.id,
                Refund.status == "pending",
            )
            .order_by(Refund.initiated_at.desc().nullslast())
        )
        total = query.count()
        refunds = query.offset(offset).limit(limit).all()
        items = []
        for r in refunds:
            items.append(
                {
                    "id": r.id,
                    "refund_reference": r.refund_reference,
                    "invoice_number": r.invoice_number,
                    "customer_name": r.customer_name,
                    "refund_amount": r.refund_amount,
                    "refund_method": r.refund_method,
                    "status": r.status,
                    "initiated_at": r.initiated_at,
                    "reason": r.reason,
                    "store_id": r.store_id,
                }
            )
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def approve_refund(
        self, db, user: User, refund_id: int
    ) -> RefundApprovalResponse:
        store = self._get_manager_store(db, user)
        refund = (
            db.query(Refund)
            .join(Invoice, Invoice.id == Refund.invoice_id)
            .filter(
                Refund.id == refund_id,
                Refund.tenant_id == user.tenant_id,
                Invoice.store_id == store.id,
                Refund.status == "pending",
            )
            .first()
        )
        if not refund:
            raise NotFoundException("Pending refund not found")

        # Validation: refund amount must not exceed invoice total (refundable amount)
        invoice = refund.invoice
        if invoice and refund.refund_amount > invoice.total_amount:
            raise ConflictException(
                f"Refund amount {refund.refund_amount} exceeds invoice total "
                f"{invoice.total_amount}; cannot approve."
            )

        old_status = refund.status
        refund.status = "approved"
        refund.approved_by = user.id
        db.add(refund)
        db.commit()
        db.refresh(refund)

        self._audit(
            user,
            "refund_approve",
            "refund",
            refund.id,
            details={
                "store_id": store.id,
                "refund_reference": refund.refund_reference,
                "invoice_number": refund.invoice_number,
                "refund_amount": str(refund.refund_amount),
                "old_status": old_status,
                "new_status": refund.status,
            },
            store=store,
        )

        return RefundApprovalResponse(
            id=refund.id,
            refund_reference=refund.refund_reference,
            invoice_number=refund.invoice_number,
            customer_name=refund.customer_name,
            refund_amount=refund.refund_amount,
            status=refund.status,
            approved_by=refund.approved_by,
            approved_by_name=user.full_name,
            message="Refund approved",
        )

    def reject_refund(
        self, db, user: User, refund_id: int, data: RefundActionRequest
    ) -> RefundApprovalResponse:
        store = self._get_manager_store(db, user)
        refund = (
            db.query(Refund)
            .join(Invoice, Invoice.id == Refund.invoice_id)
            .filter(
                Refund.id == refund_id,
                Refund.tenant_id == user.tenant_id,
                Invoice.store_id == store.id,
                Refund.status == "pending",
            )
            .first()
        )
        if not refund:
            raise NotFoundException("Pending refund not found")

        old_status = refund.status
        refund.status = "rejected"
        refund.reason = data.reason or "Rejected by store manager"
        db.add(refund)
        db.commit()
        db.refresh(refund)

        self._audit(
            user,
            "refund_reject",
            "refund",
            refund.id,
            details={
                "store_id": store.id,
                "refund_reference": refund.refund_reference,
                "invoice_number": refund.invoice_number,
                "refund_amount": str(refund.refund_amount),
                "old_status": old_status,
                "new_status": refund.status,
                "rejection_reason": refund.reason,
            },
            store=store,
        )

        return RefundApprovalResponse(
            id=refund.id,
            refund_reference=refund.refund_reference,
            invoice_number=refund.invoice_number,
            customer_name=refund.customer_name,
            refund_amount=refund.refund_amount,
            status=refund.status,
            approved_by=user.id,
            approved_by_name=user.full_name,
            message="Refund rejected",
        )

    # ------------------------------------------------------------------
    # Order Return Approval
    # ------------------------------------------------------------------
    def list_pending_returns(
        self, db, user: User, limit: int = 50, offset: int = 0
    ):
        store = self._get_manager_store(db, user)
        query = (
            db.query(OrderReturn)
            .join(Order, Order.id == OrderReturn.order_id)
            .filter(
                OrderReturn.tenant_id == user.tenant_id,
                Order.store_id == store.id,
                OrderReturn.status == "requested",
            )
            .order_by(OrderReturn.created_at.desc())
        )
        total = query.count()
        returns = query.offset(offset).limit(limit).all()
        items = []
        for r in returns:
            items.append(
                {
                    "id": r.id,
                    "return_number": r.return_number,
                    "order_number": r.order.order_number if r.order else None,
                    "customer_name": (r.customer.name if r.customer else None),
                    "total_amount": r.total_amount,
                    "refund_amount": r.refund_amount,
                    "status": r.status,
                    "reason": r.reason,
                    "created_at": r.created_at,
                    "store_id": r.order.store_id if r.order else None,
                }
            )
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def approve_return(
        self, db, user: User, return_id: int
    ) -> OrderReturnApprovalResponse:
        store = self._get_manager_store(db, user)
        ret = (
            db.query(OrderReturn)
            .join(Order, Order.id == OrderReturn.order_id)
            .filter(
                OrderReturn.id == return_id,
                OrderReturn.tenant_id == user.tenant_id,
                Order.store_id == store.id,
                OrderReturn.status == "requested",
            )
            .first()
        )
        if not ret:
            raise NotFoundException("Pending return not found")

        old_status = ret.status
        ret.status = "approved"
        ret.approved_by_id = user.id
        ret.approved_at = datetime.utcnow()
        db.add(ret)
        db.commit()
        db.refresh(ret)

        self._audit(
            user,
            "return_approve",
            "order_return",
            ret.id,
            details={
                "store_id": store.id,
                "return_number": ret.return_number,
                "order_number": ret.order.order_number if ret.order else None,
                "total_amount": str(ret.total_amount),
                "refund_amount": str(ret.refund_amount),
                "old_status": old_status,
                "new_status": ret.status,
            },
            store=store,
        )

        return OrderReturnApprovalResponse(
            id=ret.id,
            return_number=ret.return_number,
            order_number=ret.order.order_number if ret.order else None,
            customer_name=(ret.customer.name if ret.customer else None),
            total_amount=ret.total_amount,
            refund_amount=ret.refund_amount,
            status=ret.status,
            approved_by=ret.approved_by_id,
            approved_by_name=user.full_name,
            approved_at=ret.approved_at,
            rejection_reason=ret.rejection_reason,
            message="Return approved",
        )

    def reject_return(
        self, db, user: User, return_id: int, data: OrderReturnActionRequest
    ) -> OrderReturnApprovalResponse:
        store = self._get_manager_store(db, user)
        ret = (
            db.query(OrderReturn)
            .join(Order, Order.id == OrderReturn.order_id)
            .filter(
                OrderReturn.id == return_id,
                OrderReturn.tenant_id == user.tenant_id,
                Order.store_id == store.id,
                OrderReturn.status == "requested",
            )
            .first()
        )
        if not ret:
            raise NotFoundException("Pending return not found")

        old_status = ret.status
        ret.status = "rejected"
        ret.rejected_by_id = user.id
        ret.rejected_at = datetime.utcnow()
        ret.rejection_reason = data.reason or "Rejected by store manager"
        db.add(ret)
        db.commit()
        db.refresh(ret)

        self._audit(
            user,
            "return_reject",
            "order_return",
            ret.id,
            details={
                "store_id": store.id,
                "return_number": ret.return_number,
                "order_number": ret.order.order_number if ret.order else None,
                "total_amount": str(ret.total_amount),
                "old_status": old_status,
                "new_status": ret.status,
                "rejection_reason": ret.rejection_reason,
            },
            store=store,
        )

        return OrderReturnApprovalResponse(
            id=ret.id,
            return_number=ret.return_number,
            order_number=ret.order.order_number if ret.order else None,
            customer_name=(ret.customer.name if ret.customer else None),
            total_amount=ret.total_amount,
            refund_amount=ret.refund_amount,
            status=ret.status,
            approved_by=user.id,
            approved_by_name=user.full_name,
            approved_at=None,
            rejection_reason=ret.rejection_reason,
            message="Return rejected",
        )

    # ------------------------------------------------------------------
    # Cash Variance Report
    # ------------------------------------------------------------------
    def get_cash_variance_report(
        self, db, user: User, report_date: date
    ) -> CashVarianceReport:
        store = self._get_manager_store(db, user)
        start_dt = datetime.combine(report_date, time.min)
        end_dt = datetime.combine(report_date, time.max)

        shifts = (
            db.query(POSShift)
            .filter(
                POSShift.tenant_id == user.tenant_id,
                POSShift.store_id == store.id,
                POSShift.opened_at >= start_dt,
                POSShift.opened_at <= end_dt,
            )
            .order_by(POSShift.opened_at.desc())
            .all()
        )

        items = []
        total_expected = Decimal("0.00")
        total_counted = Decimal("0.00")
        total_variance = Decimal("0.00")
        open_count = 0
        closed_count = 0
        variance_count = 0

        for s in shifts:
            if s.status == "open":
                open_count += 1
                continue
            closed_count += 1
            expected = s.expected_cash or Decimal("0.00")
            counted = s.closing_cash_counted or Decimal("0.00")
            variance = counted - expected
            vs = (
                "exact"
                if variance == Decimal("0.00")
                else ("over" if variance > Decimal("0.00") else "short")
            )
            if variance != Decimal("0.00"):
                variance_count += 1
            total_expected += expected
            total_counted += counted
            total_variance += variance
            items.append(
                CashVarianceItem(
                    shift_id=s.id,
                    cashier_id=s.cashier_id,
                    cashier_name=(s.cashier.full_name if s.cashier else ""),
                    register_id=s.register_id,
                    opened_at=s.opened_at,
                    closed_at=s.closed_at,
                    expected_cash=expected,
                    counted_cash=counted,
                    variance=variance,
                    variance_status=vs,
                )
            )

        return CashVarianceReport(
            store_id=store.id,
            store_name=store.name,
            date=report_date,
            total_expected=total_expected,
            total_counted=total_counted,
            total_variance=total_variance,
            open_shifts_count=open_count,
            closed_shifts_count=closed_count,
            variance_shifts_count=variance_count,
            items=items,
        )

    def export_cash_variance_csv(self, db, user: User, report_date: date) -> StreamingResponse:
        report = self.get_cash_variance_report(db, user, report_date)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "shift_id",
                "cashier_id",
                "cashier_name",
                "register_id",
                "opened_at",
                "closed_at",
                "expected_cash",
                "counted_cash",
                "variance",
                "variance_status",
            ]
        )
        for item in report.items:
            writer.writerow(
                [
                    item.shift_id,
                    item.cashier_id,
                    item.cashier_name,
                    item.register_id or "",
                    item.opened_at.isoformat() if item.opened_at else "",
                    item.closed_at.isoformat() if item.closed_at else "",
                    item.expected_cash,
                    item.counted_cash or "",
                    item.variance or "",
                    item.variance_status or "",
                ]
            )
        writer.writerow([])
        writer.writerow(
            [
                "TOTAL_EXPECTED",
                str(report.total_expected),
                "TOTAL_COUNTED",
                str(report.total_counted),
                "TOTAL_VARIANCE",
                str(report.total_variance),
                "VARIANCE_SHIFTS",
                report.variance_shifts_count,
                "",
                "",
            ]
        )
        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="cash_variance_{report_date.isoformat()}.csv"'
            },
        )

    # ------------------------------------------------------------------
    # Daily Sales Report
    # ------------------------------------------------------------------
    def get_daily_sales_report(
        self, db, user: User, start_date: date, end_date: date
    ) -> DailySalesReport:
        store = self._get_manager_store(db, user)
        dashboard_repo = DashboardRepository(db)
        end_exclusive = end_date + timedelta(days=1)
        start_dt, end_dt_exclusive = dashboard_repo._datetime_bounds(
            start_date, end_exclusive
        )

        # 1. Active sales aggregated from Order (no Payment/Invoice join -> no duplicate order sums)
        order_rows = (
            db.query(
                Order.created_at,
                Order.total_amount,
            )
            .filter(
                Order.tenant_id == user.tenant_id,
                Order.store_id == store.id,
                func.lower(Order.status).notin_(DashboardRepository.EXCLUDED_SALES_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt_exclusive,
            )
            .all()
        )

        sales_by_date: dict[date, Decimal] = {}
        txns_by_date: dict[date, int] = {}
        for created_at, total_amount in order_rows:
            if created_at is None:
                continue
            d = created_at.date() if isinstance(created_at, datetime) else _as_date(created_at)
            sales_by_date[d] = sales_by_date.get(d, Decimal("0.00")) + Decimal(
                str(total_amount or 0)
            )
            txns_by_date[d] = txns_by_date.get(d, 0) + 1

        # 2. Successful payment breakdown on active store orders
        pay_rows = (
            db.query(
                Payment.created_at,
                Payment.payment_method,
                Payment.amount,
            )
            .join(Order, Order.id == Payment.order_id)
            .filter(
                Payment.tenant_id == user.tenant_id,
                Order.tenant_id == user.tenant_id,
                Order.store_id == store.id,
                func.lower(Order.status).notin_(DashboardRepository.EXCLUDED_SALES_STATUSES),
                func.lower(Payment.status).in_(("completed", "success", "paid")),
                Payment.created_at >= start_dt,
                Payment.created_at < end_dt_exclusive,
            )
            .all()
        )

        pay_by_date: dict[date, dict[str, Decimal]] = {}
        for created_at, method, amount in pay_rows:
            if created_at is None:
                continue
            d = created_at.date() if isinstance(created_at, datetime) else _as_date(created_at)
            m = (method or "").strip().lower()
            if m == "cash":
                bucket = "cash"
            elif m in ("card", "credit_card", "debit_card"):
                bucket = "card"
            elif m in ("upi", "qr"):
                bucket = "upi"
            else:
                bucket = "other"
            day_buckets = pay_by_date.setdefault(d, {})
            day_buckets[bucket] = day_buckets.get(bucket, Decimal("0.00")) + Decimal(
                str(amount or 0)
            )

        # 3. Settled approved refunds by Refund.created_at, avoiding double deduction for excluded orders
        settled_refund_rows = (
            dashboard_repo._base_settled_refunds_query(
                user.tenant_id,
                store.id,
                start_date,
                end_exclusive,
                exclude_excluded_orders=False,
            )
            .with_entities(
                Refund.created_at,
                Refund.refund_amount,
                Order.status,
            )
            .all()
        )

        display_refund_by_date: dict[date, Decimal] = {}
        deductible_refund_by_date: dict[date, Decimal] = {}
        for created_at, refund_amount, order_status in settled_refund_rows:
            if created_at is None:
                continue
            d = created_at.date() if isinstance(created_at, datetime) else _as_date(created_at)
            amt_dec = Decimal(str(refund_amount or 0))
            display_refund_by_date[d] = display_refund_by_date.get(
                d, Decimal("0.00")
            ) + amt_dec
            if (order_status or "").strip().lower() not in DashboardRepository.EXCLUDED_SALES_STATUSES:
                deductible_refund_by_date[d] = deductible_refund_by_date.get(
                    d, Decimal("0.00")
                ) + amt_dec

        all_dates = sorted(set(sales_by_date) | set(display_refund_by_date))

        items = []
        total_sales = Decimal("0.00")
        total_txns = 0
        total_refund = Decimal("0.00")
        total_deductible_refund = Decimal("0.00")
        for sales_date in all_dates:
            ts = sales_by_date.get(sales_date, Decimal("0.00")).quantize(Decimal("0.01"))
            txn_count = txns_by_date.get(sales_date, 0)
            p = pay_by_date.get(sales_date, {})
            cash_sales = p.get("cash", Decimal("0.00")).quantize(Decimal("0.01"))
            card_sales = p.get("card", Decimal("0.00")).quantize(Decimal("0.01"))
            upi_sales = p.get("upi", Decimal("0.00")).quantize(Decimal("0.01"))
            other_sales = p.get("other", Decimal("0.00")).quantize(Decimal("0.01"))
            refund_amt = display_refund_by_date.get(sales_date, Decimal("0.00")).quantize(
                Decimal("0.01")
            )
            deduct_amt = deductible_refund_by_date.get(
                sales_date, Decimal("0.00")
            ).quantize(Decimal("0.01"))
            net = (ts - deduct_amt).quantize(Decimal("0.01"))
            items.append(
                DailySalesItem(
                    sales_date=sales_date,
                    total_sales=ts,
                    total_transactions=txn_count,
                    cash_sales=cash_sales,
                    card_sales=card_sales,
                    upi_sales=upi_sales,
                    other_sales=other_sales,
                    refund_amount=refund_amt,
                    net_sales=net,
                )
            )
            total_sales += ts
            total_txns += txn_count
            total_refund += refund_amt
            total_deductible_refund += deduct_amt

        return DailySalesReport(
            store_id=store.id,
            store_name=store.name,
            start_date=start_date,
            end_date=end_date,
            total_sales=total_sales.quantize(Decimal("0.01")),
            total_transactions=total_txns,
            total_refund_amount=total_refund.quantize(Decimal("0.01")),
            net_sales=(total_sales - total_deductible_refund).quantize(Decimal("0.01")),
            items=items,
        )

    def export_daily_sales_csv(self, db, user: User, start_date: date, end_date: date) -> StreamingResponse:
        report = self.get_daily_sales_report(db, user, start_date, end_date)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "sales_date",
                "total_sales",
                "total_transactions",
                "cash_sales",
                "card_sales",
                "upi_sales",
                "other_sales",
                "refund_amount",
                "net_sales",
            ]
        )
        for item in report.items:
            writer.writerow(
                [
                    item.sales_date.isoformat() if hasattr(item.sales_date, "isoformat") else item.sales_date,
                    item.total_sales,
                    item.total_transactions,
                    item.cash_sales,
                    item.card_sales,
                    item.upi_sales,
                    item.other_sales,
                    item.refund_amount,
                    item.net_sales,
                ]
            )
        writer.writerow([])
        writer.writerow(
            [
                "TOTAL_SALES",
                str(report.total_sales),
                "TOTAL_TRANSACTIONS",
                report.total_transactions,
                "TOTAL_REFUND",
                str(report.total_refund_amount),
                "NET_SALES",
                str(report.net_sales),
                "",
            ]
        )
        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="daily_sales_{start_date.isoformat()}_to_{end_date.isoformat()}.csv"'
            },
        )

    def get_overview(
        self,
        user: User,
        period: str = "this_month",
        overview_period: str = "this_year",
        top_products_limit: int = 10,
    ) -> dict:
        """Build manager overview KPIs and summary metrics for the user's active assigned store."""
        db = self.db
        resolved_store_id = resolve_authorized_store_id(
            db,
            user,
            None,
            allow_tenant_default=False,
            require_active=True,
            missing_store_msg="Assigned store is unavailable or inactive",
            cross_store_msg="Access denied: cannot view overview for another store",
        )
        store = (
            db.query(Store)
            .filter(
                Store.id == resolved_store_id,
                Store.tenant_id == user.tenant_id,
                Store.is_active.is_(True),
            )
            .first()
        )
        if not store:
            raise ForbiddenException("Assigned store is unavailable or inactive")

        dashboard_data = DashboardService(db).get_dashboard(
            tenant_id=user.tenant_id,
            store_id=store.id,
            period=period,
            overview_period=overview_period,
            top_products_limit=top_products_limit,
        )

        open_shifts = (
            db.query(POSShift)
            .filter(
                POSShift.tenant_id == user.tenant_id,
                POSShift.store_id == store.id,
                POSShift.status == "open",
            )
            .all()
        )
        open_drawer_cash = sum(
            float(getattr(s, "opening_cash_float", 0) or 0) for s in open_shifts
        )

        pending_refunds_count = (
            db.query(func.count(Refund.id))
            .join(Invoice, Invoice.id == Refund.invoice_id)
            .filter(
                Refund.tenant_id == user.tenant_id,
                Invoice.store_id == store.id,
                Refund.status == "pending",
            )
            .scalar()
            or 0
        )

        pending_returns_count = (
            db.query(func.count(OrderReturn.id))
            .join(Order, Order.id == OrderReturn.order_id)
            .filter(
                OrderReturn.tenant_id == user.tenant_id,
                Order.store_id == store.id,
                OrderReturn.status == "requested",
            )
            .scalar()
            or 0
        )

        pending_transfers_count = (
            db.query(func.count(StoreTransfer.id))
            .filter(
                or_(
                    StoreTransfer.source_store_id == store.id,
                    StoreTransfer.destination_store_id == store.id,
                ),
                StoreTransfer.status.in_(["Draft", "Pending", "Approved", "In Transit"]),
            )
            .scalar()
            or 0
        )

        today = date.today()
        today_end = today + timedelta(days=1)
        dashboard_repo = DashboardRepository(db)
        today_start_dt, today_end_dt = dashboard_repo._datetime_bounds(today, today_end)
        month_days = calendar.monthrange(today.year, today.month)[1]

        active_targets = dashboard_repo._load_active_targets(
            tenant_id=user.tenant_id,
            store_id=store.id,
            start_date=today,
            end_date=today_end,
        )
        daily_target_val = round(
            float(
                dashboard_repo._resolve_store_target_for_window(
                    active_targets,
                    "sales",
                    "day",
                    month_days,
                    today_start_dt,
                    today_end_dt,
                )
                or 0.0
            ),
            2,
        )

        today_sales_val = float(dashboard_data.get("today_sales") or 0)
        target_pct = (
            round((today_sales_val / daily_target_val) * 100.0, 2)
            if daily_target_val > 0
            else float(dashboard_data.get("sales_achievement_percentage") or 0)
        )

        dashboard_data["manager_summary"] = ManagerOverviewMetrics(
            today_sales=today_sales_val,
            daily_target=daily_target_val,
            target_achievement_pct=target_pct,
            open_shifts_count=len(open_shifts),
            open_drawer_cash=round(open_drawer_cash, 2),
            pending_refunds_count=int(pending_refunds_count),
            pending_returns_count=int(pending_returns_count),
            pending_transfers_count=int(pending_transfers_count),
            low_stock_count=int(dashboard_data.get("low_stock_products") or 0),
            expiring_soon_count=int(dashboard_data.get("near_expiry_products") or 0),
        )
        return dashboard_data
