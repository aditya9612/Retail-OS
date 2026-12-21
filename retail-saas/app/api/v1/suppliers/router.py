from typing import Optional, Union
from fastapi import APIRouter, Depends, Query, Path, HTTPException, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import require_permission, resolve_effective_store_id
from app.models.user import User

from app.schemas.common import BasicStatusCounts, ListWithCountsResponse
from app.schemas.supplier import (
    SupplierCreate,
    SupplierDeleteResponse,
    SupplierEmptyResponse,
    SupplierProductsResponse,
    SupplierPurchaseHistoryResponse,
    SupplierResponse,
    SupplierStatusUpdate,
    SupplierSummaryResponse,
    SupplierUpdate,
)

from app.services.supplier_service import SupplierService


router = APIRouter(
    prefix="/suppliers",
    tags=["suppliers"],
)


@router.post(
    "",
    response_model=SupplierResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_supplier(
    data: SupplierCreate,
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID to assign this supplier to"),
    user: User = Depends(
        require_permission("suppliers:create")
    ),
    db: Session = Depends(get_db),
):
    return SupplierService(db).create_supplier(
        user.tenant_id,
        data,
        user=user,
        store_id=store_id,
    )


@router.get(
    "",
    response_model=ListWithCountsResponse[SupplierResponse, BasicStatusCounts],
)
def list_suppliers(
    search: Optional[str] = Query(None, description="Search by name, phone, contact person, or GSTIN"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    store_id: Optional[int] = Query(None, gt=0, description="Filter suppliers by store ID"),
    page: Optional[int] = Query(None, ge=1, description="Page number"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Items per page"),
    user: User = Depends(
        require_permission("suppliers:read")
    ),
    db: Session = Depends(get_db),
):
    return SupplierService(db).list_suppliers_with_counts(
        tenant_id=user.tenant_id,
        search=search,
        is_active=is_active,
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/search",
    response_model=ListWithCountsResponse[SupplierResponse, BasicStatusCounts],
)
def search_suppliers(
    search: str = Query(
        ...,
        min_length=1,
        max_length=255,
        description="Search supplier by name, phone, contact person, or GSTIN",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Filter suppliers by store ID"),
    page: Optional[int] = Query(None, ge=1, description="Page number"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Items per page"),
    user: User = Depends(
        require_permission("suppliers:read")
    ),
    db: Session = Depends(get_db),
):
    search_clean = search.strip()
    if not search_clean:
        raise HTTPException(
            status_code=422,
            detail="Search term cannot be empty or whitespace",
        )
    return SupplierService(db).search_suppliers_with_counts(
        user.tenant_id,
        search_clean,
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )




@router.get(
    "/summary",
    response_model=SupplierSummaryResponse,
)
def suppliers_summary(
    store_id: Optional[int] = Query(None, gt=0, description="Filter PO spend and top suppliers by store ID"),
    user: User = Depends(
        require_permission("suppliers:read")
    ),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view supplier summary for another store",
    )
    return SupplierService(db).get_suppliers_summary(
        user.tenant_id,
        store_id=effective_store_id,
    )


@router.get(
    "/{supplier_id}/purchase-history",
    response_model=SupplierPurchaseHistoryResponse,
)
def get_supplier_purchase_history(
    supplier_id: int = Path(
        ...,
        gt=0,
        description="Supplier ID must be greater than zero",
    ),
    status: Optional[str] = Query(None, description="Filter by purchase order status"),
    store_id: Optional[int] = Query(None, gt=0, description="Filter purchase history by store ID"),
    page: Optional[int] = Query(None, ge=1, description="Page number"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Items per page"),
    user: User = Depends(
        require_permission("suppliers:read")
    ),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view supplier purchase history for another store",
    )
    return SupplierService(db).get_purchase_history(
        user.tenant_id,
        supplier_id,
        status=status,
        page=page,
        page_size=page_size,
        store_id=effective_store_id,
    )


@router.get(
    "/{supplier_id}/products",
    response_model=SupplierProductsResponse,
)
def get_supplier_products(
    supplier_id: int = Path(
        ...,
        gt=0,
        description="Supplier ID must be greater than zero",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Filter supplied products by store ID"),
    user: User = Depends(
        require_permission("suppliers:read")
    ),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view supplier products for another store",
    )
    return SupplierService(db).get_supplier_products(
        user.tenant_id,
        supplier_id,
        store_id=effective_store_id,
    )


@router.get(
    "/{supplier_id}",
    response_model=SupplierResponse,
)
def get_supplier(
    supplier_id: int = Path(
        ...,
        gt=0,
        description="Supplier ID must be greater than zero",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(
        require_permission("suppliers:read")
    ),
    db: Session = Depends(get_db),
):
    return SupplierService(db).get_supplier(
        user.tenant_id,
        supplier_id,
        user=user,
        store_id=store_id,
    )


@router.patch(
    "/{supplier_id}",
    response_model=SupplierResponse,
)
def update_supplier(
    supplier_id: int = Path(
        ...,
        gt=0,
        description="Supplier ID must be greater than zero",
    ),
    data: SupplierUpdate = ...,
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(
        require_permission("suppliers:update")
    ),
    db: Session = Depends(get_db),
):
    return SupplierService(db).update_supplier(
        user.tenant_id,
        supplier_id,
        data,
        user=user,
        store_id=store_id,
    )


@router.patch(
    "/{supplier_id}/status",
    response_model=SupplierResponse,
)
def update_supplier_status(
    supplier_id: int = Path(
        ...,
        gt=0,
        description="Supplier ID must be greater than zero",
    ),
    data: SupplierStatusUpdate = ...,
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(
        require_permission("suppliers:update")
    ),
    db: Session = Depends(get_db),
):
    return SupplierService(db).update_supplier_status(
        user.tenant_id,
        supplier_id,
        data.is_active,
        user=user,
        store_id=store_id,
    )


@router.delete(
    "/{supplier_id}",
    response_model=SupplierDeleteResponse,
)
def delete_supplier(
    supplier_id: int = Path(
        ...,
        gt=0,
        description="Supplier ID must be greater than zero",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(
        require_permission("suppliers:delete")
    ),
    db: Session = Depends(get_db),
):
    return SupplierService(db).delete_supplier(
        user.tenant_id,
        supplier_id,
        user=user,
        store_id=store_id,
    )
