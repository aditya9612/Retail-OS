
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import ForbiddenException
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    require_operational_write,
    require_permission,
)
from app.models.user import User
from app.schemas.common import ListWithCountsResponse
from app.schemas.store import (
    StoreCounts,
    StoreCreate,
    StoreDeleteResponse,
    StoreEODCloseRequest,
    StoreEODReportListResponse,
    StoreEODReportResponse,
    StoreInventorySummaryResponse,
    StoreResponse,
    StoreSetMainResponse,
    StoreShareLinkResponse,
    StoreStaffListResponse,
    StoreStatusResponse,
    StoreSummaryResponse,
    StoreUpdate,
)
from app.services.store_service import StoreService

router = APIRouter(
    prefix="/stores",
    tags=["Stores"],
)


def get_store_service(
    db: Session = Depends(get_db),
):
    return StoreService(db)


def _ensure_tenant_wide_store_admin(
    user: User,
    db: Session,
    error_msg: str,
) -> None:
    """Allow only verified tenant-wide admins; reject unassigned non-admin staff."""
    if not is_tenant_wide_authorized(user, db):
        raise ForbiddenException(error_msg)


def _ensure_store_access(
    user: User,
    db: Session,
    store_id: int,
) -> None:
    """Allow tenant-wide admins any store when unscoped (or matching X-Store-Id), or assigned staff strictly their assigned store."""
    enforce_single_store_access(
        db,
        user,
        store_id,
        cross_store_msg="Access denied to this store",
        not_found_msg="Store not found",
    )


# ============================================================
# STORE APIs
# ============================================================

