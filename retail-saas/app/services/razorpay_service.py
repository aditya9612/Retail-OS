import hashlib
import hmac
import json
from decimal import Decimal

import httpx

from fastapi import HTTPException, status

from app.core.config import get_settings
from app.core.logger import logger
from app.models.order import Order
from app.models.payment import Payment
from app.repositories.payment_repo import get_payment_by_transaction_id, verify_payment
from app.schemas.payment import (
    RazorpayOrderCreate,
    RazorpayOrderResponse,
    RazorpayPaymentVerify,
    RazorpayPaymentVerifyResponse,
    PaymentVerify,
)

settings = get_settings()

RAZORPAY_BASE_URL = "https://api.razorpay.com/v1"


class RazorpayService:
    def __init__(self, db, tenant_id: int):
        self.db = db
        self.tenant_id = tenant_id

        self.key_id = settings.RAZORPAY_KEY_ID
        self.key_secret = settings.RAZORPAY_KEY_SECRET
        self.webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET

    def _require_client(self):
        if not self.key_id or not self.key_secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Razorpay gateway is not configured on the server",
            )
        return True

    def _auth(self):
        return (self.key_id, self.key_secret)

    def create_order(self, data: RazorpayOrderCreate, user=None) -> RazorpayOrderResponse:
        self._require_client()

        order_read = (
            self.db.query(Order)
            .filter(
                Order.id == data.order_id,
                Order.tenant_id == self.tenant_id,
            )
            .first()
        )

        if order_read is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )

        amount_paise = int(data.amount * 100)

        receipt = (data.receipt or f"order_{order_read.id}")[:40]

        payload = {
            "amount": amount_paise,
            "currency": data.currency,
            "receipt": receipt,
            "notes": data.notes or {},
        }

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    f"{RAZORPAY_BASE_URL}/orders",
                    auth=self._auth(),
                    json=payload,
                )
        except httpx.RequestError as exc:
            logger.error("Razorpay order creation request failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Razorpay gateway request failed",
            )

        if resp.status_code != 200:
            logger.error(
                "Razorpay order creation failed: HTTP %s %s",
                resp.status_code,
                resp.text,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Razorpay order creation failed: {resp.text[:200]}",
            )

        razorpay_order = resp.json()

        return RazorpayOrderResponse(
            razorpay_order_id=razorpay_order["id"],
            amount=data.amount,
            currency=data.currency,
            key_id=self.key_id,
            internal_order_id=order_read.id,
            receipt=razorpay_order.get("receipt"),
        )

    def verify_payment(
        self, data: RazorpayPaymentVerify, user=None
    ) -> RazorpayPaymentVerifyResponse:
        self._require_client()

        order_read = (
            self.db.query(Order)
            .filter(
                Order.id == data.internal_order_id,
                Order.tenant_id == self.tenant_id,
            )
            .first()
        )

        if order_read is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )

        # Verify Razorpay signature locally using HMAC-SHA256
        # Razorpay signs: order_id|payment_id with the key_secret
        generated_signature = hmac.new(
            self.key_secret.encode("utf-8"),
            f"{data.razorpay_order_id}|{data.razorpay_payment_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(generated_signature, data.razorpay_signature):
            logger.warning("Razorpay signature verification failed")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Razorpay payment signature",
            )

        # Check if a payment already exists for this Razorpay payment ID
        existing = get_payment_by_transaction_id(
            self.db,
            self.tenant_id,
            data.razorpay_payment_id,
        )

        if existing is not None:
            return RazorpayPaymentVerifyResponse(
                success=True,
                message="Payment already recorded",
                payment_id=existing.id,
                razorpay_payment_id=data.razorpay_payment_id,
                status=existing.status,
            )

        # Find or create a Payment record for this order
        payment = (
            self.db.query(Payment)
            .filter(
                Payment.order_id == order_read.id,
                Payment.tenant_id == self.tenant_id,
                Payment.payment_method.in_(["card", "upi", "wallet"]),
            )
            .order_by(Payment.id.desc())
            .first()
        )

        if payment is None:
            payment = Payment(
                tenant_id=self.tenant_id,
                order_id=order_read.id,
                payment_method="card",
                status="pending",
                amount=Decimal(str(order_read.total_amount)),
                transaction_id=data.razorpay_payment_id,
                gateway_transaction_id=data.razorpay_order_id,
            )
            self.db.add(payment)
            self.db.flush()

        verify_data = PaymentVerify(
            transaction_id=data.razorpay_payment_id,
            status="completed",
            gateway_response=data.razorpay_signature,
        )

        try:
            result = verify_payment(
                self.db,
                self.tenant_id,
                payment.id,
                verify_data,
                commit=True,
            )
        except Exception as exc:
            self.db.rollback()
            logger.error("Razorpay payment record failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to record Razorpay payment",
            )

        return RazorpayPaymentVerifyResponse(
            success=True,
            message="Payment verified and recorded",
            payment_id=result.id,
            razorpay_payment_id=data.razorpay_payment_id,
            status=result.status,
        )

    def verify_webhook_signature(
        self,
        *,
        signature: str | None,
        raw_body: bytes | None,
        data_payload: dict | None = None,
    ) -> None:
        if not self.webhook_secret:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Razorpay webhook secret is not configured",
            )

        provided = (signature or "").strip()
        if not provided:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Razorpay webhook signature",
            )

        body_bytes = (
            raw_body
            if raw_body is not None
            else json.dumps(
                data_payload or {}, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
        )

        expected = hmac.new(
            self.webhook_secret.encode("utf-8"),
            body_bytes,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected.lower(), provided.lower()):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Razorpay webhook signature",
            )
