from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    get_current_user,
    has_permission,
    is_tenant_wide_authorized,
    require_operational_write,
    require_permission,
    resolve_authorized_store_id,
    security_scheme,
)
from app.services.cart_service import CartService
from app.core.exceptions import ForbiddenException
from app.models.user import User
from app.schemas.common import ListWithCountsResponse
from app.schemas.order import PaymentResponse
from app.schemas.payment import (
    PaymentCounts,
    PaymentCreate,
    PaymentGatewayCreate,
    PaymentGatewayResponse,
    PaymentGatewayUpdate,
    PaymentSplitCreate,
    PaymentSplitResponse,
    PaymentStatusValue,
    PaymentVerify,
    SettlementCreate,
    SettlementResponse,
    PaymentWebhookLogCreate,
    PaymentWebhookLogResponse,
    PaymentWebhookRequest,
    PaymentMethodValue,
    RazorpayOrderCreate,
    RazorpayOrderResponse,
    RazorpayPaymentVerify,
    RazorpayPaymentVerifyResponse,
)
from app.services.payment_service import PaymentService
from app.services.razorpay_service import RazorpayService


router = APIRouter(
    prefix="/payments",
    tags=["payments"],
)


def get_payment_service(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> PaymentService:
    return PaymentService(db, user.tenant_id)


def get_razorpay_service(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RazorpayService:
    return RazorpayService(db, user.tenant_id)


@router.post("", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_operational_write)])
def create_payment(
    data: PaymentCreate,
    user: User = Depends(require_permission("payments:create")),
    service: PaymentService = Depends(get_payment_service),
):
    return service.record_payment(data, user=user)


@router.get("", response_model=ListWithCountsResponse[PaymentResponse, PaymentCounts])
def list_payments(
    user: User = Depends(require_permission("payments:read")),
    order_id: int | None = Query(default=None, gt=0),
    invoice_id: int | None = Query(default=None, gt=0, description="Filter payments by invoice ID"),
    customer_id: int | None = Query(default=None, gt=0, description="Filter payments by customer ID"),
    payment_method: PaymentMethodValue | None = Query(default=None),
    status: PaymentStatusValue | None = Query(default=None),
    store_id: int | None = Query(default=None, gt=0, description="Filter payments by store ID"),
    date_from: datetime | None = Query(default=None, description="Filter payments created on or after date/timestamp"),
    date_to: datetime | None = Query(default=None, description="Filter payments created on or before date/timestamp"),
    search: str | None = Query(default=None, min_length=1, max_length=100, description="Search by transaction ID, gateway transaction ID, order number, or invoice number"),
    page: int | None = Query(default=None, ge=1, description="Optional page number for pagination"),
    page_size: int | None = Query(default=None, ge=1, le=100, description="Optional items per page"),
    service: PaymentService = Depends(get_payment_service),
):
    return service.list_payments_with_counts(
        order_id=order_id,
        invoice_id=invoice_id,
        customer_id=customer_id,
        status=status,
        method=payment_method,
        store_id=store_id,
        date_from=date_from,
        date_to=date_to,
        search=search,
        page=page,
        page_size=page_size,
        user=user,
    )


