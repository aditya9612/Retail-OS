from datetime import datetime
from typing import Optional, Literal

from celery.exceptions import CeleryError
from fastapi import APIRouter, Depends, Query, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.pdf_utils import render_pdf_or_preview
from app.core.exceptions import ForbiddenException, NotFoundException
from app.core.security import is_tenant_wide_authorized, require_operational_write, require_permission, resolve_authorized_store_id, resolve_effective_store_id
from app.models.store import Store
from app.models.user import User
from app.schemas.common import ListWithCountsResponse
from app.schemas.billing import (
    InvoiceCounts,
    InvoiceCreate,
    InvoicePdfStatusResponse,
    InvoicePreviewRequest,
    InvoicePreviewResponse,
    InvoiceReprintRequest,
    InvoiceThermalMode,
    InvoiceThermalResponse,
    InvoiceVoidRequest,
)
from app.schemas.order import InvoiceResponse
from app.services.billing_service import BillingService
from app.tasks.invoice_tasks import generate_invoice_pdf_task
from app.models.invoice import Invoice
from app.utils.public_links import verify_public_invoice_token


router = APIRouter(prefix="/invoices", tags=["invoices"])


@router.post("", response_model=InvoiceResponse, status_code=201)
def create_invoice(
    payload: InvoiceCreate,
    user: User = Depends(require_permission("invoices:create")),
    db: Session = Depends(get_db),
):
    payload.store_id = resolve_authorized_store_id(
        db,
        user,
        payload.store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot create invoice for another store",
    )

    return BillingService(db).create_invoice_from_cart(
        user.tenant_id,
        user.id,
        payload,
        user=user,
    )


@router.post("/preview", response_model=InvoicePreviewResponse)
def preview_invoice(
    payload: InvoicePreviewRequest,
    user: User = Depends(require_permission("invoices:create")),
    db: Session = Depends(get_db),
):
    return BillingService(db).preview_invoice(
        user.tenant_id,
        user.id,
        payload,
        user=user,
    )


@router.get(
    "",
    response_model=ListWithCountsResponse[InvoiceResponse, InvoiceCounts],
    summary="List Invoices",
    description=(
        "Lists tax invoices with pagination, optional search and filters "
        "(status, payment_status, store_id, customer_id, invoice_number, customer_name, mobile, gstin, date range), "
        "store-level isolation, and summary counts."
    ),
)
def list_invoices(
    search: Optional[str] = Query(
        default=None,
        min_length=1,
        max_length=100,
        description="Search by invoice number, customer name, mobile, or GSTIN",
    ),
    status: Optional[
        Literal["issued", "paid", "unpaid", "partial", "cancelled", "void"]
    ] = Query(default=None, description="Filter by invoice status"),
    payment_status: Optional[
        Literal["paid", "unpaid", "partial", "cancelled", "completed", "pending", "failed"]
    ] = Query(default=None, description="Filter by payment status"),
    store_id: Optional[int] = Query(default=None, gt=0, description="Filter by store ID"),
    customer_id: Optional[int] = Query(default=None, gt=0, description="Filter by customer ID"),
    invoice_number: Optional[str] = Query(
        default=None,
        min_length=1,
        max_length=50,
    ),
    customer_name: Optional[str] = Query(
        default=None,
        min_length=2,
        max_length=100,
    ),
    mobile: Optional[str] = Query(
        default=None,
        min_length=10,
        max_length=10,
        pattern=r"^\d{10}$",
    ),
    gstin: Optional[str] = Query(
        default=None,
        min_length=15,
        max_length=15,
        pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
    ),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=500, description="Items per page"),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    search = search.strip() if search else None
    invoice_number = invoice_number.strip() if invoice_number else None
    customer_name = customer_name.strip() if customer_name else None
    mobile = mobile.strip() if mobile else None
    gstin = gstin.strip().upper() if gstin else None

    if invoice_number is not None and not invoice_number:
        raise HTTPException(
            status_code=422,
            detail="invoice_number cannot be empty",
        )

    if customer_name is not None and not customer_name:
        raise HTTPException(
            status_code=422,
            detail="customer_name cannot be empty",
        )

    if customer_name is not None and len(customer_name) < 2:
        raise HTTPException(
            status_code=422,
            detail="customer_name must contain at least 2 characters",
        )

    if mobile is not None:
        if not mobile.isdigit() or len(mobile) != 10:
            raise HTTPException(
                status_code=422,
                detail="mobile must be exactly 10 digits",
            )

    if gstin is not None:
        import re

        if not re.fullmatch(
            r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
            gstin,
        ):
            raise HTTPException(
                status_code=422,
                detail="Invalid GSTIN format",
            )

    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=422,
            detail="date_from must be earlier than or equal to date_to",
        )

    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: store staff cannot query other stores' invoices",
    )

    return BillingService(db).list_invoices_with_counts(
        tenant_id=user.tenant_id,
        invoice_number=invoice_number,
        customer_name=customer_name,
        mobile=mobile,
        gstin=gstin,
        payment_status=payment_status,
        date_from=date_from,
        date_to=date_to,
        store_id=effective_store_id,
        search=search,
        status=status,
        customer_id=customer_id,
        user=user,
        page=page,
        page_size=page_size,
    )


