import html
from typing import Literal, Optional
from fastapi import APIRouter, Depends, Path, Query, Response, status
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user, require_operational_write, require_permission
from app.models.user import User
from app.schemas.common import ListWithCountsResponse
from app.schemas.order_return import (
    OrderReturnCounts,
    OrderReturnCreate,
    OrderReturnExchangeRequest,
    OrderReturnRejectRequest,
    OrderReturnResponse,
    OrderReturnSlipMode,
    OrderReturnSlipResponse,
    OrderReturnStatsResponse,
    OrderReturnStatusUpdate,
    OrderReturnUpdate,
)
from app.services.order_return_service import OrderReturnService


router = APIRouter(
    prefix="/order-returns",
    tags=["Order Returns"],
)


@router.post(
    "",
    response_model=OrderReturnResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Create Return",
)
def create_return(
    data: OrderReturnCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing:refund")),
):
    return OrderReturnService.create_return(
        db=db,
        data=data,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        user=current_user,
    )


@router.get(
    "",
    response_model=ListWithCountsResponse[OrderReturnResponse, OrderReturnCounts],
    summary="List Returns",
)
def list_returns(
    skip: int = Query(
        0,
        ge=0,
        description="Number of records to skip",
    ),
    limit: int = Query(
        20,
        ge=1,
        le=100,
        description="Maximum records to return",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Filter order returns by store ID"),
    status: Optional[str] = Query(None, description="Filter by status (requested, approved, completed, rejected)"),
    customer_id: Optional[int] = Query(None, gt=0, description="Filter by customer ID"),
    order_id: Optional[int] = Query(None, gt=0, description="Filter by order ID"),
    search: Optional[str] = Query(None, description="Search by RMA number, reason, remarks"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("orders:read")),
):
    return OrderReturnService.list_returns_with_counts(
        db=db,
        tenant_id=current_user.tenant_id,
        skip=skip,
        limit=limit,
        store_id=store_id,
        status=status,
        customer_id=customer_id,
        order_id=order_id,
        search=search,
        user=current_user,
    )


@router.get(
    "/stats",
    response_model=OrderReturnStatsResponse,
    summary="Order Returns Dashboard Stats & Metrics",
)
def get_order_returns_stats(
    store_id: Optional[int] = Query(None, gt=0, description="Filter stats by store ID"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("orders:read")),
):
    return OrderReturnService.get_stats(
        db=db,
        tenant_id=current_user.tenant_id,
        store_id=store_id,
        user=current_user,
    )


@router.get(
    "/{return_id}",
    response_model=OrderReturnResponse,
    summary="Get Return",
)
def get_return(
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("orders:read")),
):
    return OrderReturnService.get_return(
        db=db,
        return_id=return_id,
        tenant_id=current_user.tenant_id,
        user=current_user,
    )


@router.patch(
    "/{return_id}",
    response_model=OrderReturnResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Return",
)
def update_return(
    data: OrderReturnUpdate,
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing:refund")),
):
    return OrderReturnService.update_return(
        db=db,
        return_id=return_id,
        data=data,
        tenant_id=current_user.tenant_id,
        user=current_user,
    )


@router.patch(
    "/{return_id}/status",
    response_model=OrderReturnResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Return Status",
)
def update_return_status(
    data: OrderReturnStatusUpdate,
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing:refund")),
):
    return OrderReturnService.update_status(
        db=db,
        return_id=return_id,
        data=data,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        user=current_user,
    )


@router.post(
    "/{return_id}/approve",
    response_model=OrderReturnResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Approve Return",
)
def approve_return(
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing:refund")),
):
    return OrderReturnService.approve_return(
        db=db,
        return_id=return_id,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        user=current_user,
    )


@router.post(
    "/{return_id}/reject",
    response_model=OrderReturnResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Reject Return",
)
def reject_return(
    data: OrderReturnRejectRequest,
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing:refund")),
):
    return OrderReturnService.reject_return(
        db=db,
        return_id=return_id,
        tenant_id=current_user.tenant_id,
        remarks=data.remarks,
        user_id=current_user.id,
        user=current_user,
    )


@router.post(
    "/{return_id}/complete",
    response_model=OrderReturnResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Complete Return & Restock Inventory",
)
def complete_return(
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing:refund")),
):
    return OrderReturnService.complete_return(
        db=db,
        return_id=return_id,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        user=current_user,
    )


