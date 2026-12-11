from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session, selectinload

from app.core.database import get_db
from app.core.exceptions import AppException, ForbiddenException, NotFoundException
from app.core.pdf_utils import render_pdf_or_preview
from app.core.security import get_current_user, require_roles
from app.models.user import User
from app.schemas.saas_invoice import (
    SaaSInvoiceListResponse,
    SaaSInvoiceResponse,
)
from app.schemas.saas_plan import SaaSPlanResponse
from app.schemas.saas_subscription import (
    SaaSPlanChangeCancelResponse,
    SaaSPlanChangeRequest,
    SaaSPlanChangeResponse,
    SaaSSubscriptionActivateResponse,
    SaaSSubscriptionCancelRequest,
    SaaSSubscriptionResponse,
)
from app.schemas.saas_upi import (
    SaaSUPIInitiateRequest,
    SaaSUPITransactionListResponse,
    UPICheckoutPreviewResponse,
    UPIInitiateResponse,
    UPIQRCodeResponse,
    UPISubmitRequest,
    UPITransactionResponse,
)
from app.services.saas_invoice_service import SaaSInvoiceService
from app.services.saas_subscription_service import SaaSSubscriptionService
from app.services.saas_upi_service import SaaSUPIService


router = APIRouter(
    prefix="/saas-billing",
    tags=["SaaS Billing"],
)