@router.get("/{invoice_id}", response_model=InvoiceResponse)
def get_invoice(
    invoice_id: int,
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    return BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )


@router.get(
    "/{invoice_id}/pdf",
    summary="Download or Preview Tax Invoice / Bill PDF",
    description=(
        "Exports an authoritative, dynamically rendered PDF document for a sales transaction. "
        "Supports formal B2B/B2C Tax Invoice format (default, Corporate Navy Blue theme) or compact POS Bill / Receipt format "
        "(Emerald Green theme) via the `document_type` query parameter. Delivery mode can be `download` (attachment) or `preview` (inline). "
        "Requires 'invoices:read' permission."
    ),
    responses={
        200: {
            "content": {
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}, "description": "Visual document PNG preview for Swagger UI / browser"},
            },
            "description": "Rendered PDF document download or visual PNG preview for Swagger UI.",
        }
    },
)
def invoice_pdf(
    invoice_id: int,
    mode: Literal["download", "preview"] = Query(default="download"),
    document_type: Literal["invoice", "bill"] = Query(default="invoice"),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    invoice = BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )

    pdf_bytes = BillingService(db).generate_pdf(
        user.tenant_id,
        invoice_id,
        document_type=document_type,
        user=user,
    )

    filename_prefix = "bill_" if document_type == "bill" else ""
    return render_pdf_or_preview(
        pdf_content=pdf_bytes,
        filename_base=f"{filename_prefix}{invoice.invoice_number}",
        mode=mode,
    )


@router.get(
    "/{invoice_id}/public-pdf",
    summary="Signed Public Invoice PDF",
    include_in_schema=False,
)
def public_invoice_pdf(
    invoice_id: int,
    token: str = Query(..., min_length=20),
    document_type: Literal["invoice", "bill"] = Query(default="invoice"),
    db: Session = Depends(get_db),
):
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise NotFoundException("Invoice not found")
    if not verify_public_invoice_token(token, invoice.id, invoice.tenant_id):
        raise HTTPException(status_code=403, detail="Invalid or expired invoice link")

    pdf_bytes = BillingService(db).generate_pdf(
        invoice.tenant_id,
        invoice.id,
        document_type=document_type,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename={invoice.invoice_number}.pdf"},
    )


