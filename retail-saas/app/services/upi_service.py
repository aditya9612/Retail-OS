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
    UPI_PROVIDERS = [
        UPIProvider.PHONEPE,
        UPIProvider.CASH_FREE,
        UPIProvider.RAZORPAY,
        UPIProvider.GOOGLE_PAY,
        UPIProvider.PAYTM,
        UPIProvider.BHARATPE,
    ]

    def __init__(self, db: Session, tenant_id: int):
        self.db = db
        self.tenant_id = tenant_id
        self.payment_service = PaymentService(db, tenant_id)

    def _get_upi_gateway(self, store_id: Optional[int] = None) -> Optional[PaymentGateway]:
        providers = [p.lower() for p in self.UPI_PROVIDERS]
        base_filters = (
            PaymentGateway.tenant_id == self.tenant_id,
            func.lower(PaymentGateway.provider).in_(providers),
            PaymentGateway.is_active == True,
        )
        if store_id:
            store_gateway = (
                self.db.query(PaymentGateway)
                .filter(*base_filters, PaymentGateway.store_id == store_id)
                .order_by(PaymentGateway.id.asc())
                .first()
            )
            if store_gateway:
                return store_gateway
        return (
            self.db.query(PaymentGateway)
            .filter(*base_filters, PaymentGateway.store_id.is_(None))
            .order_by(PaymentGateway.id.asc())
            .first()
        )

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

        if store_id and store_id != order.store_id:
            raise AppException(
                "Access denied: order does not belong to the selected store",
                status_code=403,
            )

        gateway = self._get_upi_gateway(order.store_id)
        if not gateway:
            configured = (
                self.db.query(PaymentGateway.provider)
                .filter(
                    PaymentGateway.tenant_id == self.tenant_id,
                    PaymentGateway.is_active == True,
                    func.lower(PaymentGateway.provider).in_([p.lower() for p in self.UPI_PROVIDERS]),
                )
                .distinct()
                .all()
            )
            available = sorted({row[0] for row in configured})
            raise AppException(
                "No active UPI gateway configured for this store. "
                f"Available providers: {', '.join(available) if available else 'none'}",
                status_code=503,
            )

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
        payee_vpa = customer_vpa
        if not payee_vpa and gateway.config:
            payee_vpa = gateway.config.get("upi_vpa")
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
    ) -> dict:
        payment = self.db.query(Payment).filter(
            Payment.id == payment_id,
            Payment.tenant_id == self.tenant_id,
        ).first()

        if not payment:
            raise NotFoundException("Payment not found")

        if payment.status not in ("completed", "success"):
            raise AppException("Only completed payments can be refunded")

        gateway = self.db.query(PaymentGateway).filter(
            PaymentGateway.id == payment.gateway_id
        ).first() if payment.gateway_id else None

        if not gateway:
            raise AppException("Payment has no associated gateway for refund")

        refund_amount = amount or payment.amount
        if refund_amount > payment.amount:
            raise AppException("Refund amount cannot exceed payment amount")

        if gateway.provider == UPIProvider.RAZORPAY:
            return self._refund_razorpay(payment, gateway, refund_amount, reason)
        elif gateway.provider == UPIProvider.PHONEPE:
            return self._refund_phonepe(payment, gateway, refund_amount, reason)
        elif gateway.provider == UPIProvider.CASH_FREE:
            return self._refund_cashfree(payment, gateway, refund_amount, reason)
        else:
            raise AppException(f"Refund not supported for provider {gateway.provider}")

    def _refund_razorpay(self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str) -> dict:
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

            refund = self._record_refund(payment, amount, reason, data.get("id"), "razorpay")
            return {"success": True, "refund_id": data.get("id"), "status": data.get("status"), "refund": refund}
        except Exception as e:
            raise AppException(f"Razorpay refund failed: {str(e)}")

    def _refund_phonepe(self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str) -> dict:
        phonepe_config = gateway.config or {}
        merchant_id = phonepe_config.get("merchant_id") or gateway.api_key
        salt_key = phonepe_config.get("salt_key") or gateway.api_secret
        salt_index = phonepe_config.get("salt_index", 1)
        base_url = phonepe_config.get("base_url", "https://api.phonepe.com/apis/hermes")

        refund_id = f"REF_{payment.id}_{uuid.uuid4().hex[:12]}"
        payload = {
            "merchantId": merchant_id,
            "merchantTransactionId": refund_id,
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

            refund = self._record_refund(payment, amount, reason, data.get("data", {}).get("refundId"), "phonepe")
            return {"success": True, "refund_id": data.get("data", {}).get("refundId"), "status": "initiated", "refund": refund}
        except Exception as e:
            raise AppException(f"PhonePe refund failed: {str(e)}")

    def _refund_cashfree(self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str) -> dict:
        cf_config = gateway.config or {}
        app_id = cf_config.get("app_id") or gateway.api_key
        secret_key = cf_config.get("secret_key") or gateway.api_secret
        base_url = cf_config.get("base_url", "https://api.cashfree.com/pg")

        refund_id = f"REF_{payment.id}_{uuid.uuid4().hex[:12]}"
        payload = {
            "refund_id": refund_id,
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

            refund = self._record_refund(payment, amount, reason, data.get("refund_id"), "cashfree")
            return {"success": True, "refund_id": data.get("refund_id"), "status": data.get("refund_status"), "refund": refund}
        except Exception as e:
            raise AppException(f"Cashfree refund failed: {str(e)}")

    def _record_refund(self, payment: Payment, amount: Decimal, reason: str, gateway_refund_id: str, provider: str):
        from app.models.refund import Refund
        refund = Refund(
            tenant_id=self.tenant_id,
            payment_id=payment.id,
            order_id=payment.order_id,
            amount=amount,
            reason=reason,
            status="initiated",
            gateway_refund_id=gateway_refund_id,
            gateway_name=provider,
        )
        self.db.add(refund)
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