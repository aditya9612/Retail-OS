from datetime import datetime
from decimal import Decimal
import hashlib
import hmac
import json

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func

from app.core.config import get_settings
from app.core.exceptions import ConflictException
from app.core.logger import logger
from app.core.security import enforce_single_store_access
from app.models.order import Order
from app.models.payment import Payment, PaymentGateway
from app.repositories.payment_repo import (
    get_payment_by_transaction_id,
    resolve_gateway_credentials,
)
from app.schemas.payment import (
    RazorpayOrderCreate,
    RazorpayOrderResponse,
    RazorpayPaymentVerify,
    RazorpayPaymentVerifyResponse,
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

    def _resolve_gateway_credentials(
        self,
        store_id: int | None = None,
    ) -> tuple[PaymentGateway | None, str, str, str]:
        """Resolve Razorpay credentials from store/tenant PaymentGateway with .env fallback."""
        base_filters = (
            PaymentGateway.tenant_id == self.tenant_id,
            func.lower(PaymentGateway.provider) == "razorpay",
            PaymentGateway.is_active.is_(True),
        )
        gateway = None
        if store_id is not None:
            gateway = (
                self.db.query(PaymentGateway)
                .filter(*base_filters, PaymentGateway.store_id == store_id)
                .order_by(PaymentGateway.id.asc())
                .first()
            )
        if gateway is None:
            gateway = (
                self.db.query(PaymentGateway)
                .filter(*base_filters, PaymentGateway.store_id.is_(None))
                .order_by(PaymentGateway.id.asc())
                .first()
            )
        if gateway is None and store_id is not None:
            gateway = (
                self.db.query(PaymentGateway)
                .filter(*base_filters)
                .order_by(PaymentGateway.id.asc())
                .first()
            )

        creds = resolve_gateway_credentials(gateway)
        key_id = (creds["api_key"] or self.key_id or "").strip()
        key_secret = (creds["api_secret"] or self.key_secret or "").strip()
        webhook_secret = (creds["webhook_secret"] or self.webhook_secret or "").strip()
        return gateway, key_id, key_secret, webhook_secret

    def _require_client(self, store_id: int | None = None):
        gateway, key_id, key_secret, _ = self._resolve_gateway_credentials(store_id)
        if not key_id or not key_secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Razorpay gateway is not configured on the server",
            )
        return gateway, key_id, key_secret

    def _auth(self):
        return (self.key_id, self.key_secret)

    def create_order(self, data: RazorpayOrderCreate, user=None) -> RazorpayOrderResponse:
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

        if user is not None:
            enforce_single_store_access(
                self.db,
                user,
                order_read.store_id,
                cross_store_msg="Access denied: order belongs to another store",
                not_found_msg="Order not found",
            )

        if (order_read.status or "").strip().lower() in ("cancelled", "canceled"):
            raise ConflictException(
                f"Cannot initiate payment for cancelled order #{order_read.order_number}"
            )
        if (order_read.payment_status or "").strip().lower() == "paid":
            raise ConflictException(
                f"Order #{order_read.order_number} is already paid"
            )

        gateway, key_id, key_secret = self._require_client(order_read.store_id)

        amount_paise = int(Decimal(str(data.amount)) * 100)
        receipt = (data.receipt or f"order_{order_read.id}")[:40]

        payload = {
            "amount": amount_paise,
            "currency": data.currency,
            "receipt": receipt,
            "notes": {
                **(data.notes or {}),
                "tenant_id": str(self.tenant_id),
                "order_id": str(order_read.id),
            },
        }

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    f"{RAZORPAY_BASE_URL}/orders",
                    auth=(key_id, key_secret),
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
        razorpay_order_id = razorpay_order["id"]

        existing_pending = (
            self.db.query(Payment)
            .filter(
                Payment.tenant_id == self.tenant_id,
                Payment.transaction_id == razorpay_order_id,
            )
            .first()
        )
        if existing_pending is None:
            pending_payment = Payment(
                tenant_id=self.tenant_id,
                order_id=order_read.id,
                gateway_id=gateway.id if gateway else None,
                payment_method="card",
                status="pending",
                amount=Decimal(str(data.amount)),
                transaction_id=razorpay_order_id,
                gateway_response=json.dumps({
                    "razorpay_order_id": razorpay_order_id,
                    "receipt": razorpay_order.get("receipt"),
                    "currency": data.currency,
                }),
            )
            self.db.add(pending_payment)
            self.db.commit()

        return RazorpayOrderResponse(
            razorpay_order_id=razorpay_order_id,
            amount=data.amount,
            currency=data.currency,
            key_id=key_id,
            internal_order_id=order_read.id,
            receipt=razorpay_order.get("receipt"),
        )

    def verify_payment(
        self, data: RazorpayPaymentVerify, user=None
    ) -> RazorpayPaymentVerifyResponse:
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

        if user is not None:
            enforce_single_store_access(
                self.db,
                user,
                order_read.store_id,
                cross_store_msg="Access denied: order belongs to another store",
                not_found_msg="Order not found",
            )

        if (order_read.status or "").strip().lower() in ("cancelled", "canceled"):
            raise ConflictException(
                f"Cannot verify payment for cancelled order #{order_read.order_number}"
            )

        gateway, _, key_secret = self._require_client(order_read.store_id)

        # Verify Razorpay signature locally using HMAC-SHA256
        # Razorpay signs: order_id|payment_id with the key_secret
        generated_signature = hmac.new(
            key_secret.encode("utf-8"),
            f"{data.razorpay_order_id}|{data.razorpay_payment_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(generated_signature, data.razorpay_signature):
            logger.warning("Razorpay signature verification failed")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Razorpay payment signature",
            )

        existing_by_payment_id = get_payment_by_transaction_id(
            self.db,
            self.tenant_id,
            data.razorpay_payment_id,
        )
        if existing_by_payment_id is not None and (existing_by_payment_id.status or "").lower() == "completed":
            return RazorpayPaymentVerifyResponse(
                success=True,
                message="Payment already recorded",
                payment_id=existing_by_payment_id.id,
                razorpay_payment_id=data.razorpay_payment_id,
                status=existing_by_payment_id.status,
            )

        try:
            # Strict global lock order: Order -> Payment
            order = (
                self.db.query(Order)
                .populate_existing()
                .filter(
                    Order.id == order_read.id,
                    Order.tenant_id == self.tenant_id,
                )
                .with_for_update()
                .first()
            )
            if order is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Order not found",
                )

            payment = get_payment_by_transaction_id(
                self.db,
                self.tenant_id,
                data.razorpay_order_id,
                for_update=True,
            )
            if payment is None:
                payment = (
                    self.db.query(Payment)
                    .filter(
                        Payment.order_id == order.id,
                        Payment.tenant_id == self.tenant_id,
                        Payment.status == "pending",
                        Payment.payment_method.in_(["card", "upi", "wallet"]),
                    )
                    .order_by(Payment.id.desc())
                    .with_for_update()
                    .first()
                )

            if payment is None:
                payment = Payment(
                    tenant_id=self.tenant_id,
                    order_id=order.id,
                    gateway_id=gateway.id if gateway else None,
                    payment_method="card",
                    status="pending",
                    amount=Decimal(str(order.total_amount)),
                    transaction_id=data.razorpay_order_id,
                    gateway_transaction_id=data.razorpay_payment_id,
                )
                self.db.add(payment)
                self.db.flush()
            else:
                if payment.gateway_id is None and gateway is not None:
                    payment.gateway_id = gateway.id
                if not payment.transaction_id:
                    payment.transaction_id = data.razorpay_order_id
                payment.gateway_transaction_id = data.razorpay_payment_id

            if (payment.status or "").lower() == "completed":
                self.db.commit()
                return RazorpayPaymentVerifyResponse(
                    success=True,
                    message="Payment already recorded",
                    payment_id=payment.id,
                    razorpay_payment_id=data.razorpay_payment_id,
                    status=payment.status,
                )

            payment.status = "completed"
            payment.paid_at = payment.paid_at or datetime.utcnow()
            payment.gateway_response = data.razorpay_signature

            cur_order_status = (order.status or "").strip().lower()
            if cur_order_status in ("pending", "pending_payment"):
                order.status = "confirmed"
            order.payment_status = "paid"

            self.db.commit()
            self.db.refresh(payment)
            self.db.refresh(order)
        except HTTPException:
            self.db.rollback()
            raise
        except Exception as exc:
            self.db.rollback()
            logger.error("Razorpay payment record failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to record Razorpay payment",
            )

        from app.services.payment_service import PaymentService

        PaymentService(self.db, self.tenant_id)._dispatch_payment_notifications(payment, order)

        return RazorpayPaymentVerifyResponse(
            success=True,
            message="Payment verified and recorded",
            payment_id=payment.id,
            razorpay_payment_id=data.razorpay_payment_id,
            status=payment.status,
        )

    def verify_webhook_signature(
        self,
        *,
        signature: str | None,
        raw_body: bytes | None,
        data_payload: dict | None = None,
        store_id: int | None = None,
        webhook_secret: str | None = None,
    ) -> None:
        resolved_secret = (webhook_secret or "").strip()
        if not resolved_secret:
            _, _, _, resolved_secret = self._resolve_gateway_credentials(store_id)
        if not resolved_secret:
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
            resolved_secret.encode("utf-8"),
            body_bytes,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected.lower(), provided.lower()):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Razorpay webhook signature",
            )
