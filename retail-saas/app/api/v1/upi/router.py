import json
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import func

from app.core.database import get_db
from app.core.exceptions import AppException, NotFoundException
from app.core.security import (
    enforce_single_store_access,
    require_operational_write,
    require_permission,
    resolve_authorized_store_id,
)
from app.models.order import Order
from app.models.payment import Payment, PaymentGateway
from app.models.store import Store
from app.models.user import User
from app.repositories.payment_repo import resolve_gateway_credentials
from app.schemas.payment import (
    UPICollectRequest,
    UPICollectResponse,
    UPIIntentRequest,
    UPIIntentResponse,
    UPIRefundRequest,
    UPIRefundResponse,
    UPIStatusResponse,
)
from app.services.payment_service import PaymentService
from app.services.razorpay_service import RazorpayService
from app.services.upi_service import (
    UPIProvider,
    UPIService,
    get_upi_service,
    get_upi_status_service,
)


router = APIRouter(
    prefix="/payments/upi",
    tags=["payments", "upi"],
)


@router.post(
    "/intent",
    response_model=UPIIntentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Create UPI Intent Payment",
    description="Creates a UPI Intent payment request. Returns intent URL and provider details for launching UPI app.",
)
def create_upi_intent(
    payload: UPIIntentRequest,
    user: User = Depends(require_permission("payments:create")),
    service=Depends(get_upi_service),
):
    provider = payload.provider or UPIProvider.PHONEPE
    if provider not in [
        UPIProvider.PHONEPE,
        UPIProvider.CASH_FREE,
        UPIProvider.RAZORPAY,
        UPIProvider.GOOGLE_PAY,
        UPIProvider.PAYTM,
        UPIProvider.BHARATPE,
    ]:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")

    result = service.create_upi_intent(
        order_id=payload.order_id,
        amount=payload.amount,
        user=user,
        store_id=payload.store_id,
        customer_vpa=payload.customer_vpa,
        provider=provider,
    )

    return UPIIntentResponse(**result)


@router.post(
    "/collect",
    response_model=UPICollectResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Create UPI Collect Request",
    description="Creates a UPI Collect request (merchant initiates payment request to customer VPA).",
)
def create_upi_collect(
    payload: UPICollectRequest,
    user: User = Depends(require_permission("payments:create")),
    service=Depends(get_upi_service),
):
    provider = payload.provider or UPIProvider.PHONEPE
    if provider not in [UPIProvider.PHONEPE, UPIProvider.CASH_FREE]:
        raise HTTPException(status_code=400, detail=f"Collect not supported for provider: {provider}")

    result = service.create_upi_collect_request(
        order_id=payload.order_id,
        amount=payload.amount,
        customer_vpa=payload.customer_vpa,
        user=user,
        store_id=payload.store_id,
        provider=provider,
    )

    return UPICollectResponse(**result)


@router.get(
    "/status/{merchant_order_id}",
    response_model=UPIStatusResponse,
    summary="Poll UPI Payment Status",
    description="Polls the real-time status of a UPI payment from the gateway.",
)
def poll_upi_status(
    merchant_order_id: str,
    provider: Optional[str] = Query(default=None, description="UPI provider (phonepe, cashfree, razorpay)"),
    user: User = Depends(require_permission("payments:read")),
    service=Depends(get_upi_status_service),
):
    if provider and provider not in [UPIProvider.PHONEPE, UPIProvider.CASH_FREE, UPIProvider.RAZORPAY]:
        raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")

    return service.get_payment_status(merchant_order_id, provider, user=user)


@router.get(
    "/status/local/{payment_id}",
    response_model=UPIStatusResponse,
    summary="Get Local Payment Status",
    description="Returns the status of a payment recorded locally in the system.",
)
def get_local_payment_status(
    payment_id: int,
    user: User = Depends(require_permission("payments:read")),
    service=Depends(get_upi_status_service),
):
    return service.get_payment_status_by_local_id(payment_id, user=user)


def _resolve_callback_gateway(
    db,
    tenant_id: int,
    payment: Optional[Payment],
    provider: str,
) -> Optional[PaymentGateway]:
    if payment is not None and payment.gateway_id is not None:
        gw = (
            db.query(PaymentGateway)
            .filter(
                PaymentGateway.id == payment.gateway_id,
                PaymentGateway.tenant_id == tenant_id,
                PaymentGateway.is_active.is_(True),
            )
            .first()
        )
        if gw is not None:
            return gw
    if payment is not None and payment.order_id is not None:
        order = db.query(Order).filter(Order.id == payment.order_id, Order.tenant_id == tenant_id).first()
        if order is not None and order.store_id is not None:
            store_gw = (
                db.query(PaymentGateway)
                .filter(
                    PaymentGateway.tenant_id == tenant_id,
                    func.lower(PaymentGateway.provider) == provider.lower(),
                    PaymentGateway.store_id == order.store_id,
                    PaymentGateway.is_active.is_(True),
                )
                .first()
            )
            if store_gw is not None:
                return store_gw
    return (
        db.query(PaymentGateway)
        .filter(
            PaymentGateway.tenant_id == tenant_id,
            func.lower(PaymentGateway.provider) == provider.lower(),
            PaymentGateway.is_active.is_(True),
        )
        .order_by(PaymentGateway.id.asc())
        .first()
    )


