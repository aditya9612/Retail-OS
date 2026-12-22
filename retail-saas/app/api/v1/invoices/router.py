from datetime import datetime
from decimal import Decimal
from typing import Optional, Literal

from celery.exceptions import CeleryError
from fastapi import APIRouter, Depends, Query, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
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
    InvoiceCustomerUpdateRequest,
    InvoicePayRequest,
    InvoicePdfStatusResponse,
    InvoiceReprintRequest,
    InvoiceThermalMode,
    InvoiceThermalResponse,
    InvoiceVoidRequest,
)
from app.schemas.printer import PrintJobRequest, PrintJobResponse
from app.schemas.order import InvoiceResponse
from app.services.billing_service import BillingService
from app.tasks.invoice_tasks import generate_invoice_pdf_task
from app.models.invoice import Invoice
from app.utils.public_links import verify_public_invoice_token


router = APIRouter(prefix="/invoices", tags=["invoices"])


@router.post(
    "",
    response_model=InvoiceResponse,
    status_code=201,
    dependencies=[Depends(require_operational_write)],
)
def create_invoice(
    payload: InvoiceCreate,
    request: Request,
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

    # Read Idempotency-Key header if not in payload
    if not payload.idempotency_key:
        idem_key = request.headers.get("Idempotency-Key") or request.headers.get("idempotency-key")
        if idem_key:
            payload.idempotency_key = idem_key

    return BillingService(db).create_invoice_from_cart(
        user.tenant_id,
        user.id,
        payload,
        user=user,
    )


def _validate_invoice_filters(
    *,
    search: Optional[str] = None,
    invoice_number: Optional[str] = None,
    customer_name: Optional[str] = None,
    mobile: Optional[str] = None,
    gstin: Optional[str] = None,
    min_amount: Optional[Decimal] = None,
    max_amount: Optional[Decimal] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    import re

    search = search.strip() if search else None
    invoice_number = invoice_number.strip() if invoice_number else None
    customer_name = customer_name.strip() if customer_name else None
    mobile = mobile.strip() if mobile else None
    gstin = gstin.strip().upper() if gstin else None

    if invoice_number is not None and not invoice_number:
        raise HTTPException(status_code=422, detail="invoice_number cannot be empty")
    if customer_name is not None and not customer_name:
        raise HTTPException(status_code=422, detail="customer_name cannot be empty")
    if customer_name is not None and len(customer_name) < 2:
        raise HTTPException(status_code=422, detail="customer_name must contain at least 2 characters")
    if mobile is not None:
        clean_digits = mobile.lstrip("+")
        if not clean_digits.isdigit() or len(clean_digits) < 2:
            raise HTTPException(status_code=422, detail="mobile must contain at least 2 digits")
    if min_amount is not None and max_amount is not None and min_amount > max_amount:
        raise HTTPException(status_code=422, detail="min_amount must be less than or equal to max_amount")
    if gstin is not None and not re.fullmatch(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$", gstin):
        raise HTTPException(status_code=422, detail="Invalid GSTIN format")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must be earlier than or equal to date_to")

    return search, invoice_number, customer_name, mobile, gstin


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
        Literal["issued", "paid", "unpaid", "partial", "cancelled", "void", "refunded", "partially_refunded"]
    ] = Query(default=None, description="Filter by invoice status"),
    payment_status: Optional[
        Literal["paid", "unpaid", "partial", "cancelled", "completed", "pending", "failed"]
    ] = Query(default=None, description="Filter by payment status"),
    store_id: Optional[int] = Query(default=None, gt=0, description="Filter by store ID"),
    customer_id: Optional[int] = Query(default=None, gt=0, description="Filter by customer ID"),
    order_id: Optional[int] = Query(default=None, gt=0, description="Filter by order ID"),
    is_b2b: Optional[bool] = Query(default=None, description="Filter B2B (true) or B2C (false) invoices"),
    order_type: Optional[Literal["pos", "ecommerce", "online"]] = Query(
        default=None, description="Filter by originating order type (pos, ecommerce, online)"
    ),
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
        min_length=2,
        max_length=15,
        pattern=r"^\+?\d{2,15}$",
        description="Filter by full or partial customer mobile number",
    ),
    gstin: Optional[str] = Query(
        default=None,
        min_length=15,
        max_length=15,
        pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
    ),
    min_amount: Optional[Decimal] = Query(default=None, ge=0, description="Minimum invoice total amount"),
    max_amount: Optional[Decimal] = Query(default=None, ge=0, description="Maximum invoice total amount"),
    sort_by: Literal["created_at", "total_amount", "invoice_number"] = Query(default="created_at", description="Sort field"),
    sort_order: Literal["asc", "desc"] = Query(default="desc", description="Sort direction"),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=500, description="Items per page"),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    search, invoice_number, customer_name, mobile, gstin = _validate_invoice_filters(
        search=search,
        invoice_number=invoice_number,
        customer_name=customer_name,
        mobile=mobile,
        gstin=gstin,
        min_amount=min_amount,
        max_amount=max_amount,
        date_from=date_from,
        date_to=date_to,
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
        order_id=order_id,
        is_b2b=is_b2b,
        order_type=order_type,
        min_amount=min_amount,
        max_amount=max_amount,
        sort_by=sort_by,
        sort_order=sort_order,
        user=user,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/export",
    summary="Export Invoices / GST Register to Excel, CSV or PDF (ZIP)",
    description="Exports filtered invoices as Excel (.xlsx), CSV, or a ZIP of per-invoice PDF tax invoices.",
)
def export_invoices(
    format: Literal["excel", "csv", "pdf"] = Query(default="excel", description="Export format: excel, csv or pdf (ZIP of invoice PDFs)"),
    search: Optional[str] = Query(default=None, min_length=1, max_length=100),
    status: Optional[
        Literal["issued", "paid", "unpaid", "partial", "cancelled", "void", "refunded", "partially_refunded"]
    ] = Query(default=None),
    payment_status: Optional[
        Literal["paid", "unpaid", "partial", "cancelled", "completed", "pending", "failed"]
    ] = Query(default=None),
    store_id: Optional[int] = Query(default=None, gt=0),
    customer_id: Optional[int] = Query(default=None, gt=0),
    order_id: Optional[int] = Query(default=None, gt=0),
    is_b2b: Optional[bool] = Query(default=None),
    order_type: Optional[Literal["pos", "ecommerce", "online"]] = Query(default=None),
    invoice_number: Optional[str] = Query(default=None, min_length=1, max_length=50),
    customer_name: Optional[str] = Query(default=None, min_length=2, max_length=100),
    mobile: Optional[str] = Query(default=None, min_length=2, max_length=15, pattern=r"^\+?\d{2,15}$"),
    gstin: Optional[str] = Query(
        default=None,
        min_length=15,
        max_length=15,
        pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
    ),
    min_amount: Optional[Decimal] = Query(default=None, ge=0),
    max_amount: Optional[Decimal] = Query(default=None, ge=0),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    search, invoice_number, customer_name, mobile, gstin = _validate_invoice_filters(
        search=search,
        invoice_number=invoice_number,
        customer_name=customer_name,
        mobile=mobile,
        gstin=gstin,
        min_amount=min_amount,
        max_amount=max_amount,
        date_from=date_from,
        date_to=date_to,
    )

    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: store staff cannot export other stores' invoices",
    )
    buf, media_type, filename = BillingService(db).export_invoices(
        tenant_id=user.tenant_id,
        format=format,
        store_id=effective_store_id,
        status=status,
        payment_status=payment_status,
        customer_id=customer_id,
        order_id=order_id,
        is_b2b=is_b2b,
        order_type=order_type,
        invoice_number=invoice_number,
        customer_name=customer_name,
        mobile=mobile,
        gstin=gstin,
        search=search,
        min_amount=min_amount,
        max_amount=max_amount,
        date_from=date_from,
        date_to=date_to,
        user=user,
    )
    return StreamingResponse(
        buf,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )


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
    request: Request,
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

    base_url = str(request.base_url).rstrip("/") if request is not None else None
    pdf_bytes = BillingService(db).generate_pdf(
        user.tenant_id,
        invoice_id,
        document_type=document_type,
        user=user,
        base_url=base_url,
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
    request: Request,
    token: str = Query(..., min_length=20),
    document_type: Literal["invoice", "bill"] = Query(default="invoice"),
    db: Session = Depends(get_db),
):
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise NotFoundException("Invoice not found")
    if not verify_public_invoice_token(token, invoice.id, invoice.tenant_id):
        raise HTTPException(status_code=403, detail="Invalid or expired invoice link")

    base_url = str(request.base_url).rstrip("/") if request is not None else None
    pdf_bytes = BillingService(db).generate_pdf(
        invoice.tenant_id,
        invoice.id,
        document_type=document_type,
        system_context=True,
        base_url=base_url,
    )
    prefix = "bill_" if document_type == "bill" else ""
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename={prefix}{invoice.invoice_number}.pdf",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/{invoice_id}/thermal",
    summary="Export Invoice / POS Thermal Receipt Slip (80mm / 58mm Universal)",
    description=(
        "Generates a universal thermal receipt slip compatible with all 80mm & 58mm thermal and standard printers. "
        "Supports 5 output modes: 'preview' (visual receipt PNG image), 'view' (inline browser view with auto-print), "
        "'pdf' (80mm/58mm roll PDF download), 'escpos' (universal 1-bit raster ESC/POS binary for all thermal printers), "
        "and 'json' (structured JSON payload with HTML, text & ready-to-print ESC/POS streams)."
    ),
    responses={
        200: {
            "model": InvoiceThermalResponse,
            "description": "Thermal receipt preview (PNG), auto-print HTML view, roll PDF, universal ESC/POS binary, or JSON payload.",
            "content": {
                "image/png": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "Visual thermal receipt PNG rendered directly in Swagger UI",
                },
                "text/html": {
                    "schema": {"type": "string"},
                    "description": "Styled thermal receipt HTML with browser auto-print dialog",
                },
                "application/pdf": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "80mm / 58mm thermal receipt PDF document",
                },
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "Universal GS v 0 raster ESC/POS binary stream for all thermal printers",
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
    request: Request,
    mode: InvoiceThermalMode = Query(
        default=InvoiceThermalMode.preview,
        description="Thermal receipt output mode: preview, view, pdf, escpos, json",
    ),
    paper_width: Optional[Literal["80mm", "58mm"]] = Query(
        default=None,
        description="Roll paper width ('80mm' default or '58mm' compact). Overrides store DocumentTemplate if provided.",
    ),
    is_reprint: bool = Query(
        default=False,
        description="Whether to include DUPLICATE/REPRINT watermark on receipt",
    ),
    open_cash_drawer: bool = Query(
        default=False,
        description="Send ESC/POS cash drawer kick pulse in escpos / json output",
    ),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    base_url = str(request.base_url).rstrip("/") if request is not None else None
    return BillingService(db).export_invoice_thermal(
        user=user,
        invoice_id=invoice_id,
        mode=mode,
        printer_type="generic",
        is_reprint=is_reprint,
        base_url=base_url,
        paper_width=paper_width,
        open_cash_drawer=open_cash_drawer,
        raster=True,
    )


@router.post(
    "/{invoice_id}/reprint",
    summary="Reprint Invoice Thermal Receipt",
    description="Reprint an invoice thermal slip with '*** DUPLICATE / REPRINT ***' header. Supports optional 'mode' query parameter (preview, view, pdf, escpos, json).",
)
def reprint_invoice(
    invoice_id: int,
    request: Request,
    data: Optional[InvoiceReprintRequest] = None,
    mode: Optional[InvoiceThermalMode] = Query(
        default=None,
        description="Optional thermal output mode: preview, view, pdf, escpos, json. Defaults to structured JSON reprint response if omitted.",
    ),
    paper_width: Optional[Literal["80mm", "58mm"]] = Query(
        default=None,
        description="Optional roll paper width override ('80mm' or '58mm')",
    ),
    open_cash_drawer: bool = Query(
        default=False,
        description="Send ESC/POS cash drawer kick pulse",
    ),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    printer_type = data.printer_type if data and data.printer_type else "generic"
    selected_mode = mode or (data.mode if data else None)
    eff_paper_width = paper_width or (data.paper_width if data else None)
    eff_drawer = open_cash_drawer or (data.open_cash_drawer if data else False)
    base_url = str(request.base_url).rstrip("/") if request is not None else None

    if selected_mode:
        return BillingService(db).export_invoice_thermal(
            user=user,
            invoice_id=invoice_id,
            mode=selected_mode,
            printer_type=printer_type,
            is_reprint=True,
            base_url=base_url,
            paper_width=eff_paper_width,
            open_cash_drawer=eff_drawer,
            raster=True,
        )

    result = BillingService(db).reprint_invoice(
        user.tenant_id,
        invoice_id,
        printer_type=printer_type,
        user=user,
        paper_width=eff_paper_width,
        open_cash_drawer=eff_drawer,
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
    "/{invoice_id}/pdf-status",
    response_model=InvoicePdfStatusResponse,
    summary="Check Invoice PDF Readiness Status",
    description="Returns the PDF generation status and URL for an invoice (optionally checks Celery task status if task_id is passed).",
)
def get_invoice_pdf_status(
    invoice_id: int,
    task_id: Optional[str] = Query(default=None, description="Optional async Celery task ID from /generate-async"),
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    invoice = BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )
    pdf_url = invoice.pdf_url or f"/api/v1/invoices/{invoice.id}/pdf"
    status_val = "ready"
    if task_id:
        try:
            from celery.result import AsyncResult
            state = str(AsyncResult(task_id).state or "").upper()
            if state in {"PENDING", "RECEIVED", "STARTED", "RETRY"}:
                status_val = "pending"
            elif state == "FAILURE":
                status_val = "failed"
        except Exception:
            pass
    return InvoicePdfStatusResponse(
        invoice_id=invoice.id,
        invoice_number=invoice.invoice_number,
        status=status_val,
        pdf_url=pdf_url,
    )


@router.post(
    "/{invoice_id}/pay",
    response_model=InvoiceResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Collect Payment Against Unpaid / Partial Invoice",
    description="Records payment(s) directly against an unpaid or partially paid invoice and syncs invoice/order statuses.",
)
def collect_invoice_payment(
    invoice_id: int,
    payload: InvoicePayRequest,
    user: User = Depends(require_permission("payments:create", "billing:create")),
    db: Session = Depends(get_db),
):
    return BillingService(db).pay_invoice(
        user.tenant_id,
        user.id,
        invoice_id,
        payload,
        user=user,
    )


@router.patch(
    "/{invoice_id}/customer",
    response_model=InvoiceResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Attach or Update Customer on Invoice",
    description="Attaches, replaces, or detaches a customer on an existing invoice and updates B2B classification.",
)
def update_invoice_customer(
    invoice_id: int,
    payload: InvoiceCustomerUpdateRequest,
    user: User = Depends(require_permission("invoices:create", "invoices:update")),
    db: Session = Depends(get_db),
):
    return BillingService(db).update_invoice_customer(
        user.tenant_id,
        user.id,
        invoice_id,
        customer_id=payload.customer_id,
        user=user,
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
    "/{invoice_id}/print",
    response_model=PrintJobResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Print Invoice or Receipt",
    description="Prints the invoice or receipt using the user's default thermal printer. Supports single-click printing with configured USB/Bluetooth printer.",
)
def print_invoice(
    invoice_id: int,
    payload: Optional[PrintJobRequest] = None,
    user: User = Depends(require_permission("invoices:print", "printer:print")),
    db: Session = Depends(get_db),
):
    from app.services.printer_service import PrinterService
    
    printer_service = PrinterService(db)
    
    # Determine print type - default to receipt for thermal printers
    doc_type = "receipt"
    if payload and payload.document_type:
        doc_type = payload.document_type
    
    print_data = PrintJobRequest(
        document_type=doc_type,
        document_id=invoice_id,
        copies=payload.copies if payload else 1,
        printer_id=payload.printer_id if payload else None,
    )
    
    return printer_service.print_document(user.tenant_id, user.id, print_data)

