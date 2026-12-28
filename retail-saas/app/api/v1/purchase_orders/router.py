from datetime import date
import re
from typing import Literal, Optional
from fastapi import APIRouter, Depends, Path as FastAPIPath, Query, Response, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import AppException, ForbiddenException
from app.core.pdf_utils import render_pdf_or_preview
from app.core.security import has_permission, require_operational_write, require_permission
from app.models.user import User

from app.schemas.common import ListWithCountsResponse
from app.schemas.grn import GRNResponse
from app.schemas.purchase_order import (
    PurchaseOrderApproveRequest,
    PurchaseOrderCancelRequest,
    PurchaseOrderCounts,
    PurchaseOrderCreate,
    PurchaseOrderDeleteResponse,
    PurchaseOrderReceive,
    PurchaseOrderResponse,
    PurchaseOrderStatsResponse,
    PurchaseOrderStatusUpdate,
    PurchaseOrderUpdate,
)

from app.services.purchase_order_service import PurchaseOrderService

router = APIRouter(
    prefix="/purchase-orders",
    tags=["Purchase Orders"],
)


@router.post(
    "",
    response_model=PurchaseOrderResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
)
def create_purchase_order(
    data: PurchaseOrderCreate,
    user: User = Depends(require_permission("purchase_orders:create")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).create_purchase_order(
        tenant_id=user.tenant_id,
        data=data,
        user_id=user.id,
        user=user,
    )


@router.get(
    "",
    response_model=ListWithCountsResponse[PurchaseOrderResponse, PurchaseOrderCounts],
)
def list_purchase_orders(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    status: Optional[str] = Query(None, description="Filter by status (draft, approved, partially_received, received, cancelled)"),
    supplier_id: Optional[int] = Query(None, description="Filter by supplier ID"),
    store_id: Optional[int] = Query(None, description="Filter by destination store ID"),
    warehouse_id: Optional[int] = Query(None, description="Filter by destination warehouse ID"),
    search: Optional[str] = Query(None, description="Search by PO number, invoice number, or supplier name"),
    from_date: Optional[date] = Query(None, description="Filter created on or after date (YYYY-MM-DD)"),
    to_date: Optional[date] = Query(None, description="Filter created on or before date (YYYY-MM-DD)"),
    delivery_from_date: Optional[date] = Query(None, description="Filter expected delivery on or after date"),
    delivery_to_date: Optional[date] = Query(None, description="Filter expected delivery on or before date"),
    response: Response = None,
    user: User = Depends(require_permission("purchase_orders:read")),
    db: Session = Depends(get_db),
):
    result = PurchaseOrderService(db).list_purchase_orders_with_counts(
        tenant_id=user.tenant_id,
        page=page,
        page_size=page_size,
        status=status,
        supplier_id=supplier_id,
        store_id=store_id,
        warehouse_id=warehouse_id,
        search=search,
        from_date=from_date,
        to_date=to_date,
        delivery_from_date=delivery_from_date,
        delivery_to_date=delivery_to_date,
        user=user,
    )

    if response is not None:
        response.headers["X-Total-Count"] = str(result["total"])
        response.headers["X-Page"] = str(result["page"])
        response.headers["X-Page-Size"] = str(result["page_size"])
        response.headers["X-Total-Pages"] = str(result["total_pages"])

    return result


@router.get(
    "/stats",
    response_model=PurchaseOrderStatsResponse,
    summary="Get Procurement KPI Statistics",
    description="Returns aggregate counts and valuation metrics for open, approved, received, and cancelled purchase orders.",
)
def get_purchase_order_stats(
    store_id: Optional[int] = Query(None, gt=0, description="Filter PO stats by store ID"),
    user: User = Depends(require_permission("purchase_orders:read")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).get_stats(
        tenant_id=user.tenant_id,
        store_id=store_id,
        user=user,
    )



@router.get(
    "/{purchase_order_id}",
    response_model=PurchaseOrderResponse,
)
def get_purchase_order(
    purchase_order_id: int = FastAPIPath(..., gt=0, description="Positive Purchase Order ID"),
    user: User = Depends(require_permission("purchase_orders:read")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).get_purchase_order(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        user=user,
    )


@router.get(
    "/{purchase_order_id}/grns",
    response_model=list[GRNResponse],
    summary="List Linked Goods Receipt Notes",
    description="Retrieves all Goods Receipt Notes (GRNs) created against this purchase order.",
)
def get_purchase_order_grns(
    purchase_order_id: int,
    user: User = Depends(require_permission("purchase_orders:read")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).get_linked_grns(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        user=user,
    )


@router.get(
    "/{purchase_order_id}/pdf",
    summary="Download or Preview Purchase Order (PDF, Excel, CSV)",
    description=(
        "Exports an official vendor Purchase Order document. "
        "Supports 'pdf' (default, Purple Indigo theme #6D28D9), 'excel' (.xlsx formatted workbook), "
        "or 'csv' formats via the `format` query parameter. "
        "Delivery mode can be `download` (attachment) or `preview` (inline display). "
        "Requires 'purchase_orders:read' permission."
    ),
    responses={
        200: {
            "content": {
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}, "description": "Visual document PNG preview for Swagger UI / browser"},
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {},
                "text/csv": {},
            },
            "description": "Rendered Purchase Order document stream in requested format.",
        }
    },
)
def get_purchase_order_pdf(
    purchase_order_id: int = FastAPIPath(..., gt=0, description="Positive Purchase Order ID"),
    format: Literal["pdf", "excel", "csv"] = Query(default="pdf", description="Export format: 'pdf', 'excel', or 'csv'"),
    mode: Optional[Literal["preview", "download"]] = Query(
        default="preview",
        description="'preview' for browser inline view, 'download' for file attachment",
    ),
    user: User = Depends(require_permission("purchase_orders:read")),
    db: Session = Depends(get_db),
):
    effective_mode = "download" if mode == "download" else "preview"
    service = PurchaseOrderService(db)
    po = service.get_purchase_order(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        user=user,
    )

    safe_order_no = re.sub(r"[^A-Za-z0-9._-]", "_", str(po.order_number or purchase_order_id)).strip("_") or str(purchase_order_id)
    filename_base = f"PO-{safe_order_no}"

    if format == "pdf":
        file_bytes = service.generate_pdf(
            tenant_id=user.tenant_id,
            purchase_order_id=purchase_order_id,
            user=user,
            po=po,
        )
        return render_pdf_or_preview(
            pdf_content=file_bytes,
            filename_base=filename_base,
            mode=effective_mode,
        )
    elif format == "excel":
        file_bytes = service.generate_excel(
            tenant_id=user.tenant_id,
            purchase_order_id=purchase_order_id,
            user=user,
            po=po,
        )
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
        disposition = "attachment"
    elif format == "csv":
        file_bytes = service.generate_single_csv(
            tenant_id=user.tenant_id,
            purchase_order_id=purchase_order_id,
            user=user,
            po=po,
        )
        media_type = "text/csv; charset=utf-8"
        ext = "csv"
        disposition = "inline" if effective_mode == "preview" else "attachment"
    else:
        raise AppException(f"Unsupported export format '{format}'. Choose from: pdf, excel, csv")

    return Response(
        content=file_bytes,
        media_type=media_type,
        headers={
            "Content-Disposition": f"{disposition}; filename={filename_base}.{ext}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.patch(
    "/{purchase_order_id}",
    response_model=PurchaseOrderResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Purchase Order",
    description=(
        "Updates a draft purchase order, or reopens an unreceived 'approved' purchase order back to 'draft' "
        "(by passing status='draft') for editing. Workflow transitions ('approved', 'partially_received', "
        "'received', 'cancelled') can use PATCH /status, POST /approve, POST /receive, or POST /cancel."
    ),
)
def update_purchase_order(
    purchase_order_id: int,
    data: PurchaseOrderUpdate,
    user: User = Depends(require_permission("purchase_orders:update")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).update_purchase_order(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        data=data,
        user=user,
    )


@router.post(
    "/{purchase_order_id}/receive",
    response_model=PurchaseOrderResponse,
    dependencies=[Depends(require_operational_write)],
)
def receive_purchase_order(
    purchase_order_id: int = FastAPIPath(..., gt=0, description="Positive Purchase Order ID"),
    data: PurchaseOrderReceive = ...,
    user: User = Depends(require_permission("purchase_orders:create")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).receive_purchase_order(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        data=data,
        user=user,
    )


def _enforce_po_status_action_permission(user: User, target_status: str) -> None:
    """Preserve exact action-specific permission checks across consolidated status transitions."""
    required_perm = "purchase_orders:update" if target_status == "draft" else "purchase_orders:create"
    perms = user.role.permissions if user.role else []
    if "*" in perms or (user.role and user.role.name.lower() in ["admin", "owner", "superadmin"]):
        return
    if has_permission(perms, required_perm):
        return
    raise ForbiddenException(f"Missing permission: {required_perm}")


@router.patch(
    "/{purchase_order_id}/status",
    response_model=PurchaseOrderResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Purchase Order Status",
    description=(
        "Consolidated Purchase Order lifecycle status endpoint. Supports 'approved' (draft -> approved), "
        "'cancelled' (draft/approved -> cancelled with mandatory reason), and 'draft' (reopen unreceived "
        "approved PO for editing). Inventory receiving ('partially_received', 'received') must use "
        "POST /purchase-orders/{purchase_order_id}/receive."
    ),
)
def update_purchase_order_status(
    purchase_order_id: int = FastAPIPath(..., gt=0, description="Positive Purchase Order ID"),
    data: PurchaseOrderStatusUpdate = ...,
    user: User = Depends(require_permission("purchase_orders:create", "purchase_orders:update")),
    db: Session = Depends(get_db),
):
    _enforce_po_status_action_permission(user, data.status)
    return PurchaseOrderService(db).update_purchase_order_status(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        data=data,
        user=user,
        user_id=user.id,
    )


@router.post(
    "/{purchase_order_id}/approve",
    response_model=PurchaseOrderResponse,
    dependencies=[Depends(require_operational_write)],
    deprecated=True,
    summary="Approve Purchase Order",
    description="Marks a draft purchase order as approved and ready for supplier dispatch.",
)
def approve_purchase_order(
    purchase_order_id: int = FastAPIPath(..., gt=0, description="Positive Purchase Order ID"),
    data: PurchaseOrderApproveRequest = PurchaseOrderApproveRequest(),
    user: User = Depends(require_permission("purchase_orders:create")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).approve_purchase_order(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        data=data,
        user_id=user.id,
        user=user,
    )


@router.post(
    "/{purchase_order_id}/cancel",
    response_model=PurchaseOrderResponse,
    dependencies=[Depends(require_operational_write)],
    deprecated=True,
    summary="Cancel Purchase Order",
    description="Cancels an unreceived purchase order with a mandatory cancellation reason.",
)
def cancel_purchase_order(
    purchase_order_id: int = FastAPIPath(..., gt=0, description="Positive Purchase Order ID"),
    data: PurchaseOrderCancelRequest = ...,
    user: User = Depends(require_permission("purchase_orders:create")),
    db: Session = Depends(get_db),
):
    return PurchaseOrderService(db).cancel_purchase_order(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        data=data,
        user=user,
    )


@router.delete(
    "/{purchase_order_id}",
    response_model=PurchaseOrderDeleteResponse,
    dependencies=[Depends(require_operational_write)],
)
def delete_purchase_order(
    purchase_order_id: int,
    user: User = Depends(require_permission("purchase_orders:delete")),
    db: Session = Depends(get_db),
):
    result = PurchaseOrderService(db).delete_purchase_order(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        user=user,
    )
    return {
        "success": True,
        "message": "Purchase order deleted successfully",
        "data": result,
    }
