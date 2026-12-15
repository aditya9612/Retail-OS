from datetime import date
from decimal import Decimal
import json
import pathlib
from typing import Any, Dict, List, Literal, Optional, Union
import uuid

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    is_tenant_wide_authorized,
    parse_store_id_header,
    require_operational_write,
    require_permission,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.core.tenant import get_request_store_id_ctx
from app.models.product import ProductImage
from app.models.user import User
from app.schemas.common import ActiveStatusUpdate, ListWithCountsResponse, TotalCountOnly
from app.schemas.product import (
    BarcodeBatchPrintRequest,
    BarcodeLabelMode,
    GenerateMissingBarcodesResponse,
    ProductBarcodeLabelResponse,
    ProductCatalogSummaryResponse,
    ProductCounts,
    ProductCreate,
    ProductImageCreate,
    ProductImageResponse,
    ProductLowStockResponse,
    ProductResponse,
    ProductUpdate,
)
from app.services.product_service import ProductService
from app.utils.barcode_generator import render_barcode_sticker_html


router = APIRouter(
    prefix="/products",
    tags=["products"],
)


@router.get(
    "",
    response_model=ListWithCountsResponse[ProductResponse, ProductCounts],
    summary="List Products",
    description="List and filter products with search, pagination, category, price, and stock status filters.",
)
def list_products(
    page: int = Query(
        default=1,
        gt=0,
    ),
    page_size: int = Query(
        default=20,
        gt=0,
        le=100,
    ),
    search: Optional[str] = Query(
        default=None,
        description="Search products by name, SKU, barcode, or brand",
    ),
    include_inactive: bool = Query(
        default=False,
    ),
    category_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter products by category or subcategory ID",
    ),
    include_subcategories: bool = Query(
        default=True,
        description="When filtering by category_id, also include products from its child subcategories",
    ),
    brand: Optional[str] = Query(
        default=None,
        description="Filter products by brand name",
    ),
    stock_status: Optional[str] = Query(
        default=None,
        description="Filter products by stock status (in_stock, out_of_stock)",
    ),
    min_price: Optional[Decimal] = Query(
        default=None,
        ge=0,
        description="Filter products by minimum selling price",
    ),
    max_price: Optional[Decimal] = Query(
        default=None,
        ge=0,
        description="Filter products by maximum selling price",
    ),
    sort_by: Optional[str] = Query(
        default=None,
        description="Sort products: name_asc, name_desc, price_asc, price_desc, created_asc, created_desc",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID to filter stocked catalog and live available stock",
    ),
    in_store_only: bool = Query(
        default=False,
        description="When true with a selected store, return only products stocked in that store",
    ),
    in_stock_only: bool = Query(
        default=False,
        description="When true, return only sellable products with positive available stock (> 0, including low-stock items) in the selected store",
    ),
    user: User = Depends(
        require_permission("products:read")
    ),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view products for another store",
    )
    return ProductService(db).list_products_with_counts(
        user.tenant_id,
        page=page,
        page_size=page_size,
        include_inactive=include_inactive,
        category_id=category_id,
        include_subcategories=include_subcategories,
        brand=brand,
        stock_status=stock_status,
        min_price=min_price,
        max_price=max_price,
        sort_by=sort_by,
        search=search,
        store_id=effective_store_id,
        in_store_only=in_store_only,
        in_stock_only=in_stock_only,
    )


@router.get(
    "/low-stock",
    response_model=ListWithCountsResponse[ProductLowStockResponse, TotalCountOnly],
    summary="List Low Stock Products",
    description="List products below low-stock threshold. store_id is optional and defaults to user's assigned store.",
)
def list_low_stock(
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Active store ID belonging to the current tenant (optional, defaults to assigned store)",
    ),
    threshold: int = Query(
        default=10,
        gt=0,
        le=1000000,
        description="Low-stock threshold",
    ),
    days: Optional[str] = Query(
        default=None,
        description="Optional days of stock remaining threshold",
    ),
    user: User = Depends(
        require_permission("products:read")
    ),
    db: Session = Depends(get_db),
):
    if days is not None:
        days_str = days.strip()
        if not days_str:
            raise HTTPException(
                status_code=422,
                detail="Days parameter cannot be empty",
            )
        if not days_str.isdigit() or int(days_str) <= 0 or int(days_str) > 365:
            raise HTTPException(
                status_code=422,
                detail="Days must be an integer between 1 and 365",
            )

    target_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view low stock for another store",
    )

    return ProductService(db).list_low_stock_with_counts(
        user.tenant_id,
        target_store_id,
        threshold,
    )


@router.get(
    "/expiring-soon",
    response_model=ListWithCountsResponse[ProductResponse, TotalCountOnly],
)
def list_expiring_soon(
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
    ),
    days: Optional[str] = Query(
        default="30",
        description="Days until expiration (1-365)",
    ),
    user: User = Depends(
        require_permission("products:read")
    ),
    db: Session = Depends(get_db),
):
    if days is not None:
        days_str = days.strip()
        if not days_str:
            raise HTTPException(
                status_code=422,
                detail="Days parameter cannot be empty",
            )
        if not days_str.isdigit() or int(days_str) <= 0 or int(days_str) > 365:
            raise HTTPException(
                status_code=422,
                detail="Days must be an integer between 1 and 365",
            )
        days_val = int(days_str)
    else:
        days_val = 30

    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view expiring products for another store",
    )
    return ProductService(db).list_expiring_soon_with_counts(
        user.tenant_id,
        effective_store_id,
        days_val,
    )


@router.get(
    "/barcode/{barcode}",
    response_model=ProductResponse,
    summary="Lookup Product or Variant by Barcode",
    description=(
        "Scans a product or variant barcode and returns enriched store details, live available stock, "
        "and matched_variant_* metadata when a variant barcode was scanned."
    ),
)
def lookup_barcode(
    barcode: str,
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID to include live available stock and validate store inventory",
    ),
    include_inactive: bool = Query(
        default=False,
        description="Set true to return inactive/expired products; false (default) blocks inactive POS items",
    ),
    in_store_only: bool = Query(
        default=False,
        description="When true with store_id, requires the product to exist in the selected store's inventory",
    ),
    in_stock_only: bool = Query(
        default=False,
        description="When true with store_id, requires available sellable stock > 0 in the selected store",
    ),
    user: User = Depends(
        require_permission("products:read")
    ),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot lookup products for another store",
    )
    return ProductService(db).get_by_barcode(
        user.tenant_id,
        barcode,
        store_id=effective_store_id,
        user=user,
        include_inactive=include_inactive,
        in_store_only=in_store_only,
        in_stock_only=in_stock_only,
    )


async def _save_product_image(
    file: Optional[UploadFile],
    max_size: int = 10 * 1024 * 1024,
) -> Optional[str]:
    if not file:
        return None
    content = await file.read()
    if not content:
        return None

    filename = getattr(file, "filename", None)
    if not filename:
        text_val = content.decode("utf-8", errors="ignore").strip()
        return text_val if text_val else None

    if len(content) > max_size:
        max_mb = max_size // (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Image file exceeds maximum allowed size of {max_mb}MB",
        )

    ext = pathlib.Path(filename).suffix.lower()
    if not ext:
        content_type = getattr(file, "content_type", "")
        if "png" in content_type:
            ext = ".png"
        elif "jpeg" in content_type or "jpg" in content_type:
            ext = ".jpg"
        elif "webp" in content_type:
            ext = ".webp"
        else:
            ext = ".png"

    allowed = {".jpg", ".jpeg", ".png", ".webp"}
    if ext not in allowed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid file type '{ext}' for image. Allowed: {', '.join(sorted(allowed))}",
        )

    unique_filename = f"prod_{uuid.uuid4().hex[:12]}{ext}"
    product_upload_dir = pathlib.Path("uploads") / "products"
    product_upload_dir.mkdir(parents=True, exist_ok=True)
    file_path = product_upload_dir / unique_filename
    with open(file_path, "wb") as f:
        f.write(content)
    return f"/uploads/products/{unique_filename}"