@router.get(
    "/{invoice_id}/thermal",
    summary="Export Invoice / POS Thermal Receipt Slip (80mm ESC/POS)",
    description=(
        "Generates an 80mm ESC/POS thermal receipt slip for an issued sales invoice. "
        "Supports 'preview' (visual receipt PNG image displayed directly in Swagger UI), "
        "'view' (inline browser view with auto-print dialog), "
        "'download' (raw ESC/POS text file attachment), "
        "'pdf' (80mm formatted PDF receipt download), "
        "'html' (styled HTML receipt layout), "
        "'json' (structured JSON response), or "
        "'text' (raw ESC/POS printer stream)."
    ),
    responses={
        200: {
            "model": InvoiceThermalResponse,
            "description": "Thermal receipt preview (PNG), HTML render, PDF/Text download, or JSON payload.",
            "content": {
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
                    "description": "Raw 80mm ESC/POS thermal printer text stream",
                },
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/InvoiceThermalResponse"},
                    "description": "Structured JSON receipt payload",
                },
            },
        }
    },
)
def export_invoice_thermal(
    invoice_id: int,
    mode: InvoiceThermalMode = Query(
        default=InvoiceThermalMode.preview,
        description="Thermal receipt output mode: preview (visual image in Swagger UI), view (browser preview with print), download (ESC/POS text file), pdf (80mm PDF), html (raw HTML), json (structured JSON), text (raw ESC/POS text)",
    ),
    printer_type: Literal["generic", "epson", "tvs"] = Query(
        default="generic",
        description="Target thermal printer type",
    ),
    is_reprint: bool = Query(
        default=False,
        description="Whether to include DUPLICATE/REPRINT watermark on receipt",
    ),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    return BillingService(db).export_invoice_thermal(
        user=user,
        invoice_id=invoice_id,
        mode=mode,
        printer_type=printer_type,
        is_reprint=is_reprint,
    )


@router.post(
    "/{invoice_id}/reprint",
    summary="Reprint Invoice Thermal Receipt",
    description="Reprint an invoice thermal slip with '*** DUPLICATE / REPRINT ***' header. Supports optional 'mode' query parameter (preview, view, download, pdf, html, json, text).",
)
def reprint_invoice(
    invoice_id: int,
    data: Optional[InvoiceReprintRequest] = None,
    mode: Optional[InvoiceThermalMode] = Query(
        default=None,
        description="Optional thermal output mode: preview, view, download, pdf, html, json, text. Defaults to structured JSON reprint response if omitted.",
    ),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    printer_type = data.printer_type if data and data.printer_type else "generic"
    selected_mode = mode or (data.mode if data else None)

    if selected_mode and selected_mode != InvoiceThermalMode.json:
        return BillingService(db).export_invoice_thermal(
            user=user,
            invoice_id=invoice_id,
            mode=selected_mode,
            printer_type=printer_type,
            is_reprint=True,
        )

    result = BillingService(db).reprint_invoice(
        user.tenant_id,
        invoice_id,
        printer_type=printer_type,
        user=user,
    )

    if selected_mode == InvoiceThermalMode.json:
        return BillingService(db).export_invoice_thermal(
            user=user,
            invoice_id=invoice_id,
            mode=InvoiceThermalMode.json,
            printer_type=printer_type,
            is_reprint=True,
        )

    return {
        "invoice": InvoiceResponse.model_validate(result["invoice"]),
        "print_payload": result["print_payload"],
    }


@router.post("/{invoice_id}/generate-async")
def generate_invoice_async(
    invoice_id: int,
    user: User = Depends(require_permission("invoices:create")),
    db: Session = Depends(get_db),
):
    BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )

    try:
        task = generate_invoice_pdf_task.delay(
            user.tenant_id,
            invoice_id,
        )
    except CeleryError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Invoice PDF task could not be queued: {exc}",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Invoice PDF task could not be queued: {exc}",
        )

    return {
        "message": "Invoice PDF generation queued successfully",
        "task_id": task.id,
        "invoice_id": invoice_id,
    }

@router.get(
    "/by-number/{invoice_number}",
    response_model=InvoiceResponse,
    summary="Lookup Invoice by Invoice Number",
    description="Retrieves a tax invoice directly by its official invoice number (useful for barcode scanning).",
)
def get_invoice_by_number(
    invoice_number: str,
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    return BillingService(db).get_invoice_by_number(
        user.tenant_id,
        invoice_number,
        user=user,
    )


@router.get(
    "/{invoice_id}/pdf-status",
    response_model=InvoicePdfStatusResponse,
    summary="Check Invoice PDF Readiness Status",
    description="Returns the PDF generation status and URL for an invoice.",
)
def get_invoice_pdf_status(
    invoice_id: int,
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    invoice = BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )
    pdf_url = invoice.pdf_url or f"/api/v1/invoices/{invoice.id}/pdf"
    return InvoicePdfStatusResponse(
        invoice_id=invoice.id,
        invoice_number=invoice.invoice_number,
        status="ready",
        pdf_url=pdf_url,
    )


@router.post(
    "/{invoice_id}/void",
    response_model=InvoiceResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Void or Cancel an Issued Tax Invoice",
    description="Voids an unpaid or counter-cancelled invoice, restores stock, and cancels payments.",
)
def void_invoice(
    invoice_id: int,
    payload: InvoiceVoidRequest = InvoiceVoidRequest(),
    user: User = Depends(require_permission("invoices:delete")),
    db: Session = Depends(get_db),
):
    return BillingService(db).void_invoice(
        user.tenant_id,
        invoice_id,
        reason=payload.reason,
        user=user,
    )



@router.post(
    "/{invoice_id}/whatsapp",
    summary="Send Invoice PDF Receipt via WhatsApp",
    description="Queues a background job to send this tax invoice PDF to the customer's WhatsApp number via Meta Cloud API.",
)
def send_invoice_whatsapp(
    invoice_id: int,
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    invoice = BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )
    from app.tasks.whatsapp_tasks import send_whatsapp_invoice_task
    task = send_whatsapp_invoice_task.delay(
        tenant_id=user.tenant_id,
        invoice_id=invoice.id,
    )
    return {
        "message": f"Invoice {invoice.invoice_number} WhatsApp dispatch queued",
        "task_id": task.id,
        "invoice_id": invoice.id,
    }
