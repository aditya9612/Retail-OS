import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

import httpx
from fastapi import Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.core.security import enforce_single_store_access, get_current_user, resolve_authorized_store_id
from app.models.order import Order
from app.models.payment import Payment, PaymentGateway
from app.models.store import Store
from app.models.user import User
from app.repositories.payment_repo import get_payment_by_transaction_id
from app.schemas.payment import (
    PaymentCreate,
    PaymentMethodValue,
    PaymentVerify,
)
from app.services.payment_service import PaymentService

settings = get_settings()


class UPIProvider:
    PHONEPE = "phonepe"
    GOOGLE_PAY = "google_pay"
    PAYTM = "paytm"
    BHARATPE = "bharatpe"
    CASH_FREE = "cashfree"
    RAZORPAY = "razorpay"


class UPIService:
    def __init__(self, db: Session, tenant_id: int):
        self.db = db
        self.tenant_id = tenant_id
        self.payment_service = PaymentService(db, tenant_id)

    def _get_upi_gateway(self, store_id: Optional[int] = None) -> Optional[PaymentGateway]:
        query = self.db.query(PaymentGateway).filter(
            PaymentGateway.tenant_id == self.tenant_id,
            PaymentGateway.provider.in_([UPIProvider.PHONEPE, UPIProvider.CASH_FREE, UPIProvider.RAZORPAY, UPIProvider.GOOGLE_PAY]),
            PaymentGateway.is_active == True,
        )
        if store_id:
            query = query.filter(
                (PaymentGateway.store_id == store_id) | (PaymentGateway.store_id.is_(None))
            )
        return query.first()

    def create_upi_intent(
        self,
        order_id: int,
        amount: Decimal,
        user=None,
        store_id: Optional[int] = None,
        customer_vpa: Optional[str] = None,
        provider: str = UPIProvider.PHONEPE,
    ) -> dict:
        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == self.tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Order not found")
        enforce_single_store_access(
            self.db, user, order.store_id,
            cross_store_msg="Access denied: order belongs to another store"
        )

        gateway = self._get_upi_gateway(store_id or order.store_id)
        if not gateway:
            raise AppException("No active UPI gateway configured for this store", status_code=503)

        merchant_order_id = f"ORD_{order_id}_{uuid.uuid4().hex[:12]}"
        callback_url = f"{settings.APP_BASE_URL}/api/v1/payments/upi/callback"

        if provider == UPIProvider.PHONEPE:
            return self._create_phonepe_intent(gateway, order, amount, merchant_order_id, callback_url, customer_vpa)
        elif provider == UPIProvider.CASH_FREE:
            return self._create_cashfree_upi_intent(gateway, order, amount, merchant_order_id, callback_url, customer_vpa)
        elif provider == UPIProvider.RAZORPAY:
            return self._create_razorpay_upi_intent(gateway, order, amount, merchant_order_id, callback_url, customer_vpa)
        else:
            return self._create_generic_upi_deeplink(gateway, order, amount, customer_vpa)

    def _create_phonepe_intent(
        self, gateway: PaymentGateway, order: Order, amount: Decimal,
        merchant_order_id: str, callback_url: str, customer_vpa: Optional[str]
    ) -> dict:
        phonepe_config = gateway.config or {}
        merchant_id = phonepe_config.get("merchant_id") or gateway.api_key
        salt_key = phonepe_config.get("salt_key") or gateway.api_secret
        salt_index = phonepe_config.get("salt_index", 1)
        base_url = phonepe_config.get("base_url", "https://api.phonepe.com/apis/hermes")

        payload = {
            "merchantId": merchant_id,
            "merchantTransactionId": merchant_order_id,
            "merchantUserId": f"user_{order.customer_id or order.id}",
            "amount": int(amount * 100),
            "redirectUrl": f"{callback_url}/phonepe/{merchant_order_id}",
            "redirectMode": "REDIRECT",
            "callbackUrl": callback_url,
            "paymentInstrument": {
                "type": "UPI_INTENT",
                "targetApp": "PHONEPE",
            },
        }
        if customer_vpa:
            payload["paymentInstrument"]["vpa"] = customer_vpa

        payload_str = json.dumps(payload)
        checksum = self._phonepe_checksum(payload_str, f"{salt_key}###{salt_index}")

        return {
            "provider": UPIProvider.PHONEPE,
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "payload": payload,
            "checksum": checksum,
            "api_endpoint": f"{base_url}/pg/v1/pay",
            "redirect_url": payload["redirectUrl"],
            "intent_url": f"phonepe://pay?merchantId={merchant_id}&merchantTransactionId={merchant_order_id}&amount={int(amount * 100)}&checksum={checksum}",
        }

    def _create_cashfree_upi_intent(
        self, gateway: PaymentGateway, order: Order, amount: Decimal,
        merchant_order_id: str, callback_url: str, customer_vpa: Optional[str]
    ) -> dict:
        cf_config = gateway.config or {}
        app_id = cf_config.get("app_id") or gateway.api_key
        secret_key = cf_config.get("secret_key") or gateway.api_secret
        base_url = cf_config.get("base_url", "https://api.cashfree.com/pg")

        payload = {
            "order_id": merchant_order_id,
            "order_amount": float(amount),
            "order_currency": "INR",
            "customer_details": {
                "customer_id": f"cust_{order.customer_id or order.id}",
                "customer_phone": order.customer.phone if order.customer else "",
            },
            "order_meta": {
                "return_url": f"{callback_url}/cashfree/{merchant_order_id}",
                "notify_url": callback_url,
            },
            "payment_method": {
                "upi": {
                    "channel": "intent",
                    "vpa": customer_vpa,
                }
            },
        }

        return {
            "provider": UPIProvider.CASH_FREE,
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "payload": payload,
            "app_id": app_id,
            "api_endpoint": f"{base_url}/orders",
            "intent_url": f"upi://pay?pa=merchant@cashfree&pn=RetailOS&am={amount}&cu=INR&tn={merchant_order_id}",
        }

    def _create_razorpay_upi_intent(
        self, gateway: PaymentGateway, order: Order, amount: Decimal,
        merchant_order_id: str, callback_url: str, customer_vpa: Optional[str]
    ) -> dict:
        rz_config = gateway.config or {}
        key_id = rz_config.get("key_id") or gateway.api_key
        key_secret = rz_config.get("key_secret") or gateway.api_secret

        return {
            "provider": UPIProvider.RAZORPAY,
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "key_id": key_id,
            "intent_url": f"upi://pay?pa=razorpay@upi&pn=RetailOS&am={amount}&cu=INR&tn={merchant_order_id}",
            "razorpay_order_endpoint": "https://api.razorpay.com/v1/orders",
        }

    def _create_generic_upi_deeplink(
        self, gateway: PaymentGateway, order: Order, amount: Decimal, customer_vpa: Optional[str]
    ) -> dict:
        payee_vpa = customer_vpa or gateway.config.get("upi_vpa") if gateway.config else None
        if not payee_vpa:
            payee_vpa = "merchant@upi"

        merchant_order_id = f"ORD_{order.id}_{uuid.uuid4().hex[:12]}"
        intent_url = (
            f"upi://pay?pa={payee_vpa}"
            f"&pn=RetailOS&am={amount}&cu=INR"
            f"&tn={merchant_order_id}"
        )

        return {
            "provider": "generic",
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "intent_url": intent_url,
            "payee_vpa": payee_vpa,
        }

    def _phonepe_checksum(self, payload: str, salt: str) -> str:
        combined = payload + salt
        return hashlib.sha256(combined.encode()).hexdigest() + "###" + "1"

    def verify_phonepe_callback(self, gateway: PaymentGateway, payload: dict) -> dict:
        phonepe_config = gateway.config or {}
        salt_key = phonepe_config.get("salt_key") or gateway.api_secret
        salt_index = phonepe_config.get("salt_index", 1)

        response = payload.get("response")
        if not response:
            raise AppException("Invalid PhonePe callback: missing response")

        checksum_received = payload.get("checksum")
        response_str = json.dumps(response, separators=(",", ":"))
        expected_checksum = self._phonepe_checksum(response_str, f"{salt_key}###{salt_index}")

        if not hmac.compare_digest(checksum_received, expected_checksum):
            raise AppException("PhonePe checksum verification failed")

        return response

    def poll_payment_status(
        self,
        merchant_order_id: str,
        provider: str,
        gateway: Optional[PaymentGateway] = None,
    ) -> dict:
        if not gateway:
            gateway = self.db.query(PaymentGateway).filter(
                PaymentGateway.tenant_id == self.tenant_id,
                PaymentGateway.provider == provider,
                PaymentGateway.is_active == True,
            ).first()

        if not gateway:
            raise AppException(f"No active gateway for provider {provider}")

        if provider == UPIProvider.PHONEPE:
            return self._poll_phonepe_status(gateway, merchant_order_id)
        elif provider == UPIProvider.CASH_FREE:
            return self._poll_cashfree_status(gateway, merchant_order_id)
        elif provider == UPIProvider.RAZORPAY:
            return self._poll_razorpay_status(gateway, merchant_order_id)
        else:
            return self._check_local_payment_status(merchant_order_id)

    def _poll_phonepe_status(self, gateway: PaymentGateway, merchant_order_id: str) -> dict:
        phonepe_config = gateway.config or {}
        merchant_id = phonepe_config.get("merchant_id") or gateway.api_key
        salt_key = phonepe_config.get("salt_key") or gateway.api_secret
        salt_index = phonepe_config.get("salt_index", 1)
        base_url = phonepe_config.get("base_url", "https://api.phonepe.com/apis/hermes")

        url = f"{base_url}/pg/v1/status/{merchant_id}/{merchant_order_id}"
        checksum_str = f"/pg/v1/status/{merchant_id}/{merchant_order_id}{salt_key}###{salt_index}"
        checksum = hashlib.sha256(checksum_str.encode()).hexdigest() + "###" + str(salt_index)

        headers = {
            "Content-Type": "application/json",
            "X-VERIFY": checksum,
            "X-MERCHANT-ID": merchant_id,
        }

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()

            if data.get("success"):
                payment_state = data.get("data", {}).get("state", "").upper()
                return {
                    "status": self._map_phonepe_state(payment_state),
                    "raw_state": payment_state,
                    "transaction_id": data.get("data", {}).get("transactionId"),
                    "amount": data.get("data", {}).get("amount", 0) / 100,
                    "provider": UPIProvider.PHONEPE,
                }
            return {"status": "pending", "provider": UPIProvider.PHONEPE}
        except Exception as e:
            return {"status": "error", "error": str(e), "provider": UPIProvider.PHONEPE}

    def _map_phonepe_state(self, state: str) -> str:
        mapping = {
            "COMPLETED": "completed",
            "FAILED": "failed",
            "PENDING": "pending",
            "AUTHORIZED": "authorized",
        }
        return mapping.get(state, "pending")

    def _poll_cashfree_status(self, gateway: PaymentGateway, merchant_order_id: str) -> dict:
        cf_config = gateway.config or {}
        app_id = cf_config.get("app_id") or gateway.api_key
        secret_key = cf_config.get("secret_key") or gateway.api_secret
        base_url = cf_config.get("base_url", "https://api.cashfree.com/pg")

        headers = {
            "Content-Type": "application/json",
            "x-api-version": "2022-09-01",
            "x-client-id": app_id,
            "x-client-secret": secret_key,
        }

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.get(f"{base_url}/orders/{merchant_order_id}", headers=headers)
                resp.raise_for_status()
                data = resp.json()

            order_status = data.get("order_status", "").upper()
            return {
                "status": self._map_cashfree_state(order_status),
                "raw_state": order_status,
                "transaction_id": data.get("cf_order_id"),
                "amount": data.get("order_amount", 0),
                "provider": UPIProvider.CASH_FREE,
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "provider": UPIProvider.CASH_FREE}

    def _map_cashfree_state(self, state: str) -> str:
        mapping = {
            "PAID": "completed",
            "ACTIVE": "pending",
            "EXPIRED": "failed",
            "CANCELLED": "cancelled",
        }
        return mapping.get(state, "pending")

    def _poll_razorpay_status(self, gateway: PaymentGateway, merchant_order_id: str) -> dict:
        rz_config = gateway.config or {}
        key_id = rz_config.get("key_id") or gateway.api_key
        key_secret = rz_config.get("key_secret") or gateway.api_secret

        try:
            with httpx.Client(timeout=30.0, auth=(key_id, key_secret)) as client:
                resp = client.get(f"https://api.razorpay.com/v1/orders/{merchant_order_id}")
                resp.raise_for_status()
                data = resp.json()

            if data.get("status") == "paid":
                return {
                    "status": "completed",
                    "transaction_id": data.get("id"),
                    "amount": data.get("amount_paid", 0) / 100,
                    "provider": UPIProvider.RAZORPAY,
                }
            return {"status": "pending", "provider": UPIProvider.RAZORPAY}
        except Exception as e:
            return {"status": "error", "error": str(e), "provider": UPIProvider.RAZORPAY}

    def _check_local_payment_status(self, merchant_order_id: str) -> dict:
        payment = self.db.query(Payment).filter(
            Payment.tenant_id == self.tenant_id,
            Payment.transaction_id == merchant_order_id,
        ).first()

        if payment:
            return {
                "status": payment.status,
                "transaction_id": payment.transaction_id,
                "amount": float(payment.amount),
                "provider": "local",
            }
        return {"status": "not_found", "provider": "local"}

    def create_upi_collect_request(
        self,
        order_id: int,
        amount: Decimal,
        customer_vpa: str,
        user=None,
        store_id: Optional[int] = None,
        provider: str = UPIProvider.PHONEPE,
    ) -> dict:
        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == self.tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Order not found")
        enforce_single_store_access(
            self.db, user, order.store_id,
            cross_store_msg="Access denied: order belongs to another store"
        )

        if not customer_vpa or "@" not in customer_vpa:
            raise AppException("Valid customer VPA (UPI ID) is required for collect request")

        merchant_order_id = f"COL_{order_id}_{uuid.uuid4().hex[:12]}"
        callback_url = f"{settings.APP_BASE_URL}/api/v1/payments/upi/callback"

        if provider == UPIProvider.PHONEPE:
            return self._create_phonepe_collect(gateway, order, amount, merchant_order_id, customer_vpa, callback_url)
        elif provider == UPIProvider.CASH_FREE:
            return self._create_cashfree_collect(gateway, order, amount, merchant_order_id, customer_vpa, callback_url)
        else:
            raise AppException(f"Collect request not supported for provider {provider}")

    def _create_phonepe_collect(
        self, gateway: PaymentGateway, order: Order, amount: Decimal,
        merchant_order_id: str, customer_vpa: str, callback_url: str
    ) -> dict:
        phonepe_config = gateway.config or {}
        merchant_id = phonepe_config.get("merchant_id") or gateway.api_key
        salt_key = phonepe_config.get("salt_key") or gateway.api_secret
        salt_index = phonepe_config.get("salt_index", 1)
        base_url = phonepe_config.get("base_url", "https://api.phonepe.com/apis/hermes")

        payload = {
            "merchantId": merchant_id,
            "merchantTransactionId": merchant_order_id,
            "merchantUserId": f"user_{order.customer_id or order.id}",
            "amount": int(amount * 100),
            "callbackUrl": callback_url,
            "paymentInstrument": {
                "type": "UPI_COLLECT",
                "vpa": customer_vpa,
            },
        }

        payload_str = json.dumps(payload)
        checksum = self._phonepe_checksum(payload_str, f"{salt_key}###{salt_index}")

        return {
            "provider": UPIProvider.PHONEPE,
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "payload": payload,
            "checksum": checksum,
            "api_endpoint": f"{base_url}/pg/v1/pay",
            "vpa": customer_vpa,
        }

    def _create_cashfree_collect(
        self, gateway: PaymentGateway, order: Order, amount: Decimal,
        merchant_order_id: str, customer_vpa: str, callback_url: str
    ) -> dict:
        cf_config = gateway.config or {}
        app_id = cf_config.get("app_id") or gateway.api_key
        secret_key = cf_config.get("secret_key") or gateway.api_secret
        base_url = cf_config.get("base_url", "https://api.cashfree.com/pg")

        payload = {
            "order_id": merchant_order_id,
            "order_amount": float(amount),
            "order_currency": "INR",
            "customer_details": {
                "customer_id": f"cust_{order.customer_id or order.id}",
            },
            "order_meta": {
                "return_url": f"{callback_url}/cashfree/{merchant_order_id}",
                "notify_url": callback_url,
            },
            "payment_method": {
                "upi": {
                    "channel": "collect",
                    "vpa": customer_vpa,
                }
            },
        }

        return {
            "provider": UPIProvider.CASH_FREE,
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "payload": payload,
            "app_id": app_id,
            "api_endpoint": f"{base_url}/orders",
            "vpa": customer_vpa,
        }

    def process_upi_refund(
        self,
        payment_id: int,
        amount: Optional[Decimal] = None,
        reason: str = "Customer request",
        user=None,
        refund_id: Optional[int] = None,
    ) -> dict:
        payment = self.db.query(Payment).filter(
            Payment.id == payment_id,
            Payment.tenant_id == self.tenant_id,
        ).first()

        if not payment:
            raise NotFoundException("Payment not found")

        if payment.status not in ("completed", "success", "paid"):
            raise AppException("Only completed payments can be refunded", status_code=422)

        gateway = self.db.query(PaymentGateway).filter(
            PaymentGateway.id == payment.gateway_id,
            PaymentGateway.tenant_id == self.tenant_id,
        ).first() if payment.gateway_id else None

        if not gateway:
            raise AppException(
                "Payment has no associated gateway for automatic refund; use manual UTR confirmation on /api/v1/refunds/{refund_id}/confirm-transfer",
                status_code=422,
            )

        if gateway.provider not in (UPIProvider.RAZORPAY, UPIProvider.PHONEPE, UPIProvider.CASH_FREE):
            raise AppException(
                f"Automatic gateway refund is not supported for provider '{gateway.provider}'; use manual UTR confirmation",
                status_code=422,
            )

        refund_amount = Decimal(str(amount or payment.amount)).quantize(Decimal("0.01"))
        if refund_amount <= Decimal("0.00") or refund_amount > Decimal(str(payment.amount)):
            raise AppException("Refund amount must be positive and cannot exceed payment amount", status_code=422)

        if gateway.provider == UPIProvider.RAZORPAY:
            return self._refund_razorpay(payment, gateway, refund_amount, reason, refund_id=refund_id, user=user)
        elif gateway.provider == UPIProvider.PHONEPE:
            return self._refund_phonepe(payment, gateway, refund_amount, reason, refund_id=refund_id, user=user)
        elif gateway.provider == UPIProvider.CASH_FREE:
            return self._refund_cashfree(payment, gateway, refund_amount, reason, refund_id=refund_id, user=user)
        raise AppException(f"Automatic refund not supported for provider {gateway.provider}", status_code=422)

    def _refund_razorpay(
        self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str,
        *, refund_id: Optional[int] = None, user=None,
    ) -> dict:
        rz_config = gateway.config or {}
        key_id = rz_config.get("key_id") or gateway.api_key
        key_secret = rz_config.get("key_secret") or gateway.api_secret

        try:
            with httpx.Client(timeout=30.0, auth=(key_id, key_secret)) as client:
                resp = client.post(
                    f"https://api.razorpay.com/v1/payments/{payment.gateway_transaction_id}/refund",
                    json={"amount": int(amount * 100), "notes": {"reason": reason}},
                )
                resp.raise_for_status()
                data = resp.json()

            gw_status = str(data.get("status") or "initiated").lower()
            refund = self._record_refund(
                payment, amount, reason, data.get("id"), "razorpay",
                gateway_status=gw_status, refund_id=refund_id, user=user,
            )
            return {"success": True, "refund_id": data.get("id"), "status": refund.refund_status, "refund": {"id": refund.id, "status": refund.status, "refund_status": refund.refund_status}}
        except AppException:
            raise
        except Exception as e:
            self._mark_refund_gateway_failure(refund_id=refund_id, provider="razorpay", error=str(e))
            raise AppException(f"Razorpay refund failed: {str(e)}", status_code=502)

    def _refund_phonepe(
        self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str,
        *, refund_id: Optional[int] = None, user=None,
    ) -> dict:
        phonepe_config = gateway.config or {}
        merchant_id = phonepe_config.get("merchant_id") or gateway.api_key
        salt_key = phonepe_config.get("salt_key") or gateway.api_secret
        salt_index = phonepe_config.get("salt_index", 1)
        base_url = phonepe_config.get("base_url", "https://api.phonepe.com/apis/hermes")

        gw_ref = f"REF_{payment.id}_{uuid.uuid4().hex[:12]}"
        payload = {
            "merchantId": merchant_id,
            "merchantTransactionId": gw_ref,
            "originalTransactionId": payment.gateway_transaction_id,
            "amount": int(amount * 100),
        }

        payload_str = json.dumps(payload)
        checksum = self._phonepe_checksum(payload_str, f"{salt_key}###{salt_index}")

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    f"{base_url}/pg/v1/refund",
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        "X-VERIFY": checksum,
                        "X-MERCHANT-ID": merchant_id,
                    },
                )
                resp.raise_for_status()
                data = resp.json()

            gw_id = data.get("data", {}).get("refundId") or gw_ref
            gw_status = str(data.get("data", {}).get("state") or "initiated").lower()
            refund = self._record_refund(
                payment, amount, reason, gw_id, "phonepe",
                gateway_status=gw_status, refund_id=refund_id, user=user,
            )
            return {"success": True, "refund_id": gw_id, "status": refund.refund_status, "refund": {"id": refund.id, "status": refund.status, "refund_status": refund.refund_status}}
        except AppException:
            raise
        except Exception as e:
            self._mark_refund_gateway_failure(refund_id=refund_id, provider="phonepe", error=str(e))
            raise AppException(f"PhonePe refund failed: {str(e)}", status_code=502)

    def _refund_cashfree(
        self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str,
        *, refund_id: Optional[int] = None, user=None,
    ) -> dict:
        cf_config = gateway.config or {}
        app_id = cf_config.get("app_id") or gateway.api_key
        secret_key = cf_config.get("secret_key") or gateway.api_secret
        base_url = cf_config.get("base_url", "https://api.cashfree.com/pg")

        gw_ref = f"REF_{payment.id}_{uuid.uuid4().hex[:12]}"
        payload = {
            "refund_id": gw_ref,
            "refund_amount": float(amount),
            "refund_note": reason,
        }

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    f"{base_url}/orders/{payment.transaction_id}/refunds",
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        "x-api-version": "2022-09-01",
                        "x-client-id": app_id,
                        "x-client-secret": secret_key,
                    },
                )
                resp.raise_for_status()
                data = resp.json()

            gw_id = data.get("refund_id") or gw_ref
            gw_status = str(data.get("refund_status") or "initiated").lower()
            refund = self._record_refund(
                payment, amount, reason, gw_id, "cashfree",
                gateway_status=gw_status, refund_id=refund_id, user=user,
            )
            return {"success": True, "refund_id": gw_id, "status": refund.refund_status, "refund": {"id": refund.id, "status": refund.status, "refund_status": refund.refund_status}}
        except AppException:
            raise
        except Exception as e:
            self._mark_refund_gateway_failure(refund_id=refund_id, provider="cashfree", error=str(e))
            raise AppException(f"Cashfree refund failed: {str(e)}", status_code=502)

    def _mark_refund_gateway_failure(self, *, refund_id: Optional[int], provider: str, error: str) -> None:
        if refund_id is None:
            return
        from app.models.refund import Refund
        refund = (
            self.db.query(Refund)
            .filter(Refund.id == refund_id, Refund.tenant_id == self.tenant_id)
            .first()
        )
        if refund and refund.refund_status != "completed":
            refund.gateway_provider = provider
            refund.refund_status = "failed"
            refund.failure_reason = error[:500]
            self.db.commit()

    def _record_refund(
        self,
        payment: Payment,
        amount: Decimal,
        reason: str,
        gateway_refund_id: Optional[str],
        provider: str,
        *,
        gateway_status: str = "initiated",
        refund_id: Optional[int] = None,
        user=None,
    ):
        from app.models.invoice import Invoice
        from app.models.order import Order
        from app.models.refund import Refund
        from app.services.billing_service import BillingService

        if gateway_refund_id:
            dup = (
                self.db.query(Refund)
                .filter(
                    Refund.tenant_id == self.tenant_id,
                    Refund.gateway_refund_id == str(gateway_refund_id),
                )
                .first()
            )
            if dup is not None and (refund_id is None or dup.id != refund_id):
                return dup

        # Strict global lock order: Order -> Invoice -> Refund
        inv_id = payment.invoice_id
        if inv_id is None and payment.order_id is not None:
            inv_id = (
                self.db.query(Invoice.id)
                .filter(Invoice.order_id == payment.order_id, Invoice.tenant_id == self.tenant_id)
                .scalar()
            )
        if inv_id is None:
            raise AppException("Cannot record UPI refund: original payment has no linked invoice", status_code=422)

        inv_order_id = (
            payment.order_id
            if payment.order_id is not None
            else self.db.query(Invoice.order_id)
            .filter(Invoice.id == inv_id, Invoice.tenant_id == self.tenant_id)
            .scalar()
        )
        if inv_order_id is not None:
            self.db.query(Order).filter(
                Order.id == inv_order_id,
                Order.tenant_id == self.tenant_id,
            ).with_for_update().first()

        invoice = (
            self.db.query(Invoice)
            .populate_existing()
            .filter(Invoice.id == inv_id, Invoice.tenant_id == self.tenant_id)
            .with_for_update()
            .first()
        )
        if not invoice:
            raise AppException("Cannot record UPI refund: original payment has no linked invoice", status_code=422)

        is_settled = gateway_status in ("processed", "completed", "success", "settled")
        now_ts = datetime.utcnow()
        bill_svc = BillingService(self.db)

        if refund_id is not None:
            refund = (
                self.db.query(Refund)
                .filter(Refund.id == refund_id, Refund.tenant_id == self.tenant_id)
                .with_for_update()
                .first()
            )
            if not refund:
                raise NotFoundException("Refund not found")
            if refund.refund_status == "completed":
                raise ConflictException("Refund transfer has already been completed")
            refund.transaction_id = payment.id
            refund.gateway_provider = provider
            refund.gateway_refund_id = str(gateway_refund_id) if gateway_refund_id else refund.gateway_refund_id
            refund.initiated_at = refund.initiated_at or now_ts
            refund.refund_status = "completed" if is_settled else "initiated"
            refund.failure_reason = None
            if is_settled:
                refund.settled_at = now_ts
                refund.refund_reference = str(gateway_refund_id) if gateway_refund_id else refund.refund_reference
            if refund.status == "pending":
                bill_svc._approve_refund_internal(
                    tenant_id=self.tenant_id,
                    refund=refund,
                    approved_by_user_id=getattr(user, "id", 1) if user else (refund.approved_by or 1),
                    user=user,
                    commit=False,
                )
            elif is_settled:
                self.db.flush()
                ord_obj = self.db.query(Order).filter(Order.id == invoice.order_id, Order.tenant_id == self.tenant_id).first() if invoice.order_id else None
                bill_svc._sync_invoice_refunded_status(invoice, ord_obj)
            self.db.commit()
            self.db.refresh(refund)
            return refund

        refund = bill_svc.create_refund(
            self.tenant_id,
            invoice.id,
            amount,
            "upi",
            reason,
            user=user,
            commit=False,
        )
        refund.transaction_id = payment.id
        refund.gateway_provider = provider
        refund.gateway_refund_id = str(gateway_refund_id) if gateway_refund_id else None
        refund.initiated_at = now_ts
        bill_svc._approve_refund_internal(
            tenant_id=self.tenant_id,
            refund=refund,
            approved_by_user_id=getattr(user, "id", 1) if user else 1,
            user=user,
            commit=False,
        )
        refund.refund_status = "completed" if is_settled else "initiated"
        if is_settled:
            refund.settled_at = now_ts
            refund.refund_reference = str(gateway_refund_id) if gateway_refund_id else refund.refund_reference
            self.db.flush()
            ord_obj = self.db.query(Order).filter(Order.id == invoice.order_id, Order.tenant_id == self.tenant_id).first() if invoice.order_id else None
            bill_svc._sync_invoice_refunded_status(invoice, ord_obj)
        self.db.commit()
        self.db.refresh(refund)
        return refund