def _ensure_product_image_record(db: Session, product_id: int, image_url: str, is_primary: bool = True) -> None:
    if is_primary:
        (
            db.query(ProductImage)
            .filter(
                ProductImage.product_id == product_id,
                ProductImage.image_url != image_url,
            )
            .update({"is_primary": False}, synchronize_session=False)
        )
    existing = (
        db.query(ProductImage)
        .filter(
            ProductImage.product_id == product_id,
            ProductImage.image_url == image_url,
        )
        .first()
    )
    if existing:
        if is_primary and not existing.is_primary:
            existing.is_primary = True
        db.commit()
    else:
        img = ProductImage(
            product_id=product_id,
            image_url=image_url,
            is_primary=is_primary,
        )
        db.add(img)
        db.commit()


PRODUCT_CREATE_OPENAPI_EXTRA = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "title": "ProductCreateFormData",
                    "required": ["name", "sku", "selling_price"],
                    "properties": {
                        "name": {
                            "type": "string",
                            "title": "Product Name",
                            "description": "Full product name (2 to 255 chars)",
                        },
                        "sku": {
                            "type": "string",
                            "title": "Product SKU",
                            "description": "Unique SKU code in uppercase alphanumeric",
                        },
                        "selling_price": {
                            "type": "number",
                            "title": "Selling Price (Rs.)",
                            "description": "Final retail selling price per unit (must be greater than 0)",
                        },
                        "cost_price": {
                            "type": "number",
                            "title": "Cost Price (Rs.)",
                            "description": "Purchase cost price per unit (used for margin and price override floor)",
                        },
                        "mrp": {
                            "type": "number",
                            "title": "Maximum Retail Price (MRP Rs.)",
                            "description": "Printed MRP on pack (must be >= Selling Price, or 0 if unpriced)",
                        },
                        "store_id": {
                            "type": "integer",
                            "title": "Store ID (Optional)",
                            "description": "Store ID (required if opening_stock > 0)",
                        },
                        "opening_stock": {
                            "type": "integer",
                            "title": "Opening Stock (Optional)",
                            "description": "Initial stock quantity to credit into the specified store",
                        },
                        "variants": {
                            "type": "string",
                            "title": "Product Variants JSON (Optional)",
                            "description": "Optional JSON array of variants (e.g. [{\"variant_name\":\"500ml Bottle\",\"sku\":\"SKU-500\",\"selling_price\":80,\"cost_price\":62}])",
                        },
                        "image_url": {
                            "type": "string",
                            "title": "Image URL (Optional)",
                            "description": "Optional direct image URL if not uploading a binary file",
                        },
                        "category_id": {
                            "type": "integer",
                            "title": "Category ID",
                            "description": "ID of existing category (leave empty if not categorized)",
                        },
                        "brand": {
                            "type": "string",
                            "title": "Brand Name",
                            "description": "Brand / manufacturer name",
                        },
                        "barcode": {
                            "type": "string",
                            "title": "Barcode / EAN",
                            "description": "Product barcode digits (auto-generated 13-digit 890 EAN-13 if omitted, or custom 8 to 50 numeric digits)",
                        },
                        "unit": {
                            "type": "string",
                            "title": "Unit of Measurement",
                            "description": "Packaging unit (defaults to pcs; e.g. pcs, kg, g, ltr, ml, box, pack)",
                        },
                        "hsn_code": {
                            "type": "string",
                            "title": "HSN Code",
                            "description": "GST HSN code (must be exactly 4, 6, or 8 digits)",
                        },
                        "gst_rate": {
                            "type": "number",
                            "title": "GST Rate (%)",
                            "enum": [0, 5, 12, 18, 28],
                            "description": "Standard Indian GST slab: 0, 5, 12, 18, or 28 (defaults to 0)",
                        },
                        "min_stock_alert": {
                            "type": "integer",
                            "title": "Low Stock Alert Threshold",
                            "description": "Alert threshold quantity when inventory gets low (defaults to 5)",
                        },
                        "stock_status": {
                            "type": "string",
                            "title": "Stock Status",
                            "enum": ["in_stock", "out_of_stock", "low_stock"],
                            "description": "Current stock status: in_stock, out_of_stock, or low_stock (defaults to in_stock)",
                        },
                        "description": {
                            "type": "string",
                            "title": "Product Description",
                            "description": "Detailed product description, specifications, or notes",
                        },
                        "is_active": {
                            "type": "boolean",
                            "title": "Is Active",
                            "description": "Set to true to make product available for sale, or false to disable (defaults to true)",
                        },
                        "track_batch": {
                            "type": "boolean",
                            "title": "Track Batch / Lot",
                            "description": "Set to true if tracking batch numbers (requires batch_number)",
                        },
                        "track_expiry": {
                            "type": "boolean",
                            "title": "Track Expiry Date",
                            "description": "Set to true if product has expiry (requires expiry_date)",
                        },
                        "batch_number": {
                            "type": "string",
                            "title": "Batch Number",
                            "description": "Batch / Lot identifier (required when track_batch is true)",
                        },
                        "expiry_date": {
                            "type": "string",
                            "format": "date",
                            "title": "Expiry Date (YYYY-MM-DD)",
                            "description": "Expiration date YYYY-MM-DD (required when track_expiry is true; today or future date)",
                        },
                        "image": {
                            "type": "string",
                            "format": "binary",
                            "title": "Product Photo File",
                            "description": "Upload product photo file (.jpg, .jpeg, .png, .webp - Max 10MB)",
                        },
                    },
                },
            },
            "application/json": {
                "schema": {
                    "type": "object",
                    "title": "ProductCreateJSON",
                    "required": ["name", "sku", "selling_price"],
                    "properties": {
                        "name": {
                            "type": "string",
                            "title": "Product Name",
                            "description": "Full product name (2 to 255 chars, e.g. Fortune Sunflower Oil 1L)",
                        },
                        "sku": {
                            "type": "string",
                            "title": "Product SKU",
                            "description": "Unique SKU code in uppercase alphanumeric (e.g. OIL-SUN-001)",
                        },
                        "selling_price": {
                            "type": "number",
                            "title": "Selling Price (Rs.)",
                            "description": "Final retail selling price per unit (must be greater than 0)",
                        },
                        "cost_price": {
                            "type": "number",
                            "title": "Cost Price (Rs.)",
                            "description": "Purchase cost price per unit (used for margin and price override floor)",
                        },
                        "mrp": {
                            "type": "number",
                            "title": "Maximum Retail Price (MRP Rs.)",
                            "description": "Printed MRP on pack (must be >= Selling Price, or 0 if unpriced)",
                        },
                        "store_id": {
                            "type": "integer",
                            "title": "Store ID (Optional)",
                            "description": "Store ID for seeding opening stock when opening_stock > 0",
                        },
                        "opening_stock": {
                            "type": "integer",
                            "title": "Opening Stock (Optional)",
                            "description": "Initial stock quantity to credit into the specified store",
                        },
                        "variants": {
                            "type": "array",
                            "title": "Product Variants (Optional)",
                            "description": "Array of variant objects (e.g. [{\"variant_name\":\"Red M\",\"sku\":\"TSHIRT-RED-M\",\"selling_price\":500}])",
                            "items": {"type": "object"},
                        },
                        "image_url": {
                            "type": "string",
                            "title": "Image URL (Optional)",
                            "description": "Optional direct image URL if not uploading a binary file",
                        },
                        "category_id": {
                            "type": "integer",
                            "title": "Category ID",
                            "description": "ID of existing category (leave empty if not categorized)",
                        },
                        "brand": {
                            "type": "string",
                            "title": "Brand Name",
                            "description": "Brand / manufacturer name (e.g. Fortune, Nestle, Amul)",
                        },
                        "barcode": {
                            "type": "string",
                            "title": "Barcode / EAN",
                            "description": "Product barcode digits (auto-generated 13-digit 890 EAN-13 if omitted, or custom 8 to 50 numeric digits, e.g. 8901234567890)",
                        },
                        "unit": {
                            "type": "string",
                            "title": "Unit of Measurement",
                            "description": "Packaging unit (e.g. pcs, kg, g, ltr, ml, box, pack)",
                        },
                        "hsn_code": {
                            "type": "string",
                            "title": "HSN Code",
                            "description": "GST HSN code (must be exactly 4, 6, or 8 digits, e.g. 1512)",
                        },
                        "gst_rate": {
                            "type": "number",
                            "title": "GST Rate (%)",
                            "enum": [0, 5, 12, 18, 28],
                            "description": "Standard Indian GST slab: 0, 5, 12, 18, or 28 (defaults to 0)",
                        },
                        "min_stock_alert": {
                            "type": "integer",
                            "title": "Low Stock Alert Threshold",
                            "description": "Alert threshold quantity when inventory gets low (defaults to 5)",
                        },
                        "stock_status": {
                            "type": "string",
                            "title": "Stock Status",
                            "enum": ["in_stock", "out_of_stock", "low_stock"],
                            "description": "Current stock status: in_stock, out_of_stock, or low_stock (defaults to in_stock)",
                        },
                        "description": {
                            "type": "string",
                            "title": "Product Description",
                            "description": "Detailed product description, specifications, or notes",
                        },
                        "is_active": {
                            "type": "boolean",
                            "title": "Is Active",
                            "description": "Set to true to make product available for sale, or false to disable",
                        },
                        "track_batch": {
                            "type": "boolean",
                            "title": "Track Batch / Lot",
                            "description": "Set to true if tracking batch numbers (requires Batch Number)",
                        },
                        "track_expiry": {
                            "type": "boolean",
                            "title": "Track Expiry Date",
                            "description": "Set to true if product has expiry (requires Expiry Date)",
                        },
                        "batch_number": {
                            "type": "string",
                            "title": "Batch Number",
                            "description": "Batch / Lot identifier (required if Track Batch is true, e.g. BATCH-2026-A)",
                        },
                        "expiry_date": {
                            "type": "string",
                            "format": "date",
                            "title": "Expiry Date (YYYY-MM-DD)",
                            "description": "Expiration date YYYY-MM-DD (must be today or a future date)",
                        },
                    },
                },
            },
        },
    },
}