@router.post(
    "/callback/phonepe/{merchant_order_id}",
    summary="PhonePe Payment Callback",
    description="Webhook endpoint for PhonePe payment callbacks. Verifies checksum and updates payment and order status atomically.",
)
async def phonepe_callback(
    merchant_order_id: str,
    request: Request,
    x_verify: Optional[str] = Header(default=None, alias="X-VERIFY"),
    db=Depends(get_db),
):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid PhonePe JSON payload")

    payment = PaymentService.resolve_payment_by_transaction_global(db, [merchant_order_id])
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment transaction not found")

    tenant_id = payment.tenant_id
    service = UPIService(db, tenant_id)
    gateway = _resolve_callback_gateway(db, tenant_id, payment, UPIProvider.PHONEPE)
    if gateway is None:
        raise HTTPException(status_code=404, detail="No active PhonePe gateway")

    try:
        response = service.verify_phonepe_callback(gateway, payload, x_verify=x_verify)
    except AppException as exc:
        detail = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
        raise HTTPException(status_code=exc.status_code, detail=detail)

    data = response.get("data", {}) or {}
    state = str(data.get("state") or "").upper()
    txn_id = data.get("transactionId")

    if state == "COMPLETED":
        normalized = "completed"
    elif state in ("FAILED", "DECLINED", "CANCELLED"):
        normalized = "failed"
    else:
        normalized = "pending"

    result = PaymentService(db, tenant_id).finalize_gateway_webhook(
        payment_id=payment.id,
        event_type=f"phonepe.{state.lower() or 'callback'}",
        transaction_key=merchant_order_id,
        normalized_status=normalized,
        raw_status=state.lower() or "pending",
        payload=response,
        gateway_transaction_id=txn_id,
    )
    return {**result, "status": state.lower() or result.get("status")}


@router.post(
    "/callback/cashfree",
    summary="Cashfree Payment Webhook",
    description="Webhook endpoint for Cashfree payment notifications. Verifies HMAC signature and updates payment and order status atomically.",
)
async def cashfree_callback(
    request: Request,
    x_webhook_signature: Optional[str] = Header(default=None, alias="x-webhook-signature"),
    x_webhook_timestamp: Optional[str] = Header(default=None, alias="x-webhook-timestamp"),
    db=Depends(get_db),
):
    if not x_webhook_signature or not x_webhook_timestamp:
        raise HTTPException(status_code=401, detail="Missing Cashfree webhook signature headers")

    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid Cashfree JSON payload")

    data_obj = payload.get("data") or {}
    order_obj = data_obj.get("order") or {}
    payment_obj = data_obj.get("payment") or {}

    order_id = order_obj.get("order_id") or payload.get("order_id")
    cf_payment_id = str(payment_obj.get("cf_payment_id") or payload.get("cf_payment_id") or "") or None
    order_status = str(
        payment_obj.get("payment_status") or payload.get("order_status") or ""
    ).upper()

    payment = PaymentService.resolve_payment_by_transaction_global(db, [order_id, cf_payment_id])
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment transaction not found")

    tenant_id = payment.tenant_id
    gateway = _resolve_callback_gateway(db, tenant_id, payment, UPIProvider.CASH_FREE)
    if gateway is None:
        raise HTTPException(status_code=404, detail="No active Cashfree gateway")

    try:
        UPIService(db, tenant_id).verify_cashfree_webhook(
            gateway,
            raw_body=raw_body,
            signature=x_webhook_signature,
            timestamp=x_webhook_timestamp,
        )
    except AppException as exc:
        detail = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
        raise HTTPException(status_code=exc.status_code, detail=detail)

    if order_status in ("PAID", "SUCCESS"):
        normalized = "completed"
    elif order_status in ("EXPIRED", "CANCELLED", "FAILED", "USER_DROPPED"):
        normalized = "failed"
    else:
        normalized = "pending"

    tx_key = str(order_id or cf_payment_id or payment.transaction_id)
    event_type = str(payload.get("type") or f"cashfree.{order_status.lower() or 'webhook'}")

    return PaymentService(db, tenant_id).finalize_gateway_webhook(
        payment_id=payment.id,
        event_type=event_type,
        transaction_key=tx_key,
        normalized_status=normalized,
        raw_status=order_status.lower() or "pending",
        payload=payload,
        gateway_transaction_id=cf_payment_id,
    )