@router.post(
    "/{return_id}/exchange",
    response_model=OrderReturnResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Create Exchange Order for Returned Items",
)
def exchange_return(
    data: OrderReturnExchangeRequest,
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing:refund")),
):
    return OrderReturnService.process_exchange(
        db=db,
        return_id=return_id,
        data=data,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        user=current_user,
    )


@router.get(
    "/{return_id}/slip",
    summary="Printable RMA / Return Slip (Visual Preview, HTML, or JSON)",
    description=(
        "Generate a customer return slip (RMA). "
        "Supports 'preview' (visual image rendered directly in Swagger UI), "
        "'view' (inline browser preview with print trigger), "
        "'pdf' (printable A4 PDF return slip), "
        "'download' (HTML file download), "
        "'html' (raw printable HTML), or 'json' (structured payload)."
    ),
    responses={
        200: {
            "model": OrderReturnSlipResponse,
            "description": "Visual RMA slip preview (PNG), A4 PDF, HTML render, file download, or JSON payload.",
            "content": {
                "image/png": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "Visual RMA Return Slip PNG rendered directly in Swagger UI",
                },
                "application/pdf": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "Printable A4 PDF RMA return slip",
                },
                "text/html": {
                    "schema": {"type": "string"},
                    "description": "HTML RMA return slip for browser viewing or printing",
                },
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/OrderReturnSlipResponse"},
                },
            },
        }
    },
)
def get_return_slip(
    return_id: int = Path(
        ...,
        gt=0,
        description="Return ID must be a positive integer",
    ),
    mode: OrderReturnSlipMode = Query(
        default=OrderReturnSlipMode.preview,
        description="Select output mode from dropdown: 'preview' (renders image directly in Swagger UI), 'pdf' (printable A4 PDF), 'view' (inline browser preview), 'download' (HTML download), or 'json' (structured payload)",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("orders:read")),
):
    selected_mode = mode.value if hasattr(mode, "value") else str(mode)

    if selected_mode == "preview":
        image_bytes = OrderReturnService.get_return_slip_image(
            db=db,
            return_id=return_id,
            tenant_id=current_user.tenant_id,
            user=current_user,
        )
        return Response(
            content=image_bytes,
            media_type="image/png",
            headers={"Content-Disposition": "inline"},
        )

    slip = OrderReturnService.get_return_slip(
        db=db,
        return_id=return_id,
        tenant_id=current_user.tenant_id,
        user=current_user,
    )

    if selected_mode == "pdf":
        pdf_bytes = OrderReturnService.get_return_slip_pdf(
            db=db,
            return_id=return_id,
            tenant_id=current_user.tenant_id,
            user=current_user,
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="return_slip_{slip.return_number}.pdf"'
            },
        )

    if selected_mode in ("html", "view", "download"):
        auto_print_script = "<script>window.onload = function() { window.print(); };</script>" if selected_mode == "view" else ""
        rows_html = "".join([
            f"""<tr>
                <td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(str(item.product_name or ''))}</td>
                <td style="padding: 8px; border-bottom: 1px solid #e2e8f0;">{html.escape(str(item.sku or '-'))}</td>
                <td style="padding: 8px; border-bottom: 1px solid #e2e8f0; text-align: center;">{item.quantity}</td>
                <td style="padding: 8px; border-bottom: 1px solid #e2e8f0; text-align: right;">₹{item.unit_price:.2f}</td>
                <td style="padding: 8px; border-bottom: 1px solid #e2e8f0; text-align: right;">₹{item.total_amount:.2f}</td>
                <td style="padding: 8px; border-bottom: 1px solid #e2e8f0; text-align: center;">{html.escape(str(item.condition or ''))}</td>
            </tr>"""
            for item in slip.items
        ])

        store_header_lines = []
        if slip.store_name:
            store_header_lines.append(f'<div style="font-size: 16px; font-weight: 700; color: #0f172a;">{html.escape(str(slip.store_name))}</div>')
        sub_parts = [p for p in [slip.store_address, f"Tel: {slip.store_phone}" if slip.store_phone else None, f"GSTIN: {slip.gstin}" if slip.gstin else None] if p]
        if sub_parts:
            store_header_lines.append(f'<div style="font-size: 12px; color: #64748b; margin-bottom: 6px;">{html.escape(" | ".join(sub_parts))}</div>')
        store_header_html = "".join(store_header_lines)
        footer_html = f'<div style="margin-top: 20px; text-align: center; font-size: 12px; color: #64748b;">{html.escape(str(slip.footer_text))}</div>' if slip.footer_text else ""

        html_content = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Return Slip - {html.escape(str(slip.return_number))}</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 40px; color: #1e293b; }}
        .header {{ border-bottom: 2px solid #0f172a; padding-bottom: 16px; margin-bottom: 24px; display: flex; justify-content: space-between; align-items: flex-start; }}
        .badge {{ background-color: #0f172a; color: #ffffff; padding: 4px 12px; border-radius: 9999px; font-size: 12px; font-weight: 600; text-transform: uppercase; }}
        .grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 16px; margin-bottom: 24px; }}
        table {{ width: 100%; border-collapse: collapse; margin-top: 16px; }}
        th {{ background: #f8fafc; padding: 10px 8px; border-bottom: 2px solid #cbd5e1; text-align: left; font-size: 13px; }}
        .total-box {{ margin-top: 24px; text-align: right; background: #f8fafc; padding: 16px; border-radius: 8px; }}
        .btn-print {{ background: #2563eb; color: white; border: none; padding: 8px 16px; border-radius: 6px; cursor: pointer; }}
        @media print {{ .no-print {{ display: none; }} }}
    </style>
</head>
<body>
    <div class="no-print" style="margin-bottom: 20px; text-align: right;">
        <button class="btn-print" onclick="window.print()">Print RMA Slip</button>
    </div>
    <div class="header">
        <div>
            {store_header_html}
            <h1 style="margin: 0 0 8px 0; font-size: 24px; font-weight: 700;">RETURN SLIP / RMA</h1>
            <div style="font-size: 14px; color: #64748b;">RMA No: <strong>{html.escape(str(slip.return_number))}</strong></div>
            <div style="font-size: 14px; color: #64748b;">Date: {slip.created_at.strftime('%Y-%m-%d %H:%M')}</div>
        </div>
        <div style="text-align: right;">
            <span class="badge">{html.escape(str(slip.status))}</span>
            <div style="margin-top: 8px; font-size: 13px; color: #64748b;">Type: {html.escape(str(slip.return_type))}</div>
        </div>
    </div>

    <div class="grid">
        <div style="background: #f8fafc; padding: 16px; border-radius: 8px;">
            <h4 style="margin: 0 0 8px 0; color: #475569;">Customer Details</h4>
            <div>Name: <strong>{html.escape(str(slip.customer_name or 'N/A'))}</strong></div>
            <div>Phone: {html.escape(str(slip.customer_phone or 'N/A'))}</div>
            <div>Customer ID: #{slip.customer_id}</div>
        </div>
        <div style="background: #f8fafc; padding: 16px; border-radius: 8px;">
            <h4 style="margin: 0 0 8px 0; color: #475569;">Order Information</h4>
            <div>Order ID: #{slip.order_id} ({html.escape(str(slip.order_number or ''))})</div>
            <div>Store: {html.escape(str(slip.store_name or 'Main Store'))}</div>
            <div>Reason: <em>{html.escape(str(slip.reason or ''))}</em></div>
        </div>
    </div>

    <h3 style="margin-top: 24px; margin-bottom: 8px;">Returned Items</h3>
    <table>
        <thead>
            <tr>
                <th>Product</th>
                <th>SKU</th>
                <th style="text-align: center;">Qty</th>
                <th style="text-align: right;">Unit Price</th>
                <th style="text-align: right;">Total</th>
                <th style="text-align: center;">Condition</th>
            </tr>
        </thead>
        <tbody>
            {rows_html}
        </tbody>
    </table>

    <div class="total-box">
        <div style="font-size: 16px; margin-bottom: 4px;">Return Value: <strong>₹{slip.total_amount:.2f}</strong></div>
        <div style="font-size: 18px; color: #16a34a;">Refund / Credit Amount: <strong>₹{slip.refund_amount:.2f}</strong></div>
    </div>
    {footer_html}
    {auto_print_script}
</body>
</html>"""
        headers = (
            {"Content-Disposition": f'attachment; filename="return_slip_{slip.return_number}.html"'}
            if selected_mode == "download"
            else {"Content-Disposition": "inline"}
        )
        return HTMLResponse(content=html_content, headers=headers)

    return slip