@router.get(
    "/history",
    response_model=SaaSInvoiceListResponse,
    summary="Get Tenant Billing History",
)
def get_billing_history(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    status: Optional[str] = Query(None, description="Filter by invoice status: unpaid, paid, void, cancelled"),
    from_date: Optional[datetime] = Query(None, description="Filter invoices created on or after date"),
    to_date: Optional[datetime] = Query(None, description="Filter invoices created on or before date"),
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Retrieves paginated SaaS invoice billing history for the authenticated tenant.
    Enforces strict tenant isolation, deterministic ordering, and optional status/date range filtering.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    return SaaSInvoiceService(db).list_billing_history(
        tenant_id=current_user.tenant_id,
        page=page,
        page_size=page_size,
        status=status,
        from_date=from_date,
        to_date=to_date,
    )


@router.get(
    "/invoices/{invoice_id}",
    response_model=SaaSInvoiceResponse,
    summary="Get Tenant Invoice Detail",
)
def get_invoice_detail(
    invoice_id: int,
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Retrieves details of a specific SaaS invoice for the authenticated tenant.
    Returns 404 if the invoice does not exist or belongs to another tenant.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    return SaaSInvoiceService(db).get_invoice(
        tenant_id=current_user.tenant_id,
        invoice_id=invoice_id,
    )


@router.get(
    "/invoices/{invoice_id}/pdf",
    summary="Download or Preview SaaS Invoice PDF",
    description="Generates or downloads standard GST Tax Invoice PDF for tenant SaaS subscription billing.",
)
def get_saas_invoice_pdf(
    invoice_id: int,
    mode: Literal["download", "preview"] = Query(default="download"),
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Generates and returns standard GST Tax Invoice PDF for the specified SaaS invoice.
    Supports mode='download' (file attachment) or mode='preview' (inline high-res PNG preview).
    Enforces strict tenant isolation.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    pdf_bytes, invoice = SaaSInvoiceService(db).generate_invoice_pdf(
        tenant_id=current_user.tenant_id,
        invoice_id=invoice_id,
    )
    return render_pdf_or_preview(
        pdf_content=pdf_bytes,
        filename_base=f"saas_invoice_{invoice.invoice_number}",
        mode=mode,
    )


@router.get(
    "/upi/checkout-preview",
    response_model=UPICheckoutPreviewResponse,
    summary="Get SaaS UPI Checkout Preview",
)
def get_checkout_preview(
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Returns payable invoice and subscription details for UPI checkout.
    Enforces tenant isolation.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    return SaaSUPIService(db).get_checkout_preview(
        tenant_id=current_user.tenant_id
    )


@router.post(
    "/upi/initiate",
    response_model=UPIInitiateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Initiate SaaS UPI Checkout",
)
def initiate_checkout(
    payload: Optional[SaaSUPIInitiateRequest] = None,
    invoice_id: Optional[int] = Query(None, description="Invoice ID to pay (query param for backward compatibility)"),
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Creates or reuses a pending UPI transaction for the given invoice.
    Enforces tenant isolation, idempotency window, and amount integrity.
    Supports either JSON body `{"invoice_id": 123}` or query parameter `?invoice_id=123`.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    target_invoice_id = None
    if payload and payload.invoice_id is not None:
        target_invoice_id = payload.invoice_id
    elif invoice_id is not None:
        target_invoice_id = invoice_id

    if not target_invoice_id:
        raise AppException("invoice_id is required in JSON body or query parameter")

    return SaaSUPIService(db).initiate_checkout(
        tenant_id=current_user.tenant_id,
        invoice_id=target_invoice_id,
    )


@router.get(
    "/upi/qr-code",
    response_model=UPIQRCodeResponse,
    summary="Get UPI QR Code for Transaction",
)
def get_qr_code(
    reference: str = Query(..., description="UPI transaction reference"),
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Returns UPI deep-link payload and base64 QR PNG image.
    Enforces tenant isolation.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    return SaaSUPIService(db).get_qr_code(
        tenant_id=current_user.tenant_id,
        reference=reference,
    )


@router.get(
    "/upi/qr-image",
    summary="Get UPI QR Code PNG Image",
    responses={
        200: {
            "content": {"image/png": {}},
            "description": "Returns raw PNG QR code image.",
        }
    },
)
def get_qr_image(
    reference: str = Query(..., description="UPI transaction reference"),
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Returns raw PNG QR code image.
    Enforces tenant isolation.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    image_bytes = SaaSUPIService(db).get_qr_image(
        tenant_id=current_user.tenant_id,
        reference=reference,
    )
    return Response(content=image_bytes, media_type="image/png")


@router.post(
    "/upi/submit",
    response_model=UPITransactionResponse,
    status_code=status.HTTP_200_OK,
    summary="Submit UTR for UPI Transaction",
)
def submit_utr(
    data: UPISubmitRequest,
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Transitions a pending UPI transaction to submitted state upon UTR entry.
    Enforces duplicate UTR check and tenant isolation.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    return SaaSUPIService(db).submit_utr(
        tenant_id=current_user.tenant_id,
        reference=data.reference,
        utr=data.utr,
        payer_vpa=data.payer_vpa,
        proof_image_url=data.proof_image_url,
    )


@router.get(
    "/upi/transactions",
    response_model=SaaSUPITransactionListResponse,
    summary="List Tenant UPI Transactions",
)
def list_tenant_upi_transactions(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    status: Optional[str] = Query(
        None,
        description="Filter by UPI transaction status: pending, submitted, verified, rejected",
    ),
    invoice_id: Optional[int] = Query(None, gt=0, description="Filter by SaaS invoice ID"),
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Retrieves paginated UPI payment attempts for the authenticated tenant,
    including rejection reasons and verification timestamps.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    return SaaSUPIService(db).list_transactions_tenant(
        tenant_id=current_user.tenant_id,
        page=page,
        page_size=page_size,
        status=status,
        invoice_id=invoice_id,
    )


@router.get(
    "/upi/transactions/{reference}",
    response_model=UPITransactionResponse,
    summary="Get UPI Transaction Status",
)
def get_transaction_status(
    reference: str,
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Retrieves the status of a specific UPI transaction for the authenticated tenant.
    Enforces tenant isolation (404 for cross-tenant access).
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    return SaaSUPIService(db).get_transaction(
        tenant_id=current_user.tenant_id,
        reference=reference,
    )


@router.post(
    "/subscription/cancel",
    response_model=SaaSSubscriptionResponse,
    summary="Cancel Tenant Subscription",
)
def cancel_subscription(
    data: SaaSSubscriptionCancelRequest = SaaSSubscriptionCancelRequest(),
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Schedules cancellation for the authenticated tenant's current subscription.
    - Tenant isolation: tenant_id is derived strictly from current_user.tenant_id.
    - Sets cancel_at_period_end = True and cancelled_at = current timestamp.
    - Subscription and tenant projection remain active until current_period_end.
    - Terminal states (cancelled, expired) cannot be cancelled.
    - Cancellation is idempotent.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    svc = SaaSSubscriptionService(db)
    sub = svc.cancel_subscription(
        tenant_id=current_user.tenant_id,
        cancel_at_period_end=data.cancel_at_period_end,
        reason=data.reason,
    )
    db.commit()
    db.refresh(sub)
    return sub


@router.post(
    "/subscription/resume",
    response_model=SaaSSubscriptionResponse,
    summary="Resume Cancelled Tenant Subscription",
)
def resume_subscription(
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Clears a scheduled period-end cancellation so the tenant subscription
    continues renewing normally.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    svc = SaaSSubscriptionService(db)
    sub = svc.resume_subscription(tenant_id=current_user.tenant_id)
    db.commit()
    db.refresh(sub)
    return sub


@router.post(
    "/subscription/activate",
    response_model=SaaSSubscriptionActivateResponse,
    summary="Activate / Pay Current Trial Plan Early",
)
def activate_current_subscription(
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Generates (or reuses) a trial_conversion invoice so a trialing or past_due
    tenant can pay for their current plan immediately via UPI checkout.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    result = SaaSSubscriptionService(db).request_trial_activation(
        tenant_id=current_user.tenant_id
    )
    db.commit()
    return result


@router.get(
    "/subscription",
    response_model=SaaSSubscriptionResponse,
    summary="Get Tenant Active Subscription",
)
def get_subscription(
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Retrieves authoritative current subscription details for the authenticated tenant.
    Enforces strict tenant isolation.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    sub = SaaSSubscriptionService(db).get_current_subscription(
        tenant_id=current_user.tenant_id
    )
    if not sub:
        raise NotFoundException("No active subscription found for tenant")

    return sub


@router.get(
    "/plans",
    response_model=list[SaaSPlanResponse],
    summary="List Active SaaS Plans",
)
def list_active_plans(
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Lists available active SaaS plans from catalog for tenant upgrade/downgrade selection.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    from app.models.saas_billing import SaaSPlan
    plans = (
        db.query(SaaSPlan)
        .options(selectinload(SaaSPlan.entitlements))
        .filter(SaaSPlan.is_active.is_(True))
        .order_by(SaaSPlan.price.asc(), SaaSPlan.id.asc())
        .all()
    )
    return plans


@router.post(
    "/subscription/change",
    response_model=SaaSPlanChangeResponse,
    summary="Request Plan Upgrade or Downgrade",
)
def change_subscription_plan(
    data: SaaSPlanChangeRequest,
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Requests a SaaS plan upgrade or downgrade for the authenticated tenant.
    - Upgrades (U1=B, U2=A, U3=B): Creates/reuses unpaid upgrade invoice; plan activates after payment verification.
    - Downgrades (D1=B, D2=B): Schedules plan downgrade at current period end; preserves existing resources.
    - Same plan (S1=A): Rejects with HTTP 400 client error.
    - Concurrency: Serialized via pessimistic tenant row locking.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    svc = SaaSSubscriptionService(db)
    result = svc.change_plan(
        tenant_id=current_user.tenant_id,
        target_plan_id=data.target_plan_id,
    )
    db.commit()
    return result


@router.post(
    "/subscription/cancel-change",
    response_model=SaaSPlanChangeCancelResponse,
    summary="Cancel Pending or Scheduled Plan Change",
)
def cancel_subscription_plan_change(
    current_user: User = Depends(require_roles("owner", "admin")),
    db: Session = Depends(get_db),
):
    """
    Cancels a pending upgrade or scheduled downgrade for the authenticated tenant.
    - Pending upgrade: Clears pending_plan_id and marks unpaid upgrade invoice cancelled.
    - Scheduled downgrade: Clears scheduled_plan_id, retaining current plan.
    """
    if not current_user.tenant_id:
        raise ForbiddenException("User is not associated with any tenant")

    svc = SaaSSubscriptionService(db)
    result = svc.cancel_pending_change(tenant_id=current_user.tenant_id)
    db.commit()
    return result