@router.get(
    "/qr/preview",
    summary="Generate Store-wise Dynamic UPI QR from Cart or Payable Amount",
    description=(
        "Generates a dynamic UPI QR code using the selected store's UPI ID without requiring an existing order_id. "
        "If amount is omitted, automatically reads the payable grand_total from the current POS billing cart."
    ),
)
def generate_store_payment_qr_preview(
    store_id: Optional[int] = Query(default=None, gt=0, description="Selected POS store ID (falls back to X-Store-Id or default store)"),
    amount: Optional[Decimal] = Query(default=None, gt=0, description="Payable amount (defaults to active billing cart grand_total)"),
    upi_id: str | None = Query(default=None, description="Optional Payee VPA override (defaults to Store UPI ID)"),
    note: str | None = Query(default=None, description="Optional UPI transaction note"),
    mode: Literal["preview", "download", "json"] = Query(default="preview"),
    user: User = Depends(require_permission("payments:read")),
    db: Session = Depends(get_db),
    service: PaymentService = Depends(get_payment_service),
):
    cart_svc = CartService(db)
    cart = cart_svc.get_cart(user.tenant_id, user.id, store_id=store_id)
    cart_store_id = cart.get("store_id") or None
    effective_store_id = resolve_authorized_store_id(
        db,
        user,
        store_id or cart_store_id,
        allow_tenant_default=True,
        missing_store_msg="Access denied: user has no assigned store",
        cross_store_msg="Access denied: cannot generate QR for another store",
    )

    effective_amount = amount
    if effective_amount is None:
        if cart.get("items"):
            if cart_store_id and effective_store_id and int(cart_store_id) != int(effective_store_id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Active cart belongs to store {cart_store_id}, not store {effective_store_id}",
                )
            effective_amount = Decimal(str(cart.get("grand_total", "0.00")))
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide amount or add items to the billing cart to generate UPI QR",
            )

    data = service.generate_store_qr_preview(
        store_id=effective_store_id,
        amount=effective_amount,
        upi_id=upi_id,
        note=note,
    )

    if mode == "json":
        return data

    import base64
    qr_bytes = base64.b64decode(data["qr_code_base64"])

    if mode == "download":
        return Response(
            content=qr_bytes,
            media_type="image/png",
            headers={
                "Content-Disposition": f'attachment; filename="store_{effective_store_id}_upi_qr.png"',
                "Cache-Control": "no-store",
            },
        )

    return Response(
        content=qr_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": f'inline; filename="store_{effective_store_id}_upi_qr.png"',
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/qr/{order_id}",
    summary="Generate Payment UPI QR Code",
    description=(
        "Generates a dynamic UPI QR code for an order. "
        "Supports delivery modes: 'preview' (renders visual QR code PNG directly inline in Swagger UI / browser), "
        "'download' (triggers file download of QR PNG), or 'json' (returns raw UPI payload metadata)."
    ),
    responses={
        200: {
            "content": {
                "image/png": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "Visual QR code PNG image for preview or download",
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "order_id": {"type": "integer"},
                            "upi_id": {"type": "string"},
                            "amount": {"type": "number"},
                            "qr_payload": {"type": "string"},
                            "qr_code_base64": {"type": "string"},
                        },
                    },
                    "description": "UPI payload and QR data in JSON format",
                },
            },
            "description": "Dynamic QR code in PNG visual format or JSON format.",
        }
    },
)
def generate_payment_qr(
    order_id: int,
    upi_id: str | None = Query(default=None, description="Payee VPA / UPI ID (defaults to system/store UPI)"),
    amount: float | None = Query(default=None, description="Optional custom amount (auto-detected from created payment or order total)"),
    mode: Literal["preview", "download", "json"] = Query(
        default="preview",
        description="Delivery mode: 'preview' (renders visual QR code PNG inline in Swagger UI / browser), 'download' (downloads PNG file), or 'json' (returns UPI payload JSON)",
    ),
    user: User = Depends(require_permission("payments:read")),
    service: PaymentService = Depends(get_payment_service),
):
    qr_data = service.generate_qr_payload(order_id=order_id, upi_id=upi_id, amount=amount, user=user)

    if mode == "json":
        return qr_data

    qr_image_bytes = service.generate_qr_image_bytes(qr_data["qr_payload"])
    filename = f"order_{order_id}_qr.png"

    if mode == "download":
        return Response(
            content=qr_image_bytes,
            media_type="image/png",
            headers={
                "Content-Disposition": f"attachment; filename={filename}",
            },
        )

    # mode == "preview" (default): inline display in Swagger UI and browser
    return Response(
        content=qr_image_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": f"inline; filename={filename}",
            "X-Document-Preview-Type": "Visual-PNG-Preview",
        },
    )


