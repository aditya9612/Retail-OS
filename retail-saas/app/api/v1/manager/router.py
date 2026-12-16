
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import require_permission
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
from app.services.dashboard_service import DashboardService


router = APIRouter(
    prefix="/manager",
    tags=["Store Manager"],
)


def _get_manager_store(
    db: Session,
    user: User,
) -> Store:
    """
    Return the authenticated Manager's assigned active store.

    This endpoint deliberately does not accept a store ID from
    query parameters, request bodies, or X-Store-Id headers.
    """

    if not user.role or user.role.name.lower() != "manager":
        raise HTTPException(
            status_code=403,
            detail="Only Store Managers can access this endpoint",
        )

    if not user.tenant_id or not user.store_id:
        raise HTTPException(
            status_code=403,
            detail="Manager does not have an assigned store",
        )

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

    return store


@router.get(
    "/overview",
    response_model=DashboardResponse,
    summary="Get Store Manager dashboard overview",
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
    user: User = Depends(
        require_permission("dashboard:read", "dashboard:view")
    ),
    db: Session = Depends(get_db),
):
    store = _get_manager_store(db, user)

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