class UPIStatusService:
    def __init__(self, db: Session, tenant_id: int):
        self.db = db
        self.tenant_id = tenant_id
        self.upi_service = UPIService(db, tenant_id)

    def get_payment_status(self, merchant_order_id: str, provider: Optional[str] = None) -> dict:
        if provider:
            gateway = self.db.query(PaymentGateway).filter(
                PaymentGateway.tenant_id == self.tenant_id,
                PaymentGateway.provider == provider,
                PaymentGateway.is_active == True,
            ).first()
            return self.upi_service.poll_payment_status(merchant_order_id, provider, gateway)
        else:
            for prov in [UPIProvider.PHONEPE, UPIProvider.CASH_FREE, UPIProvider.RAZORPAY]:
                gateway = self.db.query(PaymentGateway).filter(
                    PaymentGateway.tenant_id == self.tenant_id,
                    PaymentGateway.provider == prov,
                    PaymentGateway.is_active == True,
                ).first()
                if gateway:
                    result = self.upi_service.poll_payment_status(merchant_order_id, prov, gateway)
                    if result.get("status") != "not_found":
                        return result
            return self.upi_service._check_local_payment_status(merchant_order_id)

    def get_payment_status_by_local_id(self, payment_id: int) -> dict:
        payment = self.db.query(Payment).filter(
            Payment.id == payment_id,
            Payment.tenant_id == self.tenant_id,
        ).first()
        if not payment:
            raise NotFoundException("Payment not found")
        return {
            "status": payment.status,
            "amount": float(payment.amount),
            "transaction_id": payment.transaction_id,
            "gateway_transaction_id": payment.gateway_transaction_id,
            "paid_at": payment.paid_at.isoformat() if payment.paid_at else None,
        }


def get_upi_service(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UPIService:
    return UPIService(db, user.tenant_id)


def get_upi_status_service(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> UPIStatusService:
    return UPIStatusService(db, user.tenant_id)