def _require_tenant_wide_payment_admin(service: PaymentService, user: User) -> None:
    if not is_tenant_wide_authorized(user, service.db):
        raise ForbiddenException("Only Store Owner or Tenant Admin can manage tenant-wide payment configuration")


def _get_optional_webhook_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: Session = Depends(get_db),
) -> Optional[User]:
    token = credentials.credentials if credentials else None
    if not token and request is not None:
        token = request.query_params.get("token")
    override = getattr(request.app, "dependency_overrides", {}).get(get_current_user)
    if not token and override is None:
        return None
    user = override() if (not token and override is not None) else get_current_user(request=request, credentials=credentials, db=db)
    if user is None:
        return None
    perms = user.role.permissions if user.role else []
    if not (
        "*" in perms
        or (user.role and user.role.name.lower() in ["admin", "owner", "superadmin"])
        or has_permission(perms, "payments:create")
    ):
        raise ForbiddenException("Missing permission: payments:create")
    return user


@router.post("/webhook")
async def process_webhook(
    request: Request,
    data: PaymentWebhookRequest,
    user: Optional[User] = Depends(_get_optional_webhook_user),
    x_razorpay_signature: str | None = Header(default=None, alias="X-Razorpay-Signature"),
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()
    signature = (
        x_razorpay_signature
        or x_webhook_signature
        or x_hub_signature_256
    )
    if user is None and not signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or webhook signature required",
        )
    if user is not None:
        tenant_id = user.tenant_id
    else:
        candidates = PaymentService.resolve_payments_by_transaction_global(
            db,
            [data.transaction_id],
        )
        if not candidates:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment transaction not found",
            )
        tenant_id = None
        last_secret_exc: HTTPException | None = None
        had_configured_secret = False
        for cand in candidates:
            cand_svc = PaymentService(db, cand.tenant_id)
            try:
                if cand_svc._verify_webhook_signature(
                    cand,
                    data=data,
                    signature=signature,
                    raw_body=raw_body,
                    raise_on_failure=False,
                ):
                    tenant_id = cand.tenant_id
                    break
                had_configured_secret = True
            except HTTPException as exc:
                last_secret_exc = exc
        if tenant_id is None:
            if had_configured_secret:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid webhook signature",
                )
            if last_secret_exc is not None:
                raise last_secret_exc
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature",
            )

    service = PaymentService(db, tenant_id)
    return service.webhook_handler(
        data,
        raw_body=raw_body,
        signature=signature,
        user=user,
    )


@router.post(
    "/webhooks",
    response_model=PaymentWebhookLogResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
)
def create_webhook_log(
    data: PaymentWebhookLogCreate,
    user: User = Depends(require_permission("payments:create")),
    service: PaymentService = Depends(get_payment_service),
):
    return service.create_webhook_log(data, user=user)


@router.get("/webhooks", response_model=list[PaymentWebhookLogResponse])
def list_webhook_logs(
    user: User = Depends(require_permission("payments:read")),
    store_id: int | None = Query(default=None, gt=0),
    status: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    transaction_id: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    service: PaymentService = Depends(get_payment_service),
):
    return service.list_webhook_logs(
        store_id=store_id,
        status=status,
        event_type=event_type,
        transaction_id=transaction_id,
        page=page,
        page_size=page_size,
        user=user,
    )


@router.get("/webhooks/{log_id}", response_model=PaymentWebhookLogResponse)
def get_webhook_log(log_id: int, user: User = Depends(require_permission("payments:read")), service: PaymentService = Depends(get_payment_service)):
    result = service.get_webhook_log(log_id, user=user)
    if result is None:
        raise HTTPException(status_code=404, detail="Webhook log not found")
    return result


