from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user, require_permission
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.order_return import OrderReturn
from app.models.pos_shift import POSShift
from app.models.refund import Refund
from app.models.store import Store
from app.models.store_target import StoreTarget
from app.models.store_transfer import StoreTransfer
from app.models.user import User
from app.schemas.dashboard import DashboardResponse, ManagerOverviewMetrics
from app.schemas.manager import (
    CashVarianceReport,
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
from app.services.dashboard_service import DashboardService
from app.services.manager_service import ManagerService


router = APIRouter(
    prefix="/manager",
    tags=["Store Manager"],
)


def _get_service(db: Session = Depends(get_db)):
    return ManagerService(db)


def _require_manager(user: User = Depends(get_current_user)) -> User:
    if not user.role or user.role.name.lower() != "manager":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Store Managers can access this endpoint",
        )
    return user

# ========================================================================
# Manager Profile
# ========================================================================

@router.get(
    "/profile",
    response_model=ManagerProfileResponse,
    summary="Get manager profile and assigned store details",
)
def get_manager_profile(
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.get_manager_profile(
        db=db,
        user=user,
    )


# ========================================================================
# Shift Management
# ========================================================================

@router.get(
    "/shifts",
    response_model=dict,
    summary="List shifts for the manager's store",
    description="Returns paginated shifts scoped to the authenticated manager's "
    "assigned store. Filter by status (open/closed) and/or cashier.",
)
def list_manager_shifts(
    status: Optional[str] = Query(
        default=None, description="Filter by shift status: open or closed"
    ),
    cashier_id: Optional[int] = Query(default=None, gt=0),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.list_shifts(
        db=db,
        user=user,
        status=status,
        cashier_id=cashier_id,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/shifts/{shift_id}",
    response_model=ShiftDetailResponse,
    summary="Get shift detail with cash movements",
    description="Returns a single shift's details including all cash movements "
    "(drops, payouts, additions, refunds) for manager review.",
)
def get_manager_shift_detail(
    shift_id: int,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.get_shift_detail(db=db, user=user, shift_id=shift_id)


@router.post(
    "/shifts/{shift_id}/close",
    status_code=status.HTTP_200_OK,
    summary="Manager force-close an open shift",
    description="Closes an open POS shift and performs cash reconciliation. "
    "Expected cash is computed from cash movements on the shift. "
    "Requires `pos:shift_manage` permission. A shift can only be closed once.",
    dependencies=[Depends(require_permission("pos:shift_manage"))],
    responses={
        403: {"description": "Not a manager or not authorized for this store"},
        404: {"description": "Shift not found for this store"},
        409: {"description": "Shift is already closed"},
    },
)
def close_shift_by_manager(
    shift_id: int,
    payload: ShiftCloseByManagerRequest,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.close_shift_by_manager(
        db=db, user=user, shift_id=shift_id, data=payload
    )


# ========================================================================
# Store Targets
# ========================================================================

@router.get(
    "/targets",
    response_model=list[StoreTargetResponse],
    summary="List store sales targets",
    description="Returns active (or all) sales targets for the manager's store. "
    "Requires `store_targets:read`.",
    dependencies=[Depends(require_permission("store_targets:read"))],
)
def list_store_targets(
    active_only: bool = Query(default=True),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.list_store_targets(db=db, user=user, active_only=active_only)


@router.post(
    "/targets",
    response_model=StoreTargetResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a store sales target",
    description="Creates a daily/monthly/yearly sales target. Overlapping active "
    "targets for the same store, type and period are rejected. "
    "Requires `store_targets:create`.",
    dependencies=[Depends(require_permission("store_targets:create"))],
    responses={
        403: {"description": "Not a manager or missing permission"},
        409: {"description": "Overlapping active target already exists"},
    },
)
def create_store_target(
    payload: StoreTargetRequest,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.create_store_target(db=db, user=user, data=payload)


@router.put(
    "/targets/{target_id}",
    response_model=StoreTargetResponse,
    summary="Update a store sales target",
    description="Updates an existing target. Overlapping active targets are "
    "rejected (excluding the target being updated). "
    "Requires `store_targets:update`.",
    dependencies=[Depends(require_permission("store_targets:update"))],
    responses={
        403: {"description": "Not a manager or missing permission"},
        404: {"description": "Target not found"},
        409: {"description": "Overlapping active target already exists"},
    },
)
def update_store_target(
    target_id: int,
    payload: StoreTargetRequest,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.update_store_target(
        db=db, user=user, target_id=target_id, data=payload
    )


@router.delete(
    "/targets/{target_id}",
    status_code=status.HTTP_200_OK,
    summary="Deactivate a store sales target",
    description="Soft-deactivates a target by setting status to 'inactive'. "
    "Requires `store_targets:delete`.",
    dependencies=[Depends(require_permission("store_targets:delete"))],
    responses={
        403: {"description": "Not a manager or missing permission"},
        404: {"description": "Target not found"},
        409: {"description": "Target is already inactive"},
    },
)
def deactivate_store_target(
    target_id: int,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.deactivate_store_target(db=db, user=user, target_id=target_id)


# ========================================================================
# Store Transfer Approval
# ========================================================================

@router.get(
    "/transfers",
    response_model=dict,
    summary="List store transfers involving the manager's store",
    description="Returns transfers where the manager's store is source or "
    "destination. Filter by status. Requires `store_transfers:read`.",
    dependencies=[Depends(require_permission("store_transfers:read"))],
)
def list_store_transfers(
    status: Optional[str] = Query(
        default=None, description="Draft, Pending, Approved, Rejected, In Transit"
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.list_store_transfers(
        db=db, user=user, status=status, limit=limit, offset=offset
    )


@router.post(
    "/transfers/{transfer_id}/approve",
    response_model=TransferApprovalResponse,
    summary="Approve a pending store transfer",
    description="Approves a Pending transfer. Only the destination store manager "
    "(receiving side) can approve. Requires `store_transfers:update`.",
    dependencies=[Depends(require_permission("store_transfers:update"))],
    responses={
        403: {"description": "Not authorized (wrong store or not destination manager)"},
        404: {"description": "Transfer not found"},
        409: {"description": "Transfer is not in Pending status"},
    },
)
def approve_store_transfer(
    transfer_id: int,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.approve_transfer(db=db, user=user, transfer_id=transfer_id)


@router.post(
    "/transfers/{transfer_id}/reject",
    response_model=TransferApprovalResponse,
    summary="Reject a pending store transfer",
    description="Rejects a Pending transfer. Either source or destination store "
    "manager can reject. Requires `store_transfers:update`.",
    dependencies=[Depends(require_permission("store_transfers:update"))],
    responses={
        403: {"description": "Not authorized for this store"},
        404: {"description": "Transfer not found"},
        409: {"description": "Transfer is not in Pending status"},
    },
)
def reject_store_transfer(
    transfer_id: int,
    payload: TransferActionRequest,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.reject_transfer(
        db=db, user=user, transfer_id=transfer_id, data=payload
    )


# ========================================================================
# Refund Approval
# ========================================================================

@router.get(
    "/refunds",
    response_model=dict,
    summary="List pending refunds for the manager's store",
    description="Returns pending refunds joined to invoices scoped to the "
    "manager's store. Requires `refunds:read`.",
    dependencies=[Depends(require_permission("refunds:read"))],
)
def list_pending_refunds(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.list_pending_refunds(db=db, user=user, limit=limit, offset=offset)


@router.post(
    "/refunds/{refund_id}/approve",
    response_model=RefundApprovalResponse,
    summary="Approve a pending refund",
    description="Approves a pending refund. Refund amount must not exceed the "
    "invoice total. Requires `refunds:update`.",
    dependencies=[Depends(require_permission("refunds:update"))],
    responses={
        403: {"description": "Not a manager or missing permission"},
        404: {"description": "Pending refund not found"},
        409: {"description": "Refund amount exceeds invoice total or already processed"},
    },
)
def approve_refund(
    refund_id: int,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.approve_refund(db=db, user=user, refund_id=refund_id)


@router.post(
    "/refunds/{refund_id}/reject",
    response_model=RefundApprovalResponse,
    summary="Reject a pending refund",
    description="Rejects a pending refund with an optional reason. "
    "Requires `refunds:update`.",
    dependencies=[Depends(require_permission("refunds:update"))],
    responses={
        403: {"description": "Not a manager or missing permission"},
        404: {"description": "Pending refund not found"},
    },
)
def reject_refund(
    refund_id: int,
    payload: RefundActionRequest,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.reject_refund(
        db=db, user=user, refund_id=refund_id, data=payload
    )


# ========================================================================
# Order Return Approval
# ========================================================================

@router.get(
    "/returns",
    response_model=dict,
    summary="List pending order returns for the manager's store",
    description="Returns requested order returns joined to orders scoped to the "
    "manager's store. Requires `order_returns:read`.",
    dependencies=[Depends(require_permission("order_returns:read"))],
)
def list_pending_returns(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.list_pending_returns(db=db, user=user, limit=limit, offset=offset)


@router.post(
    "/returns/{return_id}/approve",
    response_model=OrderReturnApprovalResponse,
    summary="Approve a pending order return",
    description="Approves a requested order return. Requires `order_returns:update`.",
    dependencies=[Depends(require_permission("order_returns:update"))],
    responses={
        403: {"description": "Not a manager or missing permission"},
        404: {"description": "Pending return not found"},
    },
)
def approve_order_return(
    return_id: int,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.approve_return(db=db, user=user, return_id=return_id)


@router.post(
    "/returns/{return_id}/reject",
    response_model=OrderReturnApprovalResponse,
    summary="Reject a pending order return",
    description="Rejects a requested order return with an optional reason. "
    "Requires `order_returns:update`.",
    dependencies=[Depends(require_permission("order_returns:update"))],
    responses={
        403: {"description": "Not a manager or missing permission"},
        404: {"description": "Pending return not found"},
    },
)
def reject_order_return(
    return_id: int,
    payload: OrderReturnActionRequest,
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    return service.reject_return(
        db=db, user=user, return_id=return_id, data=payload
    )


# ========================================================================
# Reports
# ========================================================================

@router.get(
    "/reports/cash-variance",
    response_model=CashVarianceReport,
    summary="Cash variance reconciliation report for a date",
    description="Returns per-shift expected vs counted cash, variance, and "
    "variance status for the given date (defaults to today). "
    "Requires `reports:read`.",
    dependencies=[Depends(require_permission("reports:read"))],
)
def get_cash_variance_report(
    report_date: date = Query(
        default=None, description="Report date (YYYY-MM-DD). Defaults to today."
    ),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    target_date = report_date or date.today()
    return service.get_cash_variance_report(db=db, user=user, report_date=target_date)


@router.get(
    "/reports/cash-variance/export",
    summary="Export cash variance report as CSV",
    description="Downloads the cash variance report as a CSV file. "
    "Requires `reports:read`.",
    dependencies=[Depends(require_permission("reports:read"))],
)
def export_cash_variance_csv(
    report_date: date = Query(
        default=None, description="Report date (YYYY-MM-DD). Defaults to today."
    ),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    target_date = report_date or date.today()
    return service.export_cash_variance_csv(db=db, user=user, report_date=target_date)


@router.get(
    "/reports/daily-sales",
    response_model=DailySalesReport,
    summary="Daily sales report for a date range",
    description="Returns per-day sales, transaction count, payment-method "
    "breakdown, refunds, and net sales for the given date range. "
    "Requires `reports:read`.",
    dependencies=[Depends(require_permission("reports:read"))],
)
def get_daily_sales_report(
    start_date: date = Query(..., description="Start date (YYYY-MM-DD)"),
    end_date: date = Query(..., description="End date (YYYY-MM-DD)"),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    if end_date < start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_date must be on or after start_date",
        )
    return service.get_daily_sales_report(
        db=db, user=user, start_date=start_date, end_date=end_date
    )


@router.get(
    "/reports/daily-sales/export",
    summary="Export daily sales report as CSV",
    description="Downloads the daily sales report as a CSV file. "
    "Requires `reports:read`.",
    dependencies=[Depends(require_permission("reports:read"))],
)
def export_daily_sales_csv(
    start_date: date = Query(..., description="Start date (YYYY-MM-DD)"),
    end_date: date = Query(..., description="End date (YYYY-MM-DD)"),
    user: User = Depends(_require_manager),
    service: ManagerService = Depends(_get_service),
    db: Session = Depends(get_db),
):
    if end_date < start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_date must be on or after start_date",
        )
    return service.export_daily_sales_csv(
        db=db, user=user, start_date=start_date, end_date=end_date
    )


# ========================================================================
# Store Manager Dashboard Overview (existing)
# ========================================================================

@router.get(
    "/overview",
    response_model=DashboardResponse,
    summary="Get Store Manager dashboard overview",
    description="Returns KPI cards and summary metrics for the manager's "
    "assigned store, including today's sales, target achievement, open "
    "shifts, pending refunds/returns/transfers, and low-stock counts.",
)
def manager_overview(
    period: str = Query(
        default="this_month",
        pattern="^(this_month|last_month|this_year)$",
    ),
    overview_period: str = Query(
        default="this_year",
        pattern="^(this_month|last_month|this_year)$",
    ),
    top_products_limit: int = Query(
        default=10,
        ge=1,
        le=100,
    ),
    user: User = Depends(require_permission("dashboard:read", "dashboard:view")),
    db: Session = Depends(get_db),
):
    store = (
        db.query(Store)
        .filter(
            Store.id == user.store_id,
            Store.tenant_id == user.tenant_id,
            Store.is_active.is_(True),
        )
        .first()
    )
    if not store:
        raise HTTPException(
            status_code=403,
            detail="Assigned store is unavailable or inactive",
        )

    dashboard_data = DashboardService(db).get_dashboard(
        tenant_id=user.tenant_id,
        store_id=store.id,
        period=period,
        overview_period=overview_period,
        top_products_limit=top_products_limit,
    )

    now = datetime.utcnow()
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

    active_daily_target = (
        db.query(func.coalesce(func.sum(StoreTarget.target_value), 0))
        .filter(
            StoreTarget.store_id == store.id,
            StoreTarget.status == "active",
            StoreTarget.period == "daily",
            StoreTarget.start_date <= now,
            StoreTarget.end_date >= now,
        )
        .scalar()
        or Decimal("0.00")
    )
    daily_target_val = float(active_daily_target or 0)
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