def _clean_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _clean_decimal(val: Any) -> Optional[Decimal]:
    s = _clean_str(val)
    if s is None:
        return None
    try:
        return Decimal(s)
    except Exception:
        return s


def _clean_int(val: Any) -> Optional[int]:
    s = _clean_str(val)
    if s is None:
        return None
    try:
        return int(s)
    except Exception:
        return s


def _clean_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    s = str(val).strip().lower()
    if not s:
        return default
    return s in ("true", "1", "yes", "t")


def _clean_bool_or_raw(val: Any, default: bool = False) -> Any:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if not s:
        return default
    if s in ("true", "1", "yes", "t"):
        return True
    if s in ("false", "0", "no", "f"):
        return False
    return val


def _clean_optional_bool(val: Any) -> Optional[bool]:
    if val is None:
        return None
    s = str(val).strip().lower()
    if not s:
        return None
    if s in ("true", "1", "yes", "t"):
        return True
    if s in ("false", "0", "no", "f"):
        return False
    return None


def _raise_validation_error(val_err: ValidationError) -> None:
    errors = []
    for err in val_err.errors():
        err_dict = dict(err)
        if not err_dict.get("loc"):
            msg = err_dict.get("msg", "").lower()
            if "mrp" in msg:
                err_dict["loc"] = ("mrp",)
            elif "barcode" in msg:
                err_dict["loc"] = ("barcode",)
            elif "batch" in msg:
                err_dict["loc"] = ("batch_number",)
            elif "expiry" in msg:
                err_dict["loc"] = ("expiry_date",)
            else:
                err_dict["loc"] = ("body",)
        errors.append(err_dict)
    raise RequestValidationError(errors)


def _parse_variants_form_field(form: Any) -> Any:
    raw_items = [str(v).strip() for v in form.getlist("variants") if str(v).strip()]
    if not raw_items:
        return None
    if len(raw_items) == 1 and raw_items[0].lower() in {"null", "none", "undefined"}:
        return None

    parsed_list: list[Any] = []
    for raw in raw_items:
        if raw.lower() in {"null", "none", "undefined"}:
            continue
        try:
            decoded = json.loads(raw)
        except Exception as exc:
            raise RequestValidationError(
                [
                    {
                        "type": "value_error",
                        "loc": ("variants",),
                        "msg": "variants must be a valid JSON array of variant objects (e.g. [{\"variant_name\":\"Red M\",\"sku\":\"TSHIRT-RED-M\",\"selling_price\":500}])",
                        "input": raw,
                    }
                ]
            ) from exc
        if isinstance(decoded, list):
            parsed_list.extend(decoded)
        elif isinstance(decoded, dict):
            parsed_list.append(decoded)
        else:
            raise RequestValidationError(
                [
                    {
                        "type": "value_error",
                        "loc": ("variants",),
                        "msg": "variants must decode to a JSON object or array of objects",
                        "input": raw,
                    }
                ]
            )
    return parsed_list or None


