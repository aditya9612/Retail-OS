from typing import Literal, Optional, Union

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    enforce_single_store_access,
    get_current_user,
    is_tenant_wide_authorized,
    require_operational_write,
    require_permission,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.core.tenant import get_request_store_id_ctx
from app.models.user import User
from app.schemas.common import ListWithCountsResponse
from app.schemas.inventory import (
    BulkInventoryAdjustmentRequest,
    BulkInventoryAdjustmentResponse,
    ExpiryEmptyResponse,
    InventoryAdjustmentRequest,
    InventoryCounts,
    InventoryDashboardResponse,
    InventoryEmptyResponse,
    InventoryGroupedResponse,
    InventoryResponse,
    InventoryValuationBreakdownResponse,
    InventoryValuationResponse,
    LowStockResponse,
    NearExpiryResponse,
    ProductMultiStoreAvailabilityResponse,
    StockInRequest,
    StockInResponse,
    StockMovementEmptyResponse,
    StockMovementResponse,
    StockOutRequest,
    StockTransferRequest,
)
from app.services.inventory_service import InventoryService

router = APIRouter(prefix="/inventory", tags=["inventory"])


@router.get("", response_model=Union[ListWithCountsResponse[InventoryResponse, InventoryCounts], InventoryGroupedResponse])
def list_inventory(
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID filter"),
    product_id: Optional[int] = Query(None, gt=0, description="Optional Product ID filter"),
    category_id: Optional[int] = Query(None, gt=0, description="Optional Category ID filter"),
    supplier_id: Optional[int] = Query(None, gt=0, description="Optional Supplier ID filter"),
    search: Optional[str] = Query(None, description="Search by product name or SKU"),
    low_stock_only: bool = Query(False, description="Filter only items at or below low stock threshold"),
    stock_status: Optional[Literal["in_stock", "low_stock", "out_of_stock"]] = Query(
        None,
        description="Optional stock status filter: 'in_stock', 'low_stock', or 'out_of_stock'",
    ),
    group_by_status: bool = Query(
        False,
        description="When true, returns status-wise grouped lists (in_stock, low_stock, out_of_stock) with counts",
    ),
    page: Optional[int] = Query(None, ge=1, description="Optional page number"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Optional items per page"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view inventory for another store",
    )
    return InventoryService(db).list_inventory_with_counts(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        product_id=product_id,
        category_id=category_id,
        supplier_id=supplier_id,
        search=search,
        low_stock_only=low_stock_only,
        stock_status=stock_status,
        group_by_status=group_by_status,
        page=page,
        page_size=page_size,
    )


@router.get("/near-expiry", response_model=NearExpiryResponse)
def get_near_expiry(
    days: int = Query(30, ge=1, le=365, description="Threshold in days to check for upcoming expiration"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID filter"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view near-expiry inventory for another store",
    )
    return InventoryService(db).get_near_expiry_inventory(
        tenant_id=user.tenant_id,
        days=days,
        store_id=effective_store_id,
    )


@router.get("/low-stock", response_model=LowStockResponse)
def low_stock(
    store_id: Optional[int] = Query(None, gt=0, description="Store ID must be positive"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view low stock for another store",
    )
    if effective_store_id is None:
        raise HTTPException(
            status_code=422,
            detail="store_id query parameter or X-Store-Id header is required",
        )
    return InventoryService(db).get_low_stock(user.tenant_id, effective_store_id)


def _resolve_required_inventory_write_store_id(
    db: Session,
    user: User,
    requested_store_id: Optional[int],
    *,
    cross_store_msg: str,
) -> int:
    if (
        requested_store_id is None
        and get_request_store_id_ctx() is None
        and is_tenant_wide_authorized(user, db)
        and getattr(user, "store_id", None) is None
    ):
        raise HTTPException(status_code=422, detail="store_id is required")
    return resolve_authorized_store_id(
        db,
        user,
        requested_store_id,
        allow_tenant_default=False,
        missing_store_msg="Access denied: user has no assigned store",
        cross_store_msg=cross_store_msg,
    )


@router.post("/stock-in", response_model=StockInResponse, status_code=201, dependencies=[Depends(require_operational_write)])
def stock_in(
    data: StockInRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(require_permission("inventory:create")),
    db: Session = Depends(get_db),
):
    data.store_id = _resolve_required_inventory_write_store_id(
        db,
        user,
        data.store_id,
        cross_store_msg="Access denied: cannot perform stock-in for another store",
    )
    svc = InventoryService(db)
    return svc.execute_idempotent_write(
        tenant_id=user.tenant_id,
        store_id=data.store_id,
        endpoint="POST:/api/v1/inventory/stock-in",
        idempotency_key=idempotency_key,
        payload_obj=data,
        response_model=StockInResponse,
        created_by=user.id,
        operation_fn=lambda commit: svc.stock_in(user.tenant_id, data, commit=commit, created_by=user.id),
    )


@router.post("/stock-out", response_model=StockMovementResponse, status_code=201, dependencies=[Depends(require_operational_write)])
def stock_out(
    data: StockOutRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(require_permission("inventory:create")),
    db: Session = Depends(get_db),
):
    data.store_id = _resolve_required_inventory_write_store_id(
        db,
        user,
        data.store_id,
        cross_store_msg="Access denied: cannot perform stock-out for another store",
    )
    svc = InventoryService(db)
    return svc.execute_idempotent_write(
        tenant_id=user.tenant_id,
        store_id=data.store_id,
        endpoint="POST:/api/v1/inventory/stock-out",
        idempotency_key=idempotency_key,
        payload_obj=data,
        response_model=StockMovementResponse,
        created_by=user.id,
        operation_fn=lambda commit: svc.stock_out(user.tenant_id, data, commit=commit, created_by=user.id),
    )


@router.post("/transfer", response_model=StockMovementResponse, status_code=201, dependencies=[Depends(require_operational_write)])
def transfer_stock(
    data: StockTransferRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(require_permission("inventory:create")),
    db: Session = Depends(get_db),
):
    if not is_tenant_wide_authorized(user, db):
        resolve_authorized_store_id(
            db,
            user,
            data.from_store_id,
            allow_tenant_default=False,
            missing_store_msg="Access denied: user has no assigned store",
            cross_store_msg="Access denied: cannot transfer stock out from another store",
        )
    else:
        resolve_authorized_store_id(
            db,
            user,
            data.from_store_id,
            allow_tenant_default=False,
            require_active=True,
            not_found_msg=f"Source store with ID {data.from_store_id} not found",
        )
        resolve_authorized_store_id(
            db,
            user,
            data.to_store_id,
            allow_tenant_default=False,
            require_active=True,
            not_found_msg=f"Destination store with ID {data.to_store_id} not found",
        )
        if get_request_store_id_ctx() is not None:
            enforce_single_store_access(
                db,
                user,
                data.from_store_id,
                alt_record_store_id=data.to_store_id,
                cross_store_msg="Access denied: transfer does not involve the selected store",
            )
    svc = InventoryService(db)
    return svc.execute_idempotent_write(
        tenant_id=user.tenant_id,
        store_id=data.from_store_id,
        endpoint="POST:/api/v1/inventory/transfer",
        idempotency_key=idempotency_key,
        payload_obj=data,
        response_model=StockMovementResponse,
        created_by=user.id,
        operation_fn=lambda commit: svc.transfer_stock(user.tenant_id, data, commit=commit, created_by=user.id),
    )


@router.post("/bulk-adjust", response_model=BulkInventoryAdjustmentResponse, status_code=201, dependencies=[Depends(require_operational_write)])
def bulk_adjust_inventory(
    data: BulkInventoryAdjustmentRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(require_permission("inventory:create")),
    db: Session = Depends(get_db),
):
    data.store_id = _resolve_required_inventory_write_store_id(
        db,
        user,
        data.store_id,
        cross_store_msg="Access denied: cannot adjust inventory for another store",
    )
    svc = InventoryService(db)
    return svc.execute_idempotent_write(
        tenant_id=user.tenant_id,
        store_id=data.store_id,
        endpoint="POST:/api/v1/inventory/bulk-adjust",
        idempotency_key=idempotency_key,
        payload_obj=data,
        response_model=BulkInventoryAdjustmentResponse,
        created_by=user.id,
        operation_fn=lambda commit: svc.bulk_adjust_inventory(
            tenant_id=user.tenant_id,
            data=data,
            commit=commit,
            created_by=user.id,
        ),
    )


@router.get("/valuation/breakdown", response_model=InventoryValuationBreakdownResponse)
def inventory_valuation_breakdown(
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID filter"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view inventory valuation for another store",
    )
    return InventoryService(db).get_valuation_breakdown(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
    )


@router.get("/valuation", response_model=InventoryValuationResponse)
def inventory_valuation(
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID filter"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view inventory valuation for another store",
    )
    return InventoryService(db).inventory_valuation(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
    )


@router.get("/expiry", response_model=Union[list[InventoryResponse], ExpiryEmptyResponse])
def expiry_inventory(
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID filter"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view expired inventory for another store",
    )
    return InventoryService(db).expiry_inventory(
        user.tenant_id,
        store_id=effective_store_id,
    )


@router.get("/movements", response_model=Union[list[StockMovementResponse], StockMovementEmptyResponse])
def list_movements(
    store_id: Optional[int] = Query(None, gt=0, description="Store ID must be positive"),
    product_id: Optional[int] = Query(None, gt=0, description="Optional Product ID filter"),
    movement_type: Optional[str] = Query(None, description="Optional movement type filter"),
    page: Optional[int] = Query(None, ge=1, description="Page number"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Page size"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view inventory movements for another store",
    )
    if effective_store_id is None:
        raise HTTPException(
            status_code=422,
            detail="store_id query parameter or X-Store-Id header is required",
        )
    return InventoryService(db).list_movements(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        product_id=product_id,
        movement_type=movement_type,
        page=page,
        page_size=page_size,
    )


@router.post("/adjustment", response_model=StockMovementResponse, status_code=201, dependencies=[Depends(require_operational_write)])
def adjust_inventory(
    data: InventoryAdjustmentRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(require_permission("inventory:create")),
    db: Session = Depends(get_db),
):
    data.store_id = _resolve_required_inventory_write_store_id(
        db,
        user,
        data.store_id,
        cross_store_msg="Access denied: cannot adjust inventory for another store",
    )
    svc = InventoryService(db)
    return svc.execute_idempotent_write(
        tenant_id=user.tenant_id,
        store_id=data.store_id,
        endpoint="POST:/api/v1/inventory/adjustment",
        idempotency_key=idempotency_key,
        payload_obj=data,
        response_model=StockMovementResponse,
        created_by=user.id,
        operation_fn=lambda commit: svc.adjust_inventory(
            user.tenant_id,
            data,
            commit=commit,
            created_by=user.id,
        ),
    )


@router.get("/dashboard", response_model=InventoryDashboardResponse)
def inventory_dashboard(
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID filter"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view inventory dashboard for another store",
    )
    return InventoryService(db).get_dashboard(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
    )


@router.get("/product/{product_id}/stores", response_model=ProductMultiStoreAvailabilityResponse)
def get_product_multi_store_stock(
    product_id: int = Path(..., gt=0, description="Product ID must be positive"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        None,
        cross_store_msg="Access denied: cannot view other stores' availability",
    )
    return InventoryService(db).get_product_availability_across_stores(
        tenant_id=user.tenant_id,
        product_id=product_id,
        store_id=effective_store_id,
        user=user,
    )


@router.get("/{product_id}", response_model=InventoryResponse)
def get_inventory(
    product_id: int = Path(..., gt=0, description="Product ID must be positive"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID to check stock for a specific store"),
    user: User = Depends(require_permission("inventory:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view inventory for another store",
    )
    return InventoryService(db).get_inventory_by_product(
        tenant_id=user.tenant_id,
        product_id=product_id,
        store_id=effective_store_id,
    )

