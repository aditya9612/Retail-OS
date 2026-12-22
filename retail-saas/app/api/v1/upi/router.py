from datetime import datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import NotFoundException
from app.core.security import (
    get_current_user,
    require_operational_write,
    require_permission,
)
from app.models.user import User
from app.schemas.payment import (
    PaymentVerify,
    UPICollectRequest,
    UPIIntentRequest,
    UPIIntentResponse,
    UPICollectResponse,
    UPIRefundRequest,
    UPIRefundResponse,
    UPIStatusResponse,
)
from app.services.upi_service import get_upi_service, get_upi_status_service, UPIProvider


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

    return service.get_payment_status(merchant_order_id, provider)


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
    return service.get_payment_status_by_local_id(payment_id)


@router.post(
    "/callback/phonepe/{merchant_order_id}",
    summary="PhonePe Payment Callback",
    description="Webhook endpoint for PhonePe payment callbacks. Updates payment status based on callback.",
)
async def phonepe_callback(
    merchant_order_id: str,
    request: Request,
    db=Depends(get_db),
):
    from app.services.upi_service import UPIService, UPIProvider
    from app.models.payment import PaymentGateway, Payment

    tenant_id = 1  # Will be resolved from request context in production
    service = UPIService(db, tenant_id)

    payload = await request.json()

    gateway = db.query(PaymentGateway).filter(
        PaymentGateway.tenant_id == tenant_id,
        PaymentGateway.provider == UPIProvider.PHONEPE,
        PaymentGateway.is_active == True,
    ).first()

    if not gateway:
        raise HTTPException(status_code=404, detail="No active PhonePe gateway")

    try:
        response = service.verify_phonepe_callback(gateway, payload)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    data = response.get("data", {})
    state = data.get("state", "").upper()
    txn_id = data.get("transactionId")

    payment = db.query(Payment).filter(
        Payment.tenant_id == tenant_id,
        Payment.transaction_id == merchant_order_id,
    ).first()

    if payment:
        if state == "COMPLETED":
            payment.status = "completed"
            payment.paid_at = datetime.utcnow()
            payment.gateway_transaction_id = txn_id
            payment.gateway_response = json.dumps(response)
        elif state == "FAILED":
            payment.status = "failed"
            payment.gateway_response = json.dumps(response)
        db.commit()

    return {"success": True, "status": state.lower()}


@router.post(
    "/callback/cashfree",
    summary="Cashfree Payment Webhook",
    description="Webhook endpoint for Cashfree payment notifications.",
)
async def cashfree_callback(
    request: Request,
    db=Depends(get_db),
):
    from app.models.payment import Payment

    tenant_id = 1
    payload = await request.json()

    order_id = payload.get("order_id")
    order_status = payload.get("order_status", "").upper()

    payment = db.query(Payment).filter(
        Payment.tenant_id == tenant_id,
        Payment.transaction_id == order_id,
    ).first()

    if payment:
        if order_status == "PAID":
            payment.status = "completed"
            payment.paid_at = datetime.utcnow()
            payment.gateway_transaction_id = payload.get("cf_payment_id")
            payment.gateway_response = json.dumps(payload)
        elif order_status in ("EXPIRED", "CANCELLED", "FAILED"):
            payment.status = "failed"
            payment.gateway_response = json.dumps(payload)
        db.commit()

    return {"success": True}


@router.post(
    "/callback/razorpay",
    summary="Razorpay Payment Webhook",
    description="Webhook endpoint for Razorpay payment notifications.",
)
async def razorpay_callback(
    request: Request,
    db=Depends(get_db),
):
    from app.models.payment import Payment

    tenant_id = 1
    payload = await request.json()

    event = payload.get("event")
    payment_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
    razorpay_payment_id = payment_entity.get("id")
    razorpay_order_id = payment_entity.get("order_id")
    status_val = payment_entity.get("status")

    payment = db.query(Payment).filter(
        Payment.tenant_id == tenant_id,
        Payment.transaction_id == razorpay_order_id,
    ).first()

    if payment:
        if event == "payment.captured" and status_val == "captured":
            payment.status = "completed"
            payment.paid_at = datetime.utcnow()
            payment.gateway_transaction_id = razorpay_payment_id
            payment.gateway_response = json.dumps(payload)
        elif event == "payment.failed":
            payment.status = "failed"
            payment.gateway_response = json.dumps(payload)
        db.commit()

    return {"success": True}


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