@router.post(
    "/callback/razorpay",
    summary="Razorpay Payment Webhook",
    description="Webhook endpoint for Razorpay payment notifications. Verifies X-Razorpay-Signature and updates payment and order status atomically.",
)
async def razorpay_callback(
    request: Request,
    x_razorpay_signature: Optional[str] = Header(default=None, alias="X-Razorpay-Signature"),
    db=Depends(get_db),
):
    if not x_razorpay_signature:
        raise HTTPException(status_code=401, detail="Missing Razorpay webhook signature")

    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid Razorpay JSON payload")

    event = str(payload.get("event") or "")
    payment_entity = (payload.get("payload") or {}).get("payment", {}).get("entity", {}) or {}
    refund_entity = (payload.get("payload") or {}).get("refund", {}).get("entity", {}) or {}
    razorpay_payment_id = payment_entity.get("id") or refund_entity.get("payment_id")
    razorpay_order_id = payment_entity.get("order_id")
    status_val = str(payment_entity.get("status") or "").lower()

    payment = PaymentService.resolve_payment_by_transaction_global(
        db,
        [razorpay_order_id, razorpay_payment_id],
    )
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment transaction not found")

    tenant_id = payment.tenant_id
    gateway = _resolve_callback_gateway(db, tenant_id, payment, UPIProvider.RAZORPAY)
    gateway_secret = resolve_gateway_credentials(gateway)["webhook_secret"] if gateway else None
    store_id = None
    if payment.order_id is not None:
        order_row = db.query(Order).filter(Order.id == payment.order_id, Order.tenant_id == tenant_id).first()
        store_id = order_row.store_id if order_row else None

    RazorpayService(db, tenant_id).verify_webhook_signature(
        signature=x_razorpay_signature,
        raw_body=raw_body,
        data_payload=payload,
        store_id=store_id,
        webhook_secret=gateway_secret,
    )

    if (event == "payment.captured" and status_val in ("captured", "")) or event == "order.paid":
        normalized = "completed"
    elif event == "payment.failed":
        normalized = "failed"
    elif event in ("refund.processed", "payment.refunded"):
        normalized = "refunded"
    else:
        normalized = "pending"

    tx_key = str(razorpay_order_id or razorpay_payment_id or payment.transaction_id)
    return PaymentService(db, tenant_id).finalize_gateway_webhook(
        payment_id=payment.id,
        event_type=event or "razorpay.webhook",
        transaction_key=tx_key,
        normalized_status=normalized,
        raw_status=status_val or normalized,
        payload=payload,
        gateway_transaction_id=razorpay_payment_id,
    )


@router.post(
    "/refund",
    response_model=UPIRefundResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Process UPI Refund",
    description="Processes a refund to the original payment source (Razorpay/PhonePe/Cashfree).",
)
def process_upi_refund(
    payload: UPIRefundRequest,
    user: User = Depends(require_permission("payments:refund")),
    service=Depends(get_upi_service),
):
    result = service.process_upi_refund(
        payment_id=payload.payment_id,
        amount=payload.amount,
        reason=payload.reason,
        user=user,
        refund_id=payload.refund_id,
    )
    return UPIRefundResponse(**result)


@router.get(
    "/deep-link",
    summary="Generate UPI Deep Link",
    description="Generates a generic UPI deep link for manual payment initiation.",
)
def generate_upi_deep_link(
    order_id: int = Query(..., gt=0),
    amount: Decimal = Query(..., gt=0),
    payee_vpa: Optional[str] = Query(default=None),
    user: User = Depends(require_permission("payments:read")),
    db=Depends(get_db),
):
    from app.models.order import Order
    from app.models.store import Store
    from app.core.security import enforce_single_store_access
    from app.services.upi_service import UPIService

    order = db.query(Order).filter(Order.id == order_id, Order.tenant_id == user.tenant_id).first()
    if not order:
        raise NotFoundException("Order not found")

    enforce_single_store_access(db, user, order.store_id, cross_store_msg="Access denied")

    store = db.query(Store).filter(Store.id == order.store_id).first()
    upi_vpa = payee_vpa or (store.upi_id if store and store.upi_id else None)

    service = UPIService(db, user.tenant_id)
    result = service._create_generic_upi_deeplink(None, order, amount, upi_vpa)

    return result


@router.get(
    "/providers",
    summary="Get Available UPI Providers",
    description="Returns list of configured and active UPI providers for the store.",
)
def get_upi_providers(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_permission("payments:read")),
    db=Depends(get_db),
):
    from app.core.security import resolve_authorized_store_id
    from app.models.payment import PaymentGateway

    effective_store_id = resolve_authorized_store_id(
        db, user, store_id,
        allow_tenant_default=True,
        cross_store_msg="Access denied"
    )

    gateways = db.query(PaymentGateway).filter(
        PaymentGateway.tenant_id == user.tenant_id,
        PaymentGateway.provider.in_(["phonepe", "cashfree", "razorpay", "google_pay", "paytm", "bharatpe"]),
        PaymentGateway.is_active == True,
        (PaymentGateway.store_id == effective_store_id) | (PaymentGateway.store_id.is_(None)),
    ).all()

    return {
        "providers": [
            {
                "id": g.id,
                "name": g.name,
                "provider": g.provider,
                "store_id": g.store_id,
                "config_keys": list(g.config.keys()) if g.config else [],
            }
            for g in gateways
        ]
    }