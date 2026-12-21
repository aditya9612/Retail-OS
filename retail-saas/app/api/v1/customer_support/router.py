from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app.api.v1.customer_support.widget_ui import get_customer_support_widget_html
from app.core.database import get_db
from app.core.exceptions import AppException, NotFoundException
from app.core.pdf_utils import render_pdf_or_preview
from app.core import redis_client
from app.models.invoice import Invoice
from app.schemas.customer_support import (
    CustomerInvoiceDownloadResponse,
    CustomerOrderTrackResponse,
    CustomerReturnInitiateRequest,
    CustomerReturnResponse,
    CustomerSupportQueryRequest,
    CustomerSupportQueryResponse,
    StoreFAQResponse,
    SupportStoreListResponse,
    WidgetConfigResponse,
)
from app.services.billing_service import BillingService
from app.services.customer_support_service import CustomerSupportService

router = APIRouter(prefix="/support", tags=["Customer Support AI Bot"])


def _resolve_public_base_url(request: Optional[Request]) -> str:
    """Resolve external scheme and host cleanly across direct connections and reverse proxies."""
    if not request:
        return ""
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    scheme = forwarded_proto or request.url.scheme or "http"
    host = forwarded_host or request.headers.get("host") or request.url.netloc
    if host:
        return f"{scheme}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _rate_limit_support(
    request: Optional[Request],
    scope: str,
    max_requests: int = 60,
    window_seconds: int = 60,
) -> None:
    if not request:
        return
    forwarded_for = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    client_ip = forwarded_for or (request.client.host if request.client else "unknown")
    key = f"rl:support:{scope}:{client_ip}"
    try:
        r = redis_client.get_redis()
        current = r.get(key)
        if current is None:
            r.setex(key, window_seconds, "1")
            return
        count = int(current)
        if count >= max_requests:
            raise AppException(
                "Too many support requests from this IP. Please wait a minute and try again.",
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        r.incr(key)
    except AppException:
        raise
    except Exception:
        # Fail open if Redis is temporarily unavailable
        return


@router.get(
    "/stores",
    response_model=SupportStoreListResponse,
    summary="List active stores for customer support widget",
    description="Returns paginated active retail branches from the database, prioritizing the customer's assigned or ordered store when phone is supplied.",
)
def list_support_stores(
    tenant_id: Optional[int] = Query(default=None, gt=0, description="Filter by tenant organization ID"),
    phone: Optional[str] = Query(default=None, min_length=10, max_length=25, description="Optional customer phone to prioritize their assigned/ordered store"),
    page: int = Query(default=1, ge=1, description="Page number"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
    db: Session = Depends(get_db),
):
    return CustomerSupportService(db=db, tenant_id=tenant_id).list_public_stores(
        tenant_id=tenant_id,
        customer_phone=phone,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/chat",
    response_model=CustomerSupportQueryResponse,
    summary="24/7 AI Customer Support Chat Query",
    description=(
        "Processes customer support inquiries in Marathi, Hindi, or English with session continuity. "
        "Verifies registered customer phone before revealing order status, invoice PDFs, or return details."
    ),
)
def customer_support_chat(
    payload: CustomerSupportQueryRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    _rate_limit_support(request, "chat", max_requests=60)
    service = CustomerSupportService(
        db=db,
        tenant_id=payload.tenant_id,
        store_id=payload.store_id,
    )
    return service.process_query(
        query=payload.query,
        customer_phone=payload.customer_phone,
        order_number=payload.order_number,
        language=payload.language,
        session_id=payload.session_id,
        base_url=_resolve_public_base_url(request),
    )


@router.get(
    "/track-order/{order_number}",
    response_model=CustomerOrderTrackResponse,
    summary="Direct Customer Live Order Tracking",
    description=(
        "Tracks an order's fulfillment state, timeline, delivery partner, tracking number, and items. "
        "Requires the registered customer phone number for ownership verification."
    ),
)
def track_order_direct(
    order_number: str,
    request: Request,
    phone: str = Query(..., min_length=10, max_length=25, description="Registered customer phone number for verification"),
    order_id: Optional[int] = Query(default=None, gt=0, description="Optional numeric order ID"),
    tenant_id: Optional[int] = Query(default=None, gt=0, description="Optional tenant organization ID"),
    lang: Literal["mr", "hi", "en"] = Query(default="mr", description="Status message language"),
    db: Session = Depends(get_db),
):
    _rate_limit_support(request, "track", max_requests=30)
    service = CustomerSupportService(db=db, tenant_id=tenant_id)
    return service.track_order(
        order_number=order_number,
        order_id=order_id,
        customer_phone=phone,
        base_url=_resolve_public_base_url(request),
        lang=lang,
    )


@router.get(
    "/invoice/{order_or_invoice_number}",
    response_model=CustomerInvoiceDownloadResponse,
    summary="Lookup and Download Customer Tax Invoice",
    description=(
        "Finds issued sales invoice by exact invoice or order number after phone verification and generates "
        "a short-lived signed public PDF preview/download link."
    ),
)
def get_invoice_direct(
    order_or_invoice_number: str,
    request: Request,
    phone: str = Query(..., min_length=10, max_length=25, description="Registered customer phone number for verification"),
    order_id: Optional[int] = Query(default=None, gt=0, description="Optional numeric order ID"),
    tenant_id: Optional[int] = Query(default=None, gt=0, description="Optional tenant organization ID"),
    db: Session = Depends(get_db),
):
    _rate_limit_support(request, "invoice", max_requests=30)
    service = CustomerSupportService(db=db, tenant_id=tenant_id)
    return service.get_invoice_download(
        order_or_invoice=order_or_invoice_number,
        order_id=order_id,
        customer_phone=phone,
        base_url=_resolve_public_base_url(request),
    )


@router.get(
    "/invoices/{invoice_id}/pdf",
    summary="Download Customer Tax Invoice PDF via Signed Token",
    description=(
        "Public self-service tax invoice PDF download endpoint secured by a short-lived signed token "
        "returned from `/api/v1/support/invoice/{order_or_invoice_number}`, `/track-order`, or `/chat`."
    ),
    responses={
        200: {
            "content": {
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}},
            },
            "description": "Rendered customer tax invoice PDF or PNG preview.",
        }
    },
)
def download_support_invoice_pdf(
    invoice_id: int,
    token: str = Query(..., description="Short-lived signed PDF access token"),
    mode: Literal["download", "preview"] = Query(default="download"),
    document_type: Literal["invoice", "bill"] = Query(default="invoice"),
    db: Session = Depends(get_db),
):
    tenant_id, verified_invoice_id = CustomerSupportService.verify_invoice_pdf_token(
        token=token,
        invoice_id=invoice_id,
    )
    invoice = (
        db.query(Invoice)
        .filter(Invoice.id == verified_invoice_id, Invoice.tenant_id == tenant_id)
        .first()
    )
    if not invoice:
        raise NotFoundException(f"Invoice #{invoice_id} not found.")

    pdf_bytes = BillingService(db).generate_pdf(
        tenant_id=tenant_id,
        invoice_id=invoice.id,
        document_type=document_type,
        system_context=True,
    )
    prefix = "bill_" if document_type == "bill" else ""
    return render_pdf_or_preview(
        pdf_content=pdf_bytes,
        filename_base=f"{prefix}{invoice.invoice_number}",
        mode=mode,
    )


@router.post(
    "/returns/initiate",
    response_model=CustomerReturnResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Customer Self-Service Order Return Request",
    description=(
        "Validates order delivery status, customer phone ownership, remaining item quantities, "
        "and the 14-day return window before creating an official OrderReturn request."
    ),
)
def initiate_return_direct(
    payload: CustomerReturnInitiateRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    _rate_limit_support(request, "returns", max_requests=15)
    service = CustomerSupportService(db=db, tenant_id=payload.tenant_id)
    return service.initiate_customer_return(
        order_number=payload.order_number,
        customer_phone=payload.customer_phone,
        reason=payload.reason,
        items=payload.items,
        remarks=payload.remarks,
        refund_preference=payload.refund_preference,
        upi_id=payload.upi_id,
    )


@router.get(
    "/faq",
    response_model=StoreFAQResponse,
    summary="Store Support FAQ & Operating Information",
    description=(
        "Returns live database store timings, address, manager contact, delivery zones, payment modes, "
        "and return policy for the selected store or the customer's assigned/ordered store."
    ),
)
def store_faq(
    tenant_id: Optional[int] = Query(default=None, gt=0, description="Optional tenant organization ID"),
    store_id: Optional[int] = Query(default=None, gt=0, description="Optional store location ID"),
    phone: Optional[str] = Query(default=None, min_length=10, max_length=25, description="Optional customer phone to resolve their assigned/ordered store from DB"),
    lang: Literal["mr", "hi", "en"] = Query(default="mr", description="Response language: mr, hi, or en"),
    db: Session = Depends(get_db),
):
    service = CustomerSupportService(db=db, tenant_id=tenant_id, store_id=store_id)
    return service.get_store_faq(lang=lang, customer_phone=phone)


@router.get(
    "/widget",
    summary="Interactive 24/7 AI Customer Support Chat Widget",
    description=(
        "Serves the interactive HTML Web Chat Widget (`mode=html`), or returns direct `widget_url` & "
        "`iframe_embed_code` (`mode=json`).\n\n"
        "👉 **Open in Browser:** [🔗 Open Chat Widget](/api/v1/support/widget)"
    ),
    responses={
        200: {
            "model": WidgetConfigResponse,
            "content": {
                "text/html": {"schema": {"type": "string"}},
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/WidgetConfigResponse"},
                    "example": {
                        "status": "active",
                        "title": "Retail-OS 24/7 AI Customer Support & Returns Bot",
                        "widget_url": "/api/v1/support/widget",
                        "iframe_embed_code": '<iframe src="/api/v1/support/widget" style="width:420px;height:620px;"></iframe>',
                    },
                },
            },
            "description": "Interactive HTML Web Widget or JSON embed configuration.",
        }
    },
)
def support_widget_page(
    request: Request,
    mode: Literal["html", "json"] = Query(
        default="html",
        description="Delivery mode: 'html' for interactive web chat widget or 'json' for widget URL & iframe embed code",
    ),
):
    if mode == "json":
        base_url = _resolve_public_base_url(request)
        widget_url = f"{base_url}/api/v1/support/widget"
        return JSONResponse(
            content=WidgetConfigResponse(
                status="active",
                title="Retail-OS 24/7 AI Customer Support & Returns Bot",
                widget_url=widget_url,
                iframe_embed_code=(
                    f'<iframe src="{widget_url}" '
                    'style="position:fixed;bottom:20px;right:20px;width:420px;height:620px;border:none;'
                    'border-radius:16px;box-shadow:0 12px 30px rgba(0,0,0,0.35);z-index:99999;" '
                    'allow="microphone; speech-synthesis" title="Retail-OS 24/7 AI Support"></iframe>'
                ),
            ).model_dump()
        )
    return HTMLResponse(
        content=get_customer_support_widget_html(),
        headers={"Cache-Control": "no-store"},
    )