@router.get(
    "/",
    response_model=ListWithCountsResponse[StoreResponse, StoreCounts],
    summary="List Stores",
    description="Store Owner sees all stores in their organization with optional filters. Store-assigned staff only sees their assigned store.",
)
def list_stores(
    is_active: bool | None = Query(
        None,
        description="Filter stores by status: true = active only, false = inactive/deleted only (takes precedence over include_inactive)",
    ),
    include_inactive: bool = Query(
        False,
        description="Include deactivated or soft-deleted stores in the list when is_active is not set",
    ),
    search: str | None = Query(
        None,
        description="Filter stores by name, code, or city",
    ),
    is_warehouse: bool | None = Query(
        None,
        description="Filter by warehouse location (true) or retail outlet (false)",
    ),
    page: Optional[int] = Query(
        None,
        ge=1,
        description="Optional page number",
    ),
    page_size: Optional[int] = Query(
        None,
        ge=1,
        le=100,
        description="Optional items per page",
    ),
    user: User = Depends(
        require_permission("stores:read")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    tenant_wide = is_tenant_wide_authorized(user, service.db)
    if not tenant_wide and user.store_id is None:
        raise ForbiddenException("Access denied: user has no assigned store")

    return service.list_stores_with_counts(
        tenant_id=user.tenant_id,
        store_id=None if tenant_wide else user.store_id,
        include_inactive=include_inactive,
        is_active=is_active,
        search=search,
        is_warehouse=is_warehouse,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/",
    response_model=StoreResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Store",
    description=(
        "Store Owner creates a new store for their organization "
        "under plan limits."
    ),
)
def create_store(
    data: StoreCreate,
    user: User = Depends(require_permission("stores:create")),
    service: StoreService = Depends(get_store_service),
):
    _ensure_tenant_wide_store_admin(
        user, service.db, "Only Store Owner can create new stores"
    )

    return service.create_store(
        user.tenant_id,
        data,
    )


@router.get(
    "/{store_id}",
    response_model=StoreResponse,
    summary="Get Store Details",
    description="Retrieve details of a specific store. Inactive stores are also accessible to authorized admins/staff.",
)
def get_store(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    user: User = Depends(
        require_permission("stores:read")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    _ensure_store_access(user, service.db, store_id)

    return service.get_store(
        user.tenant_id,
        store_id,
        include_inactive=True,
    )


@router.patch(
    "/{store_id}",
    response_model=StoreResponse,
    summary="Update Store Details",
    description="Update store attributes. Quota verification applies when reactivating an inactive store.",
)
@router.put(
    "/{store_id}",
    response_model=StoreResponse,
    summary="Update Store Details",
    description="Update store attributes. Quota verification applies when reactivating an inactive store.",
)
def update_store(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    data: StoreUpdate,
    user: User = Depends(require_permission("stores:update")),
    service: StoreService = Depends(get_store_service),
):
    _ensure_store_access(user, service.db, store_id)
    if (
        ("is_active" in data.model_fields_set or "is_main" in data.model_fields_set)
        and not is_tenant_wide_authorized(user, service.db)
    ):
        raise ForbiddenException(
            "Only Store Owner can change store status or main store designation"
        )

    return service.update_store(
        user.tenant_id,
        store_id,
        data,
    )


@router.delete(
    "/{store_id}",
    response_model=StoreDeleteResponse,
    summary="Delete Store",
    description=(
        "Soft-deletes a store by default (permanent=false). "
        "When permanent=true, permanently deletes an active or inactive store only if it is not the main store "
        "and has zero linked records (staff, inventory, orders, invoices, settings, etc.)."
    ),
)
def delete_store(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    permanent: bool = Query(
        False,
        description="Set true to permanently delete the store from the database (requires the store to be completely empty and not main)",
    ),
    user: User = Depends(require_permission("stores:delete")),
    service: StoreService = Depends(get_store_service),
):
    _ensure_tenant_wide_store_admin(
        user, service.db, "Only Store Owner can delete stores"
    )

    service.delete_store(
        user.tenant_id,
        store_id,
        permanent=permanent,
    )

    return StoreDeleteResponse(
        success=True,
        message=(
            "Store permanently deleted successfully"
            if permanent
            else "Store deleted successfully"
        ),
        store_id=store_id,
        permanent=permanent,
    )


# ============================================================
# ADVANCED MULTI-STORE APIs
# ============================================================

@router.get(
    "/{store_id}/summary",
    response_model=StoreSummaryResponse,
    summary="Store KPI & Performance Snapshot",
    description="Real-time branch summary including today sales, orders count, total staff, open POS shifts, and stock alerts.",
)
def get_store_summary(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    user: User = Depends(
        require_permission("stores:read")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    _ensure_store_access(user, service.db, store_id)

    return service.get_store_summary(
        user.tenant_id,
        store_id,
    )


@router.get(
    "/{store_id}/staff",
    response_model=StoreStaffListResponse,
    summary="List Store Staff",
    description="List all active and assigned employees (cashiers, managers, stock keepers) for this branch.",
)
def get_store_staff(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    user: User = Depends(
        require_permission("stores:read")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    _ensure_store_access(user, service.db, store_id)

    return service.get_store_staff(
        user.tenant_id,
        store_id,
    )


@router.post(
    "/{store_id}/set-main",
    response_model=StoreSetMainResponse,
    summary="Set Primary / Main Store",
    description="Designates this store as the primary/main store and demotes previous main store atomically.",
)
def set_main_store(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    user: User = Depends(
        require_permission("stores:update")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    _ensure_tenant_wide_store_admin(
        user, service.db, "Only Store Owner can designate the main store"
    )

    return service.set_main_store(
        user.tenant_id,
        store_id,
    )


@router.patch(
    "/{store_id}/activate",
    response_model=StoreStatusResponse,
    summary="Activate Store",
    description="Reactivates a deactivated store. Checks tenant SaaS subscription store quota.",
)
def activate_store(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    user: User = Depends(
        require_permission("stores:update")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    _ensure_tenant_wide_store_admin(
        user, service.db, "Only Store Owner can activate stores"
    )

    return service.activate_store(
        user.tenant_id,
        store_id,
    )


@router.patch(
    "/{store_id}/deactivate",
    response_model=StoreStatusResponse,
    summary="Deactivate Store",
    description="Deactivates a store branch. Validates that it is not the main store and has no open POS shifts.",
)
def deactivate_store(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    user: User = Depends(
        require_permission("stores:update")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    _ensure_tenant_wide_store_admin(
        user, service.db, "Only Store Owner can deactivate stores"
    )

    return service.deactivate_store(
        user.tenant_id,
        store_id,
    )


@router.get(
    "/{store_id}/inventory-summary",
    response_model=StoreInventorySummaryResponse,
    summary="Store Stock & Valuation Summary",
    description="Aggregated inventory statistics including total SKUs, total quantity, monetary stock valuation, and stock health counts.",
)
def get_store_inventory_summary(
    store_id: Annotated[
        int,
        Path(
            gt=0,
            le=999999,
            description="Store ID must be a positive integer up to 999999",
        ),
    ],
    user: User = Depends(
        require_permission("stores:read")
    ),
    service: StoreService = Depends(
        get_store_service
    ),
):
    _ensure_store_access(user, service.db, store_id)

    return service.get_store_inventory_summary(
        user.tenant_id,
        store_id,
    )


@router.get(
    "/{store_id}/share-link",
    response_model=StoreShareLinkResponse,
    summary="Get Public Store Catalogue Share Link",
    description="Returns the store's shareable public storefront catalogue slug, public API paths, and UPI readiness.",
)
def get_store_share_link(
    store_id: Annotated[
        int,
        Path(gt=0, le=999999),
    ],
    user: User = Depends(require_permission("stores:read")),
    service: StoreService = Depends(get_store_service),
):
    _ensure_store_access(user, service.db, store_id)
    from app.services.public_storefront_service import PublicStorefrontService
    return PublicStorefrontService(service.db).get_store_share_link(
        user.tenant_id,
        store_id,
    )


@router.post(
    "/{store_id}/eod-close",
    response_model=StoreEODReportResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Perform Store End-of-Day (EOD) Financial Close",
    description="Verifies all POS shifts are closed, sums tender totals, refunds, expenses, and cash variance, and creates a StoreEODReport.",
)
def close_store_eod(
    store_id: Annotated[int, Path(gt=0, le=999999)],
    payload: StoreEODCloseRequest = StoreEODCloseRequest(),
    user: User = Depends(require_permission("pos:shift_manage", "reports:read")),
    service: StoreService = Depends(get_store_service),
):
    _ensure_store_access(user, service.db, store_id)
    return service.close_store_eod(
        user.tenant_id,
        store_id,
        payload,
        user=user,
    )


@router.get(
    "/{store_id}/eod-reports",
    response_model=StoreEODReportListResponse,
    summary="List Store End-of-Day (EOD) Reports",
)
def list_store_eod_reports(
    store_id: Annotated[int, Path(gt=0, le=999999)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(require_permission("reports:read", "pos:shift_manage")),
    service: StoreService = Depends(get_store_service),
):
    _ensure_store_access(user, service.db, store_id)
    return service.list_store_eod_reports(
        user.tenant_id,
        store_id,
        user=user,
        page=page,
        page_size=page_size,
    )
