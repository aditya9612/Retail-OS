from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import ForbiddenException
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    require_operational_write,
    require_permission,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.core.tenant import get_request_store_id_ctx
from app.models.user import User
from app.schemas.common import ListWithCountsResponse
from app.schemas.order import (
    OrderCounts,
    OrderThermalMode,
    OrderAddItemsRequest,
    OrderCreate,
    OrderItemCreate,
    OrderReceiptResponse,
    OrderResponse,
    OrderStatusUpdateRequest,
    OrderStatsResponse,
    OrderTrackingResponse,
    OrderUpdate,
    POSCheckoutRequest,
    POSCheckoutResponse,
)
from app.services.order_service import OrderService

router = APIRouter(prefix="/orders", tags=["orders"])


def _resolve_scoped_store_id(
    user: User,
    db: Session,
    requested_store_id: Optional[int],
) -> Optional[int]:
    """Enforce store-level access isolation while allowing tenant-wide admins full visibility."""
    return resolve_effective_store_id(
        db,
        user,
        requested_store_id,
        cross_store_msg="Access denied: cannot view orders for another store",
        not_found_msg="Store not found",
    )


@router.get("", response_model=ListWithCountsResponse[OrderResponse, OrderCounts])
def list_orders(
    store_id: Optional[int] = Query(None, gt=0, description="Filter by store ID"),
    status: Optional[str] = Query(None, description="Filter by order status"),
    payment_status: Optional[str] = Query(None, description="Filter by payment status (paid, unpaid, partial, pending, refunded)"),
    payment_method: Optional[str] = Query(None, description="Filter by payment method (cash, upi, card, wallet)"),
    customer_id: Optional[int] = Query(None, gt=0, description="Filter by customer ID"),
    order_type: Optional[str] = Query(None, description="Filter by order type (pos, ecommerce)"),
    date_from: Optional[datetime] = Query(None, description="Filter orders created on or after this date"),
    date_to: Optional[datetime] = Query(None, description="Filter orders created on or before this date"),
    search: Optional[str] = Query(None, description="Search by order number, notes, coupon code, customer name, or customer phone"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Page size"),
    user: User = Depends(require_permission("orders:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_scoped_store_id(user, db, store_id)
    return OrderService(db).list_orders_with_counts(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        status=status,
        payment_status=payment_status,
        payment_method=payment_method,
        customer_id=customer_id,
        order_type=order_type,
        date_from=date_from,
        date_to=date_to,
        search=search,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=OrderResponse, status_code=201, dependencies=[Depends(require_operational_write)])
def create_order(
    data: OrderCreate,
    user: User = Depends(require_permission("orders:create")),
    db: Session = Depends(get_db),
):
    if (
        data.store_id is None
        and get_request_store_id_ctx() is None
        and is_tenant_wide_authorized(user, db)
        and getattr(user, "store_id", None) is None
    ):
        raise HTTPException(status_code=422, detail="store_id is required")
    effective_store_id = resolve_authorized_store_id(
        db,
        user,
        data.store_id,
        allow_tenant_default=False,
        missing_store_msg="Access denied: user has no assigned store",
        cross_store_msg="Access denied: cannot create order for another store",
        not_found_msg="Store not found",
    )
    data.store_id = effective_store_id
    return OrderService(db).create_order(user.tenant_id, user.id, data)


@router.post("/pos-checkout", response_model=POSCheckoutResponse, status_code=201, dependencies=[Depends(require_operational_write)])
def pos_checkout(
    data: POSCheckoutRequest,
    user: User = Depends(require_permission("orders:create")),
    db: Session = Depends(get_db),
):
    if (
        data.store_id is None
        and get_request_store_id_ctx() is None
        and is_tenant_wide_authorized(user, db)
        and getattr(user, "store_id", None) is None
    ):
        raise HTTPException(status_code=422, detail="store_id is required")
    effective_store_id = resolve_authorized_store_id(
        db,
        user,
        data.store_id,
        allow_tenant_default=False,
        missing_store_msg="Access denied: user has no assigned store",
        cross_store_msg="Access denied: cannot create order for another store",
        not_found_msg="Store not found",
    )
    data.store_id = effective_store_id
    return OrderService(db).pos_checkout(user.tenant_id, user.id, data)


@router.get("/stats", response_model=OrderStatsResponse)
def get_order_stats(
    store_id: Optional[int] = Query(None, gt=0, description="Filter stats by store ID"),
    date_from: Optional[datetime] = Query(None, description="Start date"),
    date_to: Optional[datetime] = Query(None, description="End date"),
    user: User = Depends(require_permission("orders:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_scoped_store_id(user, db, store_id)
    return OrderService(db).get_order_stats(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        date_from=date_from,
        date_to=date_to,
    )


@router.get(
    "/export",
    summary="Export orders to Excel or CSV",
    description=(
        "Exports tenant order records as a styled Excel workbook (.xlsx with highlighted bold headings, "
        "auto-adjusted widths, frozen header row, and auto-filters) or structured UTF-8 BOM CSV report "
        "(with report title, real Business/Store metadata, clear headings, sanitized cells, and payment totals). "
        "Requires 'orders:read' permission."
    ),
    responses={
        200: {
            "content": {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {},
                "text/csv": {},
            },
            "description": "Exported Orders data stream.",
        }
    },
)
def export_orders(
    format: str = Query("excel", description="Export format: excel or csv"),
    status: Optional[str] = Query(None, description="Filter by status"),
    order_type: Optional[str] = Query(None, description="Filter by order type"),
    store_id: Optional[int] = Query(None, gt=0, description="Filter by store ID"),
    date_from: Optional[datetime] = Query(None, description="Start date"),
    date_to: Optional[datetime] = Query(None, description="End date"),
    user: User = Depends(require_permission("orders:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = _resolve_scoped_store_id(user, db, store_id)
    buffer, media_type, filename = OrderService(db).export_orders(
        tenant_id=user.tenant_id,
        format=format,
        store_id=effective_store_id,
        status=status,
        order_type=order_type,
        date_from=date_from,
        date_to=date_to,
    )
    return StreamingResponse(
        buffer,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{order_id}", response_model=OrderResponse)
def get_order(
    order_id: int = Path(..., gt=0, description="Order ID must be a positive integer"),
    user: User = Depends(require_permission("orders:read")),
    db: Session = Depends(get_db),
):
    return OrderService(db).get_order(user.tenant_id, order_id, user=user)


@router.patch("/{order_id}", response_model=OrderResponse, dependencies=[Depends(require_operational_write)])
def update_order(
    data: OrderUpdate,
    order_id: int = Path(..., gt=0, description="Order ID must be a positive integer"),
    user: User = Depends(require_permission("orders:update")),
    db: Session = Depends(get_db),
):
    return OrderService(db).update_order(user.tenant_id, order_id, data, user=user)


@router.post("/{order_id}/items", response_model=OrderResponse, dependencies=[Depends(require_operational_write)])
def add_order_items(
    data: OrderAddItemsRequest,
    order_id: int = Path(..., gt=0, description="Order ID must be a positive integer"),
    user: User = Depends(require_permission("orders:create")),
    db: Session = Depends(get_db),
):
    return OrderService(db).add_order_items(user.tenant_id, order_id, data.items, user=user)


@router.get(
    "/{order_id}/receipt",
    summary="Get Order Receipt (Structured or 80mm Thermal)",
    description=(
        "Returns order receipt. Supports optional mode query parameter "
        "('preview', 'view', 'download', 'pdf', 'html', 'json', 'text'). "
        "Defaults to structured JSON payload with formatted receipt text when mode is omitted."
    ),
    response_model=OrderReceiptResponse,
    responses={
        200: {
            "model": OrderReceiptResponse,
            "description": "Structured JSON receipt payload or 80mm thermal output (PNG, HTML, PDF, Text).",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/OrderReceiptResponse"},
                    "description": "Structured JSON receipt payload",
                },
                "image/png": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "Visual 80mm thermal receipt PNG rendered directly in Swagger UI",
                },
                "text/html": {
                    "schema": {"type": "string"},
                    "description": "Styled 80mm thermal receipt HTML for browser preview or print",
                },
                "application/pdf": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "80mm thermal receipt PDF document",
                },
                "text/plain": {
                    "schema": {"type": "string"},
                    "description": "Raw 80mm ESC/POS thermal printer text stream or download",
                },
            },
        }
    },
)
def get_order_receipt(
    order_id: int = Path(..., gt=0, description="Order ID must be a positive integer"),
    request: Request = None,
    mode: Optional[OrderThermalMode] = Query(
        default=None,
        description="Optional thermal output mode: preview, view, download, pdf, html, json, text. Defaults to structured JSON receipt if omitted.",
    ),
    paper_width: Optional[str] = Query(
        default=None,
        description="Optional roll paper width override ('80mm' or '58mm')",
    ),
    user: User = Depends(require_permission("orders:read")),
    db: Session = Depends(get_db),
):
    base_url = str(request.base_url).rstrip("/") if request is not None else None
    if mode and mode != OrderThermalMode.json:
        return OrderService(db).export_order_thermal(
            tenant_id=user.tenant_id,
            order_id=order_id,
            mode=mode,
            user=user,
            base_url=base_url,
            paper_width=paper_width,
        )
    return OrderService(db).get_order_receipt(user.tenant_id, order_id, user=user, base_url=base_url)


@router.post("/{order_id}/confirm", response_model=OrderResponse, dependencies=[Depends(require_operational_write)])
def confirm_order(
    order_id: int,
    user: User = Depends(require_permission("orders:create")),
    db: Session = Depends(get_db),
):
    return OrderService(db).confirm_order(user.tenant_id, order_id, user=user)


@router.post("/{order_id}/cancel", response_model=OrderResponse, dependencies=[Depends(require_operational_write)])
def cancel_order(
    order_id: int,
    restore_stock: bool = Query(False, description="Restore reserved inventory back to stock upon cancellation"),
    user: User = Depends(require_permission("orders:create")),
    db: Session = Depends(get_db),
):
    return OrderService(db).cancel_order(user.tenant_id, order_id, restore_stock=restore_stock, user=user)


@router.patch("/{order_id}/status", response_model=OrderResponse, dependencies=[Depends(require_operational_write)])
def update_order_status(
    order_id: int,
    data: OrderStatusUpdateRequest,
    user: User = Depends(require_permission("orders:update")),
    db: Session = Depends(get_db),
):
    return OrderService(db).update_order_status(
        user.tenant_id,
        order_id,
        data.status,
        data.remarks,
        user=user,
    )


@router.get(
    "/{order_id}/tracking",
    response_model=list[OrderTrackingResponse],
)
def order_tracking(
    order_id: int,
    user: User = Depends(require_permission("orders:read")),
    db: Session = Depends(get_db),
):
    return OrderService(db).get_order_tracking(
        user.tenant_id,
        order_id,
        user=user,
    )
