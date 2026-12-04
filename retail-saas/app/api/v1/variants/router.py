from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    require_operational_write,
    require_permission,
)
from app.models.user import User
from app.schemas.product_variant import (
    ProductVariantDirectCreate,
    ProductVariantListResponse,
    ProductVariantResponse,
    ProductVariantUpdate,
    VariantBarcodeGenerateResponse,
    VariantDeleteResponse,
    VariantMatrixGenerateRequest,
    VariantMatrixGenerateResponse,
    VariantMissingBarcodesResponse,
    VariantSortBy,
)
from app.services.product_variant_service import ProductVariantService


router = APIRouter(prefix="/variants", tags=["product-variants"])


@router.get(
    "",
    response_model=ProductVariantListResponse,
    summary="List Variants",
    description=(
        "Lists and filters product variants by product, keyword (variant name, SKU, barcode, "
        "or product name), size, color, active status, barcode presence, effective price range, "
        "store inventory scope, sorting, and pagination."
    ),
)
def list_variants(
    product_id: Optional[int] = Query(None, gt=0, description="Filter variants by parent product ID"),
    search: Optional[str] = Query(None, description="Search by variant name, SKU, barcode, or product name"),
    size: Optional[str] = Query(None, description="Filter by size (e.g. S, M, L, XL)"),
    color: Optional[str] = Query(None, description="Filter by color (e.g. Red, Blue, Black)"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    has_barcode: Optional[bool] = Query(None, description="Filter variants with (true) or without (false) a barcode"),
    min_price: Optional[Decimal] = Query(None, ge=0, description="Minimum effective selling price"),
    max_price: Optional[Decimal] = Query(None, ge=0, description="Maximum effective selling price"),
    sort_by: Optional[VariantSortBy] = Query(
        None,
        description="Sort variants: newest (default), oldest, name_asc, name_desc, sku_asc, price_asc, price_desc",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Filter variants by store ID"),
    in_store_only: bool = Query(
        False,
        description="When true with a selected store, return only variants of products stocked in that store",
    ),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).list_all_variants(
        tenant_id=user.tenant_id,
        product_id=product_id,
        search=search,
        size=size,
        color=color,
        is_active=is_active,
        has_barcode=has_barcode,
        min_price=min_price,
        max_price=max_price,
        sort_by=sort_by.value if sort_by else None,
        page=page,
        page_size=page_size,
        store_id=store_id,
        in_store_only=in_store_only,
        user=user,
    )


@router.post(
    "",
    response_model=ProductVariantResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Create Variant",
    description="Creates a single product variant (size, color, SKU, barcode, optional price override).",
)
def create_variant(
    data: ProductVariantDirectCreate,
    user: User = Depends(require_permission("products:create")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).create_variant(
        tenant_id=user.tenant_id,
        product_id=data.product_id,
        data=data,
        user=user,
    )


@router.post(
    "/matrix-generate",
    response_model=VariantMatrixGenerateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Generate Variant Matrix",
    description=(
        "Generates a matrix of variants (Sizes x Colors) for a parent product, "
        "automatically skipping combinations that already exist."
    ),
)
def generate_variant_matrix(
    data: VariantMatrixGenerateRequest,
    user: User = Depends(require_permission("products:create")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).generate_variant_matrix(
        tenant_id=user.tenant_id,
        data=data,
        user=user,
    )


@router.post(
    "/generate-missing-barcodes",
    response_model=VariantMissingBarcodesResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Generate Missing Variant Barcodes",
    description=(
        "Auto-generates unique EAN-13 barcodes for variants without a barcode "
        "(optionally scoped by product_id or store_id)."
    ),
)
def generate_missing_variant_barcodes(
    product_id: Optional[int] = Query(None, gt=0, description="Optional parent product ID filter"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID filter"),
    user: User = Depends(require_permission("products:create")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).generate_missing_barcodes(
        tenant_id=user.tenant_id,
        product_id=product_id,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/by-barcode/{barcode}",
    response_model=ProductVariantResponse,
    summary="Get Variant By Barcode",
    description="Scans and looks up a product variant by barcode with store isolation.",
)
def get_variant_by_barcode(
    barcode: str = Path(..., min_length=1, max_length=100, description="Barcode number to scan"),
    include_inactive: bool = Query(True, description="Set false at POS to ignore deactivated variants"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID to enforce store access"),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).get_variant_by_barcode(
        tenant_id=user.tenant_id,
        barcode=barcode,
        include_inactive=include_inactive,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/by-sku/{sku}",
    response_model=ProductVariantResponse,
    summary="Get Variant By SKU",
    description="Looks up a product variant by its unique SKU with store isolation.",
)
def get_variant_by_sku(
    sku: str = Path(..., min_length=1, max_length=100, description="Variant SKU to lookup"),
    include_inactive: bool = Query(True, description="Set false to ignore deactivated variants"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID to enforce store access"),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).get_variant_by_sku(
        tenant_id=user.tenant_id,
        sku=sku,
        include_inactive=include_inactive,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/{variant_id}",
    response_model=ProductVariantResponse,
    summary="Get Variant Details",
    description="Retrieves a single product variant by ID with store isolation.",
)
def get_variant(
    variant_id: int = Path(
        ...,
        gt=0,
        description="Variant ID",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID to enforce store access"),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).get_variant(
        tenant_id=user.tenant_id,
        variant_id=variant_id,
        store_id=store_id,
        user=user,
    )


@router.put(
    "/{variant_id}",
    response_model=ProductVariantResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Variant",
    description="Updates a product variant's name, SKU, barcode, size, color, attributes, prices, or active status.",
)
def update_variant(
    data: ProductVariantUpdate,
    variant_id: int = Path(
        ...,
        gt=0,
        description="Variant ID",
    ),
    user: User = Depends(require_permission("products:update")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).update_variant(
        tenant_id=user.tenant_id,
        variant_id=variant_id,
        data=data,
        user=user,
    )


@router.delete(
    "/{variant_id}",
    response_model=VariantDeleteResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Delete Variant",
    description=(
        "Permanently deletes a product variant when it has no order, invoice, or batch records "
        "(returns 409 Conflict if in use; deactivate it instead)."
    ),
)
def delete_variant(
    variant_id: int = Path(
        ...,
        gt=0,
        description="Variant ID",
    ),
    user: User = Depends(require_permission("products:delete")),
    db: Session = Depends(get_db),
):
    result = ProductVariantService(db).delete_variant(
        tenant_id=user.tenant_id,
        variant_id=variant_id,
        user=user,
    )
    return {
        "success": True,
        "message": "Product variant deleted successfully",
        "data": result,
    }


@router.patch(
    "/{variant_id}/activate",
    response_model=ProductVariantResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Activate Variant",
    description="Marks a deactivated product variant as active.",
)
def activate_variant(
    variant_id: int = Path(..., gt=0, description="Variant ID to activate"),
    user: User = Depends(require_permission("products:update")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).set_variant_active_status(
        tenant_id=user.tenant_id,
        variant_id=variant_id,
        is_active=True,
        user=user,
    )


@router.patch(
    "/{variant_id}/deactivate",
    response_model=ProductVariantResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Deactivate Variant",
    description="Marks a product variant inactive (reversible soft-disable for POS and catalog).",
)
def deactivate_variant(
    variant_id: int = Path(..., gt=0, description="Variant ID to deactivate"),
    user: User = Depends(require_permission("products:update")),
    db: Session = Depends(get_db),
):
    return ProductVariantService(db).set_variant_active_status(
        tenant_id=user.tenant_id,
        variant_id=variant_id,
        is_active=False,
        user=user,
    )


@router.post(
    "/{variant_id}/generate-barcode",
    response_model=VariantBarcodeGenerateResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Generate Barcode For Variant",
    description="Generates a unique EAN-13 barcode for a specific variant (set overwrite=true to replace an existing barcode).",
)
def generate_barcode_for_variant(
    variant_id: int = Path(..., gt=0, description="Variant ID"),
    overwrite: bool = Query(False, description="Overwrite existing barcode if already set"),
    user: User = Depends(require_permission("products:create")),
    db: Session = Depends(get_db),
):
    variant = ProductVariantService(db).generate_barcode_for_variant(
        tenant_id=user.tenant_id,
        variant_id=variant_id,
        overwrite=overwrite,
        user=user,
    )
    return {
        "success": True,
        "message": f"Barcode successfully generated for variant '{variant.sku}'",
        "variant_id": variant.id,
        "sku": variant.sku,
        "barcode": variant.barcode,
    }