@router.post(
    "/payment-gateways",
    response_model=PaymentGatewayResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
)
def create_payment_gateway(
    data: PaymentGatewayCreate,
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:create")),
    service: PaymentService = Depends(get_payment_service),
):
    _require_tenant_wide_payment_admin(service, user)
    return service.create_gateway(data, user=user, store_id=store_id)


@router.get("/payment-gateways", response_model=list[PaymentGatewayResponse])
def list_payment_gateways(
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:read")),
    service: PaymentService = Depends(get_payment_service),
):
    return service.list_gateways(store_id=store_id, user=user)


@router.get("/payment-gateways/{gateway_id}", response_model=PaymentGatewayResponse)
def get_payment_gateway(
    gateway_id: int,
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:read")),
    service: PaymentService = Depends(get_payment_service),
):
    result = service.get_gateway(gateway_id, store_id=store_id, user=user)
    if result is None:
        raise HTTPException(status_code=404, detail="Payment gateway not found")
    return result


@router.put(
    "/payment-gateways/{gateway_id}",
    response_model=PaymentGatewayResponse,
    dependencies=[Depends(require_operational_write)],
)
def update_payment_gateway(
    gateway_id: int,
    data: PaymentGatewayUpdate,
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:update")),
    service: PaymentService = Depends(get_payment_service),
):
    _require_tenant_wide_payment_admin(service, user)
    return service.update_gateway(gateway_id, data, user=user, store_id=store_id)


@router.delete(
    "/payment-gateways/{gateway_id}",
    response_model=PaymentGatewayResponse,
    dependencies=[Depends(require_operational_write)],
)
def delete_payment_gateway(
    gateway_id: int,
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:delete")),
    service: PaymentService = Depends(get_payment_service),
):
    _require_tenant_wide_payment_admin(service, user)
    return service.delete_gateway(gateway_id, user=user, store_id=store_id)


@router.post(
    "/payment-splits",
    response_model=PaymentSplitResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
)
def create_payment_split(
    data: PaymentSplitCreate,
    user: User = Depends(require_permission("payments:create")),
    service: PaymentService = Depends(get_payment_service),
):
    return service.create_payment_split(data, user=user)


@router.get("/payment-splits", response_model=list[PaymentSplitResponse])
def list_payment_splits(
    transaction_id: int | None = Query(default=None, gt=0),
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:read")),
    service: PaymentService = Depends(get_payment_service),
):
    return service.list_payment_splits(transaction_id=transaction_id, store_id=store_id, user=user)


@router.get("/payment-splits/{split_id}", response_model=PaymentSplitResponse)
def get_payment_split(split_id: int, user: User = Depends(require_permission("payments:read")), service: PaymentService = Depends(get_payment_service)):
    result = service.get_payment_split(split_id, user=user)
    if result is None:
        raise HTTPException(status_code=404, detail="Payment split not found")
    return result


