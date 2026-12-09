
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import require_permission, resolve_effective_store_id
from app.models.user import User
from app.schemas.dashboard import (
    DashboardOverviewResponse,
    DashboardResponse,
    RecentTransactionsResponse,
    RevenueVsCostResponse,
    TopProductsResponse,
)
from app.services.dashboard_service import DashboardService


router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


def _resolve_effective_store_id(
    db: Session,
    user: User,
    store_id: Optional[int],
) -> Optional[int]:
    return resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Store staff are not authorized to access other stores' dashboard data",
    )


@router.get(
    "",
    response_model=DashboardResponse,
    summary="Get dashboard summary and KPI metrics",
)
def dashboard(
    period: str = Query(
        default="this_month",
        description="KPI period: this_month, last_month, or this_year",
        pattern="^(this_month|last_month|this_year)$",
    ),
    overview_period: str = Query(
        default="this_year",
        description="Sales overview chart period: this_month, last_month, or this_year",
        pattern="^(this_month|last_month|this_year)$",
    ),
    top_products_limit: int = Query(
        default=10,
        ge=1,
        le=100,
        description="Number of top products to return",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID filter",
    ),
    user: User = Depends(require_permission("dashboard:read", "dashboard:view")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_effective_store_id(
        db,
        user,
        store_id,
    )

    return DashboardService(db).get_dashboard(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        period=period,
        overview_period=overview_period,
        top_products_limit=top_products_limit,
    )


@router.get(
    "/overview",
    response_model=DashboardOverviewResponse,
    summary="Get dashboard sales overview",
    include_in_schema=False,
)
def dashboard_overview(
    period: str = Query(
        default="this_year",
        description="Overview period: this_month, last_month, or this_year",
        pattern="^(this_month|last_month|this_year)$",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID filter",
    ),
    user: User = Depends(require_permission("dashboard:read", "dashboard:view")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_effective_store_id(
        db,
        user,
        store_id,
    )

    return DashboardService(db).get_dashboard_overview(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        period=period,
    )


@router.get(
    "/revenue-vs-cost",
    response_model=RevenueVsCostResponse,
    summary="Get revenue, cost, gross profit, and gross margin",
    include_in_schema=False,
)
def revenue_vs_cost(
    period: str = Query(
        default="this_month",
        description="Revenue period: this_month, last_month, or this_year",
        pattern="^(this_month|last_month|this_year)$",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID filter",
    ),
    user: User = Depends(require_permission("dashboard:read", "dashboard:view")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_effective_store_id(
        db,
        user,
        store_id,
    )

    return DashboardService(db).get_revenue_vs_cost(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        period=period,
    )


@router.get(
    "/top-products",
    response_model=TopProductsResponse,
    summary="Get top selling products",
    include_in_schema=False,
)
def top_products(
    limit: int = Query(
        default=10,
        ge=1,
        le=100,
        description="Number of top products to return",
    ),
    period: Optional[str] = Query(
        default=None,
        description="Optional period filter: this_month, last_month, or this_year",
        pattern="^(this_month|last_month|this_year)$",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID filter",
    ),
    user: User = Depends(require_permission("dashboard:read", "dashboard:view")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_effective_store_id(
        db,
        user,
        store_id,
    )

    return DashboardService(db).get_top_products(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        limit=limit,
        period=period,
    )


@router.get(
    "/recent-transactions",
    response_model=RecentTransactionsResponse,
    summary="Get latest orders and payment statuses",
    include_in_schema=False,
)
def recent_transactions(
    limit: int = Query(
        default=10,
        ge=1,
        le=100,
        description="Number of recent transactions to return",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID filter",
    ),
    user: User = Depends(require_permission("dashboard:read", "dashboard:view")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_effective_store_id(
        db,
        user,
        store_id,
    )

    return DashboardService(db).get_recent_transactions(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        limit=limit,
    )