@router.post(
    "",
    response_model=ProductResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Product",
    description="Creates a product. Supports both multipart/form-data (with direct image file upload) and application/json.",
    openapi_extra=PRODUCT_CREATE_OPENAPI_EXTRA,
    dependencies=[Depends(require_operational_write)],
)
async def create_product(
    request: Request,
    user: User = Depends(require_permission("products:create")),
    db: Session = Depends(get_db),
):
    ct = request.headers.get("content-type", "")

    # 1. Backward-compatible JSON Request handling
    if "application/json" in ct:
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from e

        try:
            create_data = ProductCreate.model_validate(body)
        except ValidationError as e:
            _raise_validation_error(e)

        eff_store_for_create = None
        if getattr(create_data, "store_id", None) is not None or getattr(create_data, "opening_stock", 0) or not is_tenant_wide_authorized(user, db):
            candidate_store = getattr(create_data, "store_id", None)
            if candidate_store is not None or getattr(create_data, "opening_stock", 0):
                eff_store_for_create = resolve_authorized_store_id(
                    db,
                    user,
                    candidate_store,
                    allow_tenant_default=False,
                    missing_store_msg="Access denied: user has no assigned store",
                    cross_store_msg="Access denied: cannot create product stock for another store",
                    not_found_msg="Store not found",
                )
            else:
                eff_store_for_create = resolve_effective_store_id(db, user, None)
        else:
            eff_store_for_create = resolve_effective_store_id(db, user, None)

        product = ProductService(db).create_product(
            user.tenant_id,
            create_data,
            user_store_id=eff_store_for_create,
            created_by_id=user.id,
        )
        if product.image_url:
            _ensure_product_image_record(db, product.id, product.image_url)
        return product

    # 2. Multipart / Form-data Request handling
    form = await request.form()

    # Handle image file upload (supports single or multiple photos)
    upload_files = []
    for field_key in ("images", "image", "files", "file"):
        for f in form.getlist(field_key):
            if hasattr(f, "filename") and hasattr(f, "read") and getattr(f, "filename", None):
                upload_files.append(f)

    uploaded_urls = []
    for f in upload_files:
        u = await _save_product_image(f)
        if u:
            uploaded_urls.append(u)

    raw_img_url = _clean_str(form.get("image_url"))
    final_image_url = uploaded_urls[0] if uploaded_urls else raw_img_url

    parsed_variants = _parse_variants_form_field(form)

    payload: Dict[str, Any] = {}

    # Required & string fields
    name_val = _clean_str(form.get("name"))
    if name_val is not None:
        payload["name"] = name_val

    sku_val = _clean_str(form.get("sku"))
    if sku_val is not None:
        payload["sku"] = sku_val

    # Prices
    sp_val = _clean_decimal(form.get("selling_price"))
    if sp_val is not None:
        payload["selling_price"] = sp_val

    p_val = _clean_decimal(form.get("price"))
    if p_val is not None:
        payload["price"] = p_val

    cp_val = _clean_decimal(form.get("cost_price"))
    if cp_val is not None:
        payload["cost_price"] = cp_val

    mrp_val = _clean_decimal(form.get("mrp"))
    if mrp_val is not None:
        payload["mrp"] = mrp_val

    store_val = _clean_int(form.get("store_id"))
    if store_val is not None:
        payload["store_id"] = store_val

    opening_stock_raw = form.get("opening_stock")
    if opening_stock_raw is None:
        opening_stock_raw = form.get("initial_stock")
    opening_stock_val = _clean_decimal(opening_stock_raw)
    if opening_stock_val is not None:
        payload["opening_stock"] = opening_stock_val

    # Taxes
    gst_val = _clean_decimal(form.get("gst_rate"))
    if gst_val is not None:
        payload["gst_rate"] = gst_val

    tax_val = _clean_decimal(form.get("tax_rate"))
    if tax_val is not None:
        payload["tax_rate"] = tax_val

    # Category, Brand, Barcode, HSN, Description, Unit, Stock
    cat_id = _clean_int(form.get("category_id"))
    if cat_id is not None:
        payload["category_id"] = cat_id

    brand_val = _clean_str(form.get("brand"))
    if brand_val is not None:
        payload["brand"] = brand_val

    barcode_val = _clean_str(form.get("barcode"))
    if barcode_val is not None:
        payload["barcode"] = barcode_val

    hsn_val = _clean_str(form.get("hsn_code"))
    if hsn_val is not None:
        payload["hsn_code"] = hsn_val

    desc_val = _clean_str(form.get("description"))
    if desc_val is not None:
        payload["description"] = desc_val

    if "unit" in form:
        raw_unit = form.get("unit")
        if isinstance(raw_unit, str):
            payload["unit"] = raw_unit
        else:
            unit_val = _clean_str(raw_unit)
            if unit_val is not None:
                payload["unit"] = unit_val

    stock_val = _clean_str(form.get("stock_status"))
    if stock_val is not None:
        payload["stock_status"] = stock_val

    min_stock = _clean_int(form.get("min_stock_alert"))
    if min_stock is not None:
        payload["min_stock_alert"] = min_stock

    # Booleans
    if "is_active" in form:
        payload["is_active"] = _clean_bool_or_raw(form.get("is_active"), default=True)

    if "track_batch" in form:
        payload["track_batch"] = _clean_bool_or_raw(form.get("track_batch"), default=False)

    if "track_expiry" in form:
        payload["track_expiry"] = _clean_bool_or_raw(form.get("track_expiry"), default=False)

    batch_val = _clean_str(form.get("batch_number"))
    if batch_val is not None:
        payload["batch_number"] = batch_val

    exp_val = _clean_str(form.get("expiry_date"))
    if exp_val is not None:
        payload["expiry_date"] = exp_val

    if final_image_url:
        payload["image_url"] = final_image_url

    if parsed_variants is not None:
        payload["variants"] = parsed_variants

    try:
        create_data = ProductCreate.model_validate(payload)
    except ValidationError as e:
        _raise_validation_error(e)

    eff_store_for_create = None
    if getattr(create_data, "store_id", None) is not None or getattr(create_data, "opening_stock", 0) or not is_tenant_wide_authorized(user, db):
        candidate_store = getattr(create_data, "store_id", None)
        if candidate_store is not None or getattr(create_data, "opening_stock", 0):
            eff_store_for_create = resolve_authorized_store_id(
                db,
                user,
                candidate_store,
                allow_tenant_default=False,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create product stock for another store",
                not_found_msg="Store not found",
            )
        else:
            eff_store_for_create = resolve_effective_store_id(db, user, None)
    else:
        eff_store_for_create = resolve_effective_store_id(db, user, None)

    product = ProductService(db).create_product(
        user.tenant_id,
        create_data,
        user_store_id=eff_store_for_create,
        created_by_id=user.id,
    )
    img_added = False
    for idx, img_url in enumerate(uploaded_urls):
        _ensure_product_image_record(db, product.id, img_url, is_primary=(idx == 0))
        img_added = True
    if not uploaded_urls and product.image_url:
        _ensure_product_image_record(db, product.id, product.image_url, is_primary=True)
        img_added = True

    if img_added:
        effective_store_id = getattr(create_data, "store_id", None) or eff_store_for_create
        product = ProductService(db).get_product(
            user.tenant_id,
            product.id,
            store_id=effective_store_id,
        )
    return product


@router.post(
    "/generate-missing-barcodes",
    response_model=GenerateMissingBarcodesResponse,
    summary="Generate Missing Barcodes in Bulk",
    description="Automatically generates and assigns unique 13-digit EAN barcodes for all products belonging to this tenant that currently have no barcode.",
    dependencies=[Depends(require_operational_write)],
)
def generate_missing_barcodes(
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID filter",
    ),
    in_store_only: bool = Query(
        default=False,
        description="When store_id is set, limit to products stocked in that store only",
    ),
    user: User = Depends(require_permission("products:create")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot generate barcodes for another store",
    )
    return ProductService(db).generate_missing_barcodes(
        user.tenant_id,
        store_id=effective_store_id,
        in_store_only=in_store_only,
    )