@router.post(
    "/settlements",
    response_model=SettlementResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_settlement(
    data: SettlementCreate,
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:create")),
    service: PaymentService = Depends(get_payment_service),
):
    _require_tenant_wide_payment_admin(service, user)
    return service.create_settlement(data, user=user, store_id=store_id)


@router.get(
    "/settlements",
    response_model=list[SettlementResponse],
)
def list_settlements(
    user: User = Depends(require_permission("payments:read")),
    gateway_id: int | None = Query(default=None, gt=0),
    store_id: int | None = Query(default=None, gt=0),
    status: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    service: PaymentService = Depends(get_payment_service),
):
    return service.list_settlements(
        gateway_id=gateway_id,
        status=status,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )


@router.get("/settlements/{settlement_id}", response_model=SettlementResponse)
def get_settlement(
    settlement_id: int,
    store_id: int | None = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:read")),
    service: PaymentService = Depends(get_payment_service),
):
    result = service.get_settlement(settlement_id, store_id=store_id, user=user)
    if result is None:
        raise HTTPException(status_code=404, detail="Settlement not found")
    return result


@router.get(
    "/methods",
    summary="Get Available Payment Methods for Store",
    description="Returns list of enabled payment methods and gateways for a specific store.",
)
def get_payment_methods(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:read")),
    db: Session = Depends(get_db),
):
    from app.core.security import resolve_authorized_store_id
    from app.models.payment import PaymentGateway
    from app.models.store import Store

    effective_store_id = resolve_authorized_store_id(
        db,
        user,
        store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied: cannot view payment methods for another store",
    )

    store = db.query(Store).filter(Store.id == effective_store_id).first()
    store_upi_vpa = store.upi_id if store else None
    store_upi_payee = store.upi_payee_name if store else None

    gateways = db.query(PaymentGateway).filter(
        PaymentGateway.tenant_id == user.tenant_id,
        PaymentGateway.is_active == True,
        (PaymentGateway.store_id == effective_store_id) | (PaymentGateway.store_id.is_(None)),
    ).all()

    methods = {
        "cash": {"enabled": True, "label": "Cash"},
        "card": {"enabled": True, "label": "Card"},
        "wallet": {"enabled": True, "label": "Wallet"},
    }

    for g in gateways:
        if g.provider in ["razorpay", "phonepe", "cashfree", "google_pay", "paytm", "bharatpe"]:
            methods["upi"] = {
                "enabled": True,
                "label": "UPI",
                "providers": methods.get("upi", {}).get("providers", []) + [g.provider],
            }
        if g.provider in ["razorpay", "paytm", "phonepe", "cashfree"]:
            methods["card"] = {
                "enabled": True,
                "label": "Card",
                "providers": methods.get("card", {}).get("providers", []) + [g.provider],
            }

    return {
        "store_id": effective_store_id,
        "upi_vpa": store_upi_vpa,
        "upi_payee_name": store_upi_payee,
        "methods": methods,
        "gateways": [
            {
                "id": g.id,
                "name": g.name,
                "provider": g.provider,
                "supports_upi": g.provider in ["razorpay", "phonepe", "cashfree", "google_pay", "paytm", "bharatpe"],
                "supports_card": g.provider in ["razorpay", "paytm", "phonepe", "cashfree"],
                "supports_refund": g.provider in ["razorpay", "phonepe", "cashfree"],
            }
            for g in gateways
        ],
    }


@router.get("/{payment_id}", response_model=PaymentResponse)
def get_payment(payment_id: int, user: User = Depends(require_permission("payments:read")), service: PaymentService = Depends(get_payment_service)):
    result = service.get_payment(payment_id, user=user)
    if result is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return result


@router.post("/{payment_id}/verify", response_model=PaymentResponse)
def verify_payment(payment_id: int, data: PaymentVerify, user: User = Depends(require_permission("payments:create")), service: PaymentService = Depends(get_payment_service)):
    return service.verify_payment_service(payment_id, data, user=user)


@router.post(
    "/razorpay/order",
    response_model=RazorpayOrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Razorpay order for checkout",
    description="Creates a Razorpay order that the frontend can use with Razorpay Checkout. Returns the razorpay_order_id, amount, currency, and key_id needed to initialize Razorpay payment.",
)
def create_razorpay_order(
    data: RazorpayOrderCreate,
    user: User = Depends(require_permission("payments:create")),
    service: RazorpayService = Depends(get_razorpay_service),
):
    return service.create_order(data, user=user)


@router.post(
    "/razorpay/verify",
    response_model=RazorpayPaymentVerifyResponse,
    summary="Verify Razorpay payment signature",
    description="Verifies the Razorpay payment signature returned by the frontend after a successful checkout, and records the payment against the internal order.",
)
def verify_razorpay_payment(
    data: RazorpayPaymentVerify,
    user: User = Depends(require_permission("payments:create")),
    service: RazorpayService = Depends(get_razorpay_service),
):
    return service.verify_payment(data, user=user)