@router.post(
    "/barcode-batch",
    summary="Print Barcode Label Batch",
    description="Generates a printable batch of 50x25mm thermal barcode stickers (HTML print view or JSON payload) for multiple products and quantities.",
)
def print_barcode_batch(
    payload: BarcodeBatchPrintRequest,
    mode: Literal["html", "json"] = Query(
        default="html",
        description="Output format: 'html' (printable sticker sheet) or 'json' (raw sticker data)",
    ),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    import html as html_lib

    effective_store_id = resolve_effective_store_id(
        db,
        user,
        payload.store_id,
        cross_store_msg="Access denied: cannot print barcode labels for another store",
    )
    batch_result = ProductService(db).get_barcode_batch_labels(
        tenant_id=user.tenant_id,
        items=payload.items,
        store_id=effective_store_id,
        user=user,
    )
    if mode == "json":
        return batch_result

    sticker_blocks: list[str] = []
    for entry in batch_result["items"]:
        lbl = entry["label"]
        store_title = html_lib.escape(str(lbl.get("store_name") or "RETAIL STORE"))
        prod_name = html_lib.escape(str(lbl.get("product_name") or "Product"))
        barcode_val = html_lib.escape(str(lbl.get("barcode") or ""))
        curr = html_lib.escape(str(lbl.get("currency_symbol") or "₹"))
        mrp_val = float(lbl["mrp"]) if lbl.get("mrp") is not None else 0.0
        price_val = float(lbl["selling_price"]) if lbl.get("selling_price") is not None else 0.0
        mrp_line = f'<span class="mrp">MRP: {curr}{mrp_val:.2f}</span>' if mrp_val > 0 else "<span></span>"
        price_line = f'<span class="price">OUR PRICE: {curr}{price_val:.2f}</span>'
        img_src = lbl.get("barcode_image_base64") or ""

        sticker_html = (
            '<div class="sticker">'
            f'<div class="store-name">{store_title}</div>'
            f'<div class="prod-name">{prod_name}</div>'
            f'<img class="barcode-img" src="{img_src}" alt="Barcode {barcode_val}" />'
            f'<div class="pricing">{mrp_line}{price_line}</div>'
            "</div>"
        )
        sticker_blocks.extend([sticker_html] * int(entry["quantity"]))

    html_doc = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Batch Barcode Stickers ({batch_result["total_labels"]})</title>
    <style>
        @page {{ size: 50mm 25mm; margin: 0; }}
        body {{ margin: 0; padding: 20px; font-family: Arial, sans-serif; background: #f8fafc; }}
        .controls {{ margin-bottom: 16px; display: flex; gap: 12px; align-items: center; }}
        .btn {{ background: #2563eb; color: #fff; border: none; padding: 10px 18px; border-radius: 6px; cursor: pointer; font-weight: 600; }}
        .grid {{ display: flex; flex-wrap: wrap; gap: 8px; }}
        .sticker {{
            width: 50mm; height: 25mm; box-sizing: border-box; background: #fff;
            border: 1px dashed #94a3b8; padding: 1.5mm 2mm; display: flex;
            flex-direction: column; justify-content: space-between; align-items: center; text-align: center;
        }}
        .store-name {{ font-size: 7.5pt; font-weight: 800; text-transform: uppercase; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 46mm; }}
        .prod-name {{ font-size: 7pt; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 46mm; }}
        .barcode-img {{ height: 11mm; max-width: 46mm; object-fit: contain; }}
        .pricing {{ width: 100%; display: flex; justify-content: space-between; font-size: 6.5pt; }}
        .mrp {{ color: #64748b; text-decoration: line-through; }}
        .price {{ font-weight: 800; font-size: 7.5pt; }}
        @media print {{
            body {{ background: none; padding: 0; }}
            .controls {{ display: none !important; }}
            .grid {{ display: block; }}
            .sticker {{ border: none; margin: 0; page-break-after: always; }}
        }}
    </style>
</head>
<body>
    <div class="controls">
        <button class="btn" onclick="window.print()">Print {batch_result["total_labels"]} Barcode Stickers</button>
    </div>
    <div class="grid">{"".join(sticker_blocks)}</div>
</body>
</html>"""
    return HTMLResponse(content=html_doc)


@router.get(
    "/export",
    summary="Export Product Catalog (CSV or Excel)",
    description="Export complete product catalog records to CSV or Excel (.xlsx) based on optional search and filter criteria without pagination limits.",
    responses={
        200: {
            "description": "Product export file stream (CSV or Excel)",
            "content": {
                "text/csv": {
                    "schema": {"type": "string", "format": "binary"}
                },
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {
                    "schema": {"type": "string", "format": "binary"}
                },
            },
        },
        400: {"description": "Invalid query parameters"},
        401: {"description": "Not authenticated"},
        403: {"description": "Permission denied"},
    },
)
def export_products(
    format: str = Query("csv", description="Export format: 'csv' or 'excel'"),
    search: Optional[str] = Query(None, description="Optional search query in name, SKU, barcode, brand, or HSN"),
    category_id: Optional[Union[int, str]] = Query(None, description="Optional category filter ID"),
    include_subcategories: bool = Query(True, description="When filtering by category_id, also include products from its child subcategories"),
    brand: Optional[str] = Query(None, description="Optional brand filter"),
    is_active: Optional[str] = Query(None, description="Filter by active status ('all', 'true', 'false', 'active', 'inactive')"),
    store_id: Optional[Union[int, str]] = Query(None, description="Store filter for stock"),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    cleaned_search = None
    if search is not None:
        s = search.strip()
        if s:
            cleaned_search = s

    is_active_val: Optional[bool] = None
    if is_active is not None:
        act_lower = str(is_active).strip().lower()
        if act_lower in ("true", "active", "1"):
            is_active_val = True
        elif act_lower in ("false", "inactive", "0"):
            is_active_val = False

    cat_id_int: Optional[int] = None
    if category_id is not None and str(category_id).strip():
        try:
            cat_id_int = int(category_id)
        except (ValueError, TypeError):
            cat_id_int = None

    store_id_int: Optional[int] = parse_store_id_header(
        str(store_id) if store_id is not None else None
    )
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id_int,
        cross_store_msg="Access denied: cannot export products for another store",
    )

    fmt_clean = str(format).strip().lower() if format else "csv"
    if fmt_clean not in ["csv", "excel", "xlsx"]:
        fmt_clean = "csv"
    if fmt_clean == "xlsx":
        fmt_clean = "excel"

    buffer, media_type, filename = ProductService(db).export_products(
        tenant_id=user.tenant_id,
        search=cleaned_search,
        category_id=cat_id_int,
        include_subcategories=include_subcategories,
        brand=brand,
        is_active=is_active_val,
        store_id=effective_store_id,
        format=fmt_clean,
    )
    return StreamingResponse(
        buffer,
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get(
    "/summary",
    response_model=ProductCatalogSummaryResponse,
    summary="Catalog Overview & Stock Valuation Dashboard",
    description="Get comprehensive product catalog overview, stock valuation, alert counts, and category breakdown.",
)
def get_catalog_summary(
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter summary and stock valuation for a specific store ID",
    ),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view catalog summary for another store",
    )
    return ProductService(db).get_catalog_summary(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
    )


@router.get(
    "/{product_id}",
    response_model=ProductResponse,
)
def get_product(
    product_id: int,
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID to include live available stock",
    ),
    user: User = Depends(
        require_permission("products:read")
    ),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view product stock for another store",
    )
    return ProductService(db).get_product(
        user.tenant_id,
        product_id,
        store_id=effective_store_id,
        user=user,
    )


PRODUCT_UPDATE_OPENAPI_EXTRA = {
    "requestBody": {
        "required": False,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "title": "ProductUpdateFormData",
                    "properties": {
                        "name": {
                            "type": "string",
                            "title": "Product Name",
                            "description": "Full product name (2 to 255 chars, e.g. Fortune Sunflower Oil 1L)",
                        },
                        "sku": {
                            "type": "string",
                            "title": "Product SKU",
                            "description": "Unique SKU code in uppercase alphanumeric (e.g. OIL-SUN-001)",
                        },
                        "selling_price": {
                            "type": "number",
                            "title": "Selling Price (Rs.)",
                            "description": "Final retail selling price per unit (must be greater than 0)",
                        },
                        "cost_price": {
                            "type": "number",
                            "title": "Cost Price (Rs.)",
                            "description": "Purchase cost price per unit (used for margin and price override floor)",
                        },
                        "mrp": {
                            "type": "number",
                            "title": "Maximum Retail Price (MRP Rs.)",
                            "description": "Printed MRP on pack (must be >= Selling Price, or 0 if unpriced)",
                        },
                        "image_url": {
                            "type": "string",
                            "title": "Image URL (Optional)",
                            "description": "Optional direct image URL if not uploading a binary file",
                        },
                        "category_id": {
                            "type": "integer",
                            "title": "Category ID",
                            "description": "ID of existing category",
                        },
                        "brand": {
                            "type": "string",
                            "title": "Brand Name",
                            "description": "Brand / manufacturer name (e.g. Fortune, Nestle, Amul)",
                        },
                        "barcode": {
                            "type": "string",
                            "title": "Barcode / EAN",
                            "description": "Product barcode digits (auto-generated 13-digit 890 EAN-13 if omitted, or custom 8 to 50 numeric digits)",
                        },
                        "unit": {
                            "type": "string",
                            "title": "Unit of Measurement",
                            "description": "Packaging unit (e.g. pcs, kg, g, ltr, ml, box, pack)",
                        },
                        "hsn_code": {
                            "type": "string",
                            "title": "HSN Code",
                            "description": "4, 6, or 8 digits HSN code (e.g. 1512)",
                        },
                        "gst_rate": {
                            "type": "number",
                            "title": "GST Rate (%)",
                            "enum": [0, 5, 12, 18, 28],
                            "description": "Standard Indian GST slab: 0, 5, 12, 18, or 28",
                        },
                        "min_stock_alert": {
                            "type": "integer",
                            "title": "Low Stock Alert Threshold",
                            "description": "Alert threshold quantity when inventory gets low (e.g. 5 or 10)",
                        },
                        "stock_status": {
                            "type": "string",
                            "title": "Stock Status",
                            "enum": ["in_stock", "out_of_stock", "low_stock"],
                            "description": "Current stock status: in_stock, out_of_stock, or low_stock",
                        },
                        "description": {
                            "type": "string",
                            "title": "Product Description",
                            "description": "Detailed product description, specifications, or notes",
                        },
                        "is_active": {
                            "type": "boolean",
                            "title": "Is Active",
                            "description": "Set to true to make product available for sale, or false to disable",
                        },
                        "track_batch": {
                            "type": "boolean",
                            "title": "Track Batch / Lot",
                            "description": "Set to true if tracking batch numbers",
                        },
                        "track_expiry": {
                            "type": "boolean",
                            "title": "Track Expiry Date",
                            "description": "Set to true if product has expiry",
                        },
                        "batch_number": {
                            "type": "string",
                            "title": "Batch Number",
                            "description": "Batch / Lot identifier (e.g. BATCH-2026-A)",
                        },
                        "expiry_date": {
                            "type": "string",
                            "format": "date",
                            "title": "Expiry Date (YYYY-MM-DD)",
                            "description": "Expiration date YYYY-MM-DD (must be today or a future date)",
                        },
                        "image": {
                            "type": "string",
                            "format": "binary",
                            "title": "Product Photo File",
                            "description": "Upload new product photo file (.jpg, .jpeg, .png, .webp - Max 10MB)",
                        },
                    },
                },
            },
            "application/json": {
                "schema": {
                    "type": "object",
                    "title": "ProductUpdateJSON",
                    "properties": {
                        "name": {
                            "type": "string",
                            "title": "Product Name",
                            "description": "Full product name (2 to 255 chars, e.g. Fortune Sunflower Oil 1L)",
                        },
                        "sku": {
                            "type": "string",
                            "title": "Product SKU",
                            "description": "Unique SKU code in uppercase alphanumeric (e.g. OIL-SUN-001)",
                        },
                        "selling_price": {
                            "type": "number",
                            "title": "Selling Price (Rs.)",
                            "description": "Final retail selling price per unit (must be greater than 0)",
                        },
                        "cost_price": {
                            "type": "number",
                            "title": "Cost Price (Rs.)",
                            "description": "Purchase cost price per unit (used for margin and price override floor)",
                        },
                        "mrp": {
                            "type": "number",
                            "title": "Maximum Retail Price (MRP Rs.)",
                            "description": "Printed MRP on pack (must be >= Selling Price, or 0 if unpriced)",
                        },
                        "image_url": {
                            "type": "string",
                            "title": "Image URL (Optional)",
                            "description": "Optional direct image URL if not uploading a binary file",
                        },
                        "category_id": {
                            "type": "integer",
                            "title": "Category ID",
                            "description": "ID of existing category",
                        },
                        "brand": {
                            "type": "string",
                            "title": "Brand Name",
                            "description": "Brand / manufacturer name (e.g. Fortune, Nestle, Amul)",
                        },
                        "barcode": {
                            "type": "string",
                            "title": "Barcode / EAN",
                            "description": "Product barcode digits (auto-generated 13-digit 890 EAN-13 if omitted, or custom 8 to 50 numeric digits)",
                        },
                        "unit": {
                            "type": "string",
                            "title": "Unit of Measurement",
                            "description": "Packaging unit (e.g. pcs, kg, g, ltr, ml, box, pack)",
                        },
                        "hsn_code": {
                            "type": "string",
                            "title": "HSN Code",
                            "description": "4, 6, or 8 digits HSN code (e.g. 15121910)",
                        },
                        "gst_rate": {
                            "type": "number",
                            "title": "GST Rate (%)",
                            "enum": [0, 5, 12, 18, 28],
                            "description": "Standard Indian GST slab: 0, 5, 12, 18, or 28 (defaults to 0)",
                        },
                        "min_stock_alert": {
                            "type": "integer",
                            "title": "Low Stock Alert Threshold",
                            "description": "Alert threshold quantity when inventory gets low (defaults to 5)",
                        },
                        "stock_status": {
                            "type": "string",
                            "title": "Stock Status",
                            "enum": ["in_stock", "out_of_stock", "low_stock"],
                            "description": "Current stock status: in_stock, out_of_stock, or low_stock (defaults to in_stock)",
                        },
                        "description": {
                            "type": "string",
                            "title": "Product Description",
                            "description": "Detailed product description, specifications, or notes",
                        },
                        "is_active": {
                            "type": "boolean",
                            "title": "Is Active",
                            "description": "Set to true to make product available for sale, or false to disable",
                        },
                        "track_batch": {
                            "type": "boolean",
                            "title": "Track Batch / Lot",
                            "description": "Set to true if tracking batch numbers",
                        },
                        "track_expiry": {
                            "type": "boolean",
                            "title": "Track Expiry Date",
                            "description": "Set to true if product has expiry",
                        },
                        "batch_number": {
                            "type": "string",
                            "title": "Batch Number",
                            "description": "Batch / Lot identifier",
                        },
                        "expiry_date": {
                            "type": "string",
                            "format": "date",
                            "title": "Expiry Date (YYYY-MM-DD)",
                            "description": "Expiration date YYYY-MM-DD (must be today or a future date)",
                        },
                    },
                },
            },
        },
    },
}


@router.put(
    "/{product_id}",
    response_model=ProductResponse,
    summary="Update Product",
    description="Updates a product. Supports both multipart/form-data (with direct image file upload) and application/json.",
    openapi_extra=PRODUCT_UPDATE_OPENAPI_EXTRA,
    dependencies=[Depends(require_operational_write)],
)
async def update_product(
    product_id: int,
    request: Request,
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID for store-scoped response stock and access check",
    ),
    user: User = Depends(
        require_permission("products:update")
    ),
    db: Session = Depends(get_db),
):
    content_type = request.headers.get("content-type", "").lower()

    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from e

        if isinstance(body, dict):
            if "gst_rate" in body and "tax_rate" not in body:
                body["tax_rate"] = body["gst_rate"]

        try:
            update_data = ProductUpdate.model_validate(body)
        except ValidationError as e:
            _raise_validation_error(e)

        return ProductService(db).update_product(
            user.tenant_id,
            product_id,
            update_data,
            store_id=store_id,
            user=user,
        )

    # 2. Multipart / Form-data handling
    form = await request.form()

    upload_file: Any = None
    for field_key in ("image", "file"):
        val = form.get(field_key)
        if hasattr(val, "filename") and hasattr(val, "read") and getattr(val, "filename", None):
            upload_file = val
            break

    uploaded_url = await _save_product_image(upload_file)

    payload: Dict[str, Any] = {}

    name_val = _clean_str(form.get("name"))
    if name_val is not None:
        payload["name"] = name_val

    sku_val = _clean_str(form.get("sku"))
    if sku_val is not None:
        payload["sku"] = sku_val

    sp_val = _clean_decimal(form.get("selling_price"))
    if sp_val is not None:
        payload["selling_price"] = sp_val

    p_val = _clean_decimal(form.get("price"))
    if p_val is not None:
        payload["price"] = p_val

    cp_val = _clean_decimal(form.get("cost_price"))
    if cp_val is not None:
        payload["cost_price"] = cp_val

    mrp_val = _clean_decimal(form.get("mrp"))
    if mrp_val is not None:
        payload["mrp"] = mrp_val

    cat_id = _clean_int(form.get("category_id"))
    if cat_id is not None:
        payload["category_id"] = cat_id

    brand_val = _clean_str(form.get("brand"))
    if brand_val is not None:
        payload["brand"] = brand_val

    barcode_val = _clean_str(form.get("barcode"))
    if barcode_val is not None:
        payload["barcode"] = barcode_val

    if "unit" in form:
        raw_unit = form.get("unit")
        if isinstance(raw_unit, str):
            payload["unit"] = raw_unit
        else:
            unit_val = _clean_str(raw_unit)
            if unit_val is not None:
                payload["unit"] = unit_val

    hsn_val = _clean_str(form.get("hsn_code"))
    if hsn_val is not None:
        payload["hsn_code"] = hsn_val

    gst_val = _clean_decimal(form.get("gst_rate"))
    if gst_val is not None:
        payload["gst_rate"] = gst_val
        payload["tax_rate"] = gst_val
    else:
        tax_val = _clean_decimal(form.get("tax_rate"))
        if tax_val is not None:
            payload["tax_rate"] = tax_val
            payload["gst_rate"] = tax_val

    min_stock = _clean_int(form.get("min_stock_alert"))
    if min_stock is not None:
        payload["min_stock_alert"] = min_stock

    stock_val = _clean_str(form.get("stock_status"))
    if stock_val is not None:
        payload["stock_status"] = stock_val

    desc_val = _clean_str(form.get("description"))
    if desc_val is not None:
        payload["description"] = desc_val

    if "is_active" in form:
        b = _clean_optional_bool(form.get("is_active"))
        if b is not None:
            payload["is_active"] = b

    if "track_batch" in form:
        b = _clean_optional_bool(form.get("track_batch"))
        if b is not None:
            payload["track_batch"] = b

    if "track_expiry" in form:
        b = _clean_optional_bool(form.get("track_expiry"))
        if b is not None:
            payload["track_expiry"] = b

    batch_val = _clean_str(form.get("batch_number"))
    if batch_val is not None:
        payload["batch_number"] = batch_val

    exp_val = _clean_str(form.get("expiry_date"))
    if exp_val is not None:
        payload["expiry_date"] = exp_val

    if uploaded_url:
        payload["image_url"] = uploaded_url

    try:
        update_data = ProductUpdate.model_validate(payload)
    except ValidationError as e:
        _raise_validation_error(e)

    product = ProductService(db).update_product(
        user.tenant_id,
        product_id,
        update_data,
        store_id=store_id,
        user=user,
    )
    if uploaded_url:
        _ensure_product_image_record(db, product.id, uploaded_url)
        effective_store_id = resolve_effective_store_id(db, user, store_id)
        product = ProductService(db).get_product(
            user.tenant_id,
            product.id,
            store_id=effective_store_id,
            user=user,
        )
    return product


@router.patch(
    "/{product_id}/status",
    response_model=ProductResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Product Status",
    description="Activates or deactivates the product according to is_active.",
)
def update_product_status(
    product_id: int,
    data: ActiveStatusUpdate,
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID for store-scoped response stock and access check",
    ),
    user: User = Depends(
        require_permission("products:update")
    ),
    db: Session = Depends(get_db),
):
    return ProductService(db).set_active_status(
        user.tenant_id,
        product_id,
        is_active=data.is_active,
        store_id=store_id,
        user=user,
    )




@router.get(
    "/{product_id}/barcode-label",
    response_model=ProductBarcodeLabelResponse,
    summary="Printable Barcode Sticker",
    description="Generates print-ready thermal barcode sticker data (50x25mm). Select mode: 'preview' (display barcode image directly in Swagger/browser), 'download' (download PNG file), 'html' (printable web page), or 'json' (raw sticker data).",
)
def get_barcode_label(
    product_id: int,
    mode: BarcodeLabelMode = Query(
        default=BarcodeLabelMode.JSON,
        description="Select output mode: json, preview (direct barcode image in Swagger), html (printable sticker page), or download",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID to include store name on label",
    ),
    variant_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional variant ID to print a variant-specific barcode sticker",
    ),
    include_inactive: bool = Query(
        default=True,
        description="Set false to block printing labels for inactive/expired products or variants",
    ),
    format: Optional[str] = Query(
        default=None,
        description="Deprecated alias for mode ('json', 'html', 'preview', 'download')",
        include_in_schema=False,
    ),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot generate barcode label for another store",
    )
    selected_mode = (format or mode.value).lower()

    if selected_mode in ("preview", "download"):
        barcode_val, sticker_bytes = ProductService(db).get_barcode_sticker_image(
            tenant_id=user.tenant_id,
            product_id=product_id,
            store_id=effective_store_id,
            variant_id=variant_id,
            include_inactive=include_inactive,
            user=user,
        )
        disposition = "inline" if selected_mode == "preview" else "attachment"
        return Response(
            content=sticker_bytes,
            media_type="image/png",
            headers={
                "Content-Disposition": f"{disposition}; filename=sticker-{barcode_val}.png"
            },
        )

    label_data = ProductService(db).get_barcode_label(
        tenant_id=user.tenant_id,
        product_id=product_id,
        store_id=effective_store_id,
        variant_id=variant_id,
        include_inactive=include_inactive,
        user=user,
    )
    label = (
        ProductBarcodeLabelResponse.model_validate(label_data)
        if isinstance(label_data, dict)
        else label_data
    )

    if selected_mode == "html":
        return HTMLResponse(content=render_barcode_sticker_html(label))
    return label


@router.get(
    "/{product_id}/barcode/download",
    summary="Download Product Barcode",
    description="Directly downloads the product's (or variant's) barcode as a PNG image file.",
)
def download_product_barcode(
    product_id: int,
    store_id: Optional[int] = Query(default=None, gt=0),
    variant_id: Optional[int] = Query(default=None, gt=0, description="Optional variant ID to download variant barcode"),
    include_inactive: bool = Query(
        default=True,
        description="Set false to block downloading barcodes for inactive/expired products or variants",
    ),
    user: User = Depends(require_permission("products:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot download barcode for another store",
    )
    barcode_val, image_bytes = ProductService(db).get_barcode_image(
        user.tenant_id,
        product_id,
        store_id=effective_store_id,
        variant_id=variant_id,
        include_inactive=include_inactive,
        user=user,
    )
    return Response(
        content=image_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": f'attachment; filename="barcode-{barcode_val}.png"'
        },
    )


@router.post(
    "/{product_id}/generate-barcode",
    response_model=ProductResponse,
    summary="Generate Barcode for Product",
    description=(
        "Automatically generates and assigns a unique 13-digit Indian EAN-13 barcode (890...) "
        "for a product that does not yet have one. Rejects with 409 Conflict if the product already "
        "has a barcode (single immutable barcode per product)."
    ),
    dependencies=[Depends(require_operational_write)],
)
def generate_product_barcode(
    product_id: int,
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Optional store ID to validate store access",
    ),
    user: User = Depends(require_permission("products:create")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot generate barcode for another store",
    )
    return ProductService(db).generate_barcode_for_product(
        user.tenant_id,
        product_id,
        store_id=effective_store_id,
        user=user,
    )


@router.delete(
    "/{product_id}",
    status_code=204,
    responses={
        204: {
            "description": "Product deleted successfully",
        }
    },
    dependencies=[Depends(require_operational_write)],
)
def delete_product(
    product_id: int,
    user: User = Depends(
        require_permission("products:delete")
    ),
    db: Session = Depends(get_db),
):
    ProductService(db).delete_product(
        user.tenant_id,
        product_id,
        user=user,
    )


ADD_IMAGE_OPENAPI_EXTRA = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "title": "AddProductImageFormData",
                    "required": ["images"],
                    "properties": {
                        "images": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "format": "binary",
                            },
                            "title": "Product Photo(s)",
                            "description": "Upload single or multiple product photo files (.jpg, .jpeg, .png, .webp - Max 10MB each)",
                        },
                        "is_primary": {
                            "type": "boolean",
                            "title": "Set First Photo as Primary",
                            "description": "True to make first photo the primary cover photo",
                            "default": False,
                        },
                    },
                },
            },
            "application/json": {
                "schema": {
                    "type": "object",
                    "title": "AddProductImageJSON",
                    "required": ["image_urls"],
                    "properties": {
                        "image_urls": {
                            "type": "array",
                            "items": {"type": "string"},
                            "title": "Photo URL(s)",
                            "description": "One or multiple photo URLs to add (e.g. ['/uploads/products/photo1.png'])",
                        },
                        "is_primary": {
                            "type": "boolean",
                            "title": "Set as Primary Photo",
                            "description": "True to make this the main product photo, or false for gallery photo",
                            "default": False,
                        },
                    },
                },
            },
        },
    },
}


@router.post(
    "/{product_id}/images",
    response_model=Union[list[ProductImageResponse], ProductImageResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Add Product Images",
    description="Uploads one or multiple photo files for a product gallery. Supports both multipart/form-data (multi-file upload) and application/json.",
    openapi_extra=ADD_IMAGE_OPENAPI_EXTRA,
    dependencies=[Depends(require_operational_write)],
)
async def add_product_image(
    product_id: int,
    request: Request,
    user: User = Depends(
        require_permission("products:create")
    ),
    db: Session = Depends(get_db),
):
    product = ProductService(db).get_product(
        user.tenant_id,
        product_id,
        user=user,
    )

    content_type = request.headers.get("content-type", "").lower()
    created_images: list[ProductImage] = []

    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from e

        is_primary = bool(body.get("is_primary", False))
        urls = []
        if body.get("image_urls") and isinstance(body.get("image_urls"), list):
            urls.extend(body.get("image_urls"))
        elif body.get("image_url"):
            urls.append(body.get("image_url"))

        if not urls:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="image_url or image_urls is required",
            )

        if is_primary:
            db.query(ProductImage).filter(
                ProductImage.product_id == product.id
            ).update({"is_primary": False})

        has_existing_primary = (
            db.query(ProductImage.id)
            .filter(ProductImage.product_id == product.id, ProductImage.is_primary.is_(True))
            .first()
            is not None
        )

        for idx, u in enumerate(urls):
            should_be_primary = False
            if is_primary and idx == 0:
                should_be_primary = True
            elif not has_existing_primary and idx == 0:
                should_be_primary = True

            img = ProductImage(product_id=product.id, image_url=u, is_primary=should_be_primary)
            db.add(img)
            created_images.append(img)

        db.commit()
        for img in created_images:
            db.refresh(img)

        return created_images if len(created_images) > 1 else created_images[0]

    # Multipart / Form-data handling (supports multi-file upload)
    form = await request.form()
    is_primary = _clean_bool(form.get("is_primary"), default=False)

    upload_files: list[Any] = []
    for field_key in ("images", "image", "files", "file"):
        for f in form.getlist(field_key):
            if hasattr(f, "filename") and hasattr(f, "read") and getattr(f, "filename", None):
                upload_files.append(f)

    uploaded_urls: list[str] = []
    for f in upload_files:
        u = await _save_product_image(f)
        if u:
            uploaded_urls.append(u)

    raw_single_url = _clean_str(form.get("image_url"))
    if raw_single_url and not uploaded_urls:
        uploaded_urls.append(raw_single_url)

    if not uploaded_urls:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one image file or image_url is required",
        )

    if is_primary:
        db.query(ProductImage).filter(
            ProductImage.product_id == product.id
        ).update({"is_primary": False})

    has_existing_primary = (
        db.query(ProductImage.id)
        .filter(ProductImage.product_id == product.id, ProductImage.is_primary.is_(True))
        .first()
        is not None
    )

    for idx, u in enumerate(uploaded_urls):
        should_be_primary = False
        if is_primary and idx == 0:
            should_be_primary = True
        elif not has_existing_primary and idx == 0:
            should_be_primary = True

        img = ProductImage(product_id=product.id, image_url=u, is_primary=should_be_primary)
        db.add(img)
        created_images.append(img)

    db.commit()
    for img in created_images:
        db.refresh(img)

    return created_images if len(created_images) > 1 else created_images[0]


@router.get(
    "/{product_id}/images",
    response_model=list[ProductImageResponse],
)
def list_product_images(
    product_id: int,
    user: User = Depends(
        require_permission("products:read")
    ),
    db: Session = Depends(get_db),
):
    product = ProductService(db).get_product(
        user.tenant_id,
        product_id,
        user=user,
    )

    return (
        db.query(ProductImage)
        .filter(
            ProductImage.product_id == product.id
        )
        .order_by(
            ProductImage.is_primary.desc(),
            ProductImage.id.asc(),
        )
        .all()
    )


@router.delete(
    "/{product_id}/images/{image_id}",
    status_code=204,
    responses={
        204: {
            "description": "Product image deleted successfully",
        }
    },
    dependencies=[Depends(require_operational_write)],
)
def delete_product_image(
    product_id: int,
    image_id: int,
    user: User = Depends(
        require_permission("products:delete")
    ),
    db: Session = Depends(get_db),
):
    product = ProductService(db).get_product(
        user.tenant_id,
        product_id,
        user=user,
    )

    image = (
        db.query(ProductImage)
        .filter(
            ProductImage.id == image_id,
            ProductImage.product_id == product.id,
        )
        .first()
    )

    if not image:
        raise HTTPException(
            status_code=404,
            detail="Product image not found",
        )

    was_primary = image.is_primary
    img_url = image.image_url

    db.delete(image)
    db.commit()

    if was_primary:
        next_img = (
            db.query(ProductImage)
            .filter(ProductImage.product_id == product.id)
            .order_by(ProductImage.id.asc())
            .first()
        )
        if next_img:
            next_img.is_primary = True
            db.commit()

    if img_url and img_url.startswith("/uploads/products/"):
        import os
        rel_path = img_url.lstrip("/")
        try:
            if os.path.exists(rel_path):
                os.remove(rel_path)
        except Exception:
            pass



