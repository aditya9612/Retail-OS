import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

import httpx
from fastapi import Depends
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.core.logger import logger
from app.core.security import enforce_single_store_access, get_current_user
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.payment import Payment, PaymentGateway
from app.models.refund import Refund
from app.models.store import Store
from app.models.user import User
from app.repositories.payment_repo import get_payment_by_transaction_id, resolve_gateway_credentials
from app.services.payment_service import PaymentService

settings = get_settings()

PHONEPE_PROD_BASE_URL = "https://api.phonepe.com/apis/hermes"
PHONEPE_SANDBOX_BASE_URL = "https://api-preprod.phonepe.com/apis/pg-sandbox"
CASHFREE_PROD_BASE_URL = "https://api.cashfree.com/pg"
CASHFREE_SANDBOX_BASE_URL = "https://sandbox.cashfree.com/pg"
RAZORPAY_BASE_URL = "https://api.razorpay.com/v1"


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

    def _get_upi_gateway(
        self,
        store_id: Optional[int] = None,
        provider: Optional[str] = None,
    ) -> Optional[PaymentGateway]:
        providers = [provider.lower()] if provider else [p.lower() for p in self.UPI_PROVIDERS]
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
        tenant_gateway = (
            self.db.query(PaymentGateway)
            .filter(*base_filters, PaymentGateway.store_id.is_(None))
            .order_by(PaymentGateway.id.asc())
            .first()
        )
        if tenant_gateway:
            return tenant_gateway
        if provider:
            return (
                self.db.query(PaymentGateway)
                .filter(*base_filters)
                .order_by(PaymentGateway.id.asc())
                .first()
            )
        return None

    def _save_pending_payment(
        self,
        *,
        order: Order,
        gateway: Optional[PaymentGateway],
        amount: Decimal,
        transaction_id: str,
        gateway_transaction_id: Optional[str] = None,
        gateway_response: Optional[dict] = None,
    ) -> Payment:
        existing = get_payment_by_transaction_id(self.db, self.tenant_id, transaction_id)
        if existing is not None:
            return existing
        payment = Payment(
            tenant_id=self.tenant_id,
            order_id=order.id,
            gateway_id=gateway.id if gateway else None,
            payment_method="upi",
            status="pending",
            amount=Decimal(str(amount)),
            transaction_id=transaction_id,
            gateway_transaction_id=gateway_transaction_id,
            gateway_response=json.dumps(gateway_response) if gateway_response is not None else None,
        )
        self.db.add(payment)
        self.db.commit()
        self.db.refresh(payment)
        return payment

    def _validate_order_payable(self, order: Order) -> None:
        if (order.status or "").strip().lower() in ("cancelled", "canceled"):
            raise ConflictException(f"Cannot initiate payment for cancelled order #{order.order_number}")
        if (order.payment_status or "").strip().lower() == "paid":
            raise ConflictException(f"Order #{order.order_number} is already paid")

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
        if user is not None:
            enforce_single_store_access(
                self.db,
                user,
                order.store_id,
                cross_store_msg="Access denied: order belongs to another store",
            )

        if store_id and store_id != order.store_id:
            raise AppException(
                "Access denied: order does not belong to the selected store",
                status_code=403,
            )

        self._validate_order_payable(order)

        gateway = self._get_upi_gateway(order.store_id, provider=provider)
        if not gateway:
            if provider == UPIProvider.RAZORPAY and settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET:
                gateway = None
            elif provider in (UPIProvider.GOOGLE_PAY, UPIProvider.PAYTM, UPIProvider.BHARATPE):
                gateway = self._get_upi_gateway(order.store_id)
                if not gateway:
                    return self._create_generic_upi_deeplink(None, order, amount, customer_vpa, provider=provider)
            else:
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
        callback_base = f"{settings.APP_BASE_URL.rstrip('/')}/api/v1/payments/upi/callback"

        if provider == UPIProvider.PHONEPE:
            return self._create_phonepe_intent(gateway, order, amount, merchant_order_id, callback_base, customer_vpa)
        elif provider == UPIProvider.CASH_FREE:
            return self._create_cashfree_upi_intent(gateway, order, amount, merchant_order_id, callback_base, customer_vpa)
        elif provider == UPIProvider.RAZORPAY:
            return self._create_razorpay_upi_intent(gateway, order, amount, merchant_order_id, callback_base, customer_vpa)
        else:
            return self._create_generic_upi_deeplink(gateway, order, amount, customer_vpa, provider=provider)

    def _create_phonepe_intent(
        self,
        gateway: PaymentGateway,
        order: Order,
        amount: Decimal,
        merchant_order_id: str,
        callback_base: str,
        customer_vpa: Optional[str],
    ) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        merchant_id = cfg.get("merchant_id") or creds["merchant_id"] or creds["api_key"]
        salt_key = cfg.get("salt_key") or creds["api_secret"]
        salt_index = str(cfg.get("salt_index", 1))
        default_base = (
            PHONEPE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else PHONEPE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

        if not merchant_id or not salt_key:
            raise AppException("PhonePe merchant_id or salt_key is not configured", status_code=503)

        callback_url = f"{callback_base}/phonepe/{merchant_order_id}"
        payload = {
            "merchantId": merchant_id,
            "merchantTransactionId": merchant_order_id,
            "merchantUserId": f"user_{order.customer_id or order.id}",
            "amount": int(Decimal(str(amount)) * 100),
            "redirectUrl": callback_url,
            "redirectMode": "REDIRECT",
            "callbackUrl": callback_url,
            "paymentInstrument": {
                "type": "UPI_INTENT",
                "targetApp": "PHONEPE",
            },
        }
        if customer_vpa:
            payload["paymentInstrument"]["vpa"] = customer_vpa

        payload_b64 = base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("utf-8")
        checksum = self._phonepe_checksum(payload_b64 + "/pg/v1/pay", f"{salt_key}###{salt_index}", salt_index=salt_index)
        api_endpoint = f"{base_url}/pg/v1/pay"

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    api_endpoint,
                    json={"request": payload_b64},
                    headers={
                        "Content-Type": "application/json",
                        "X-VERIFY": checksum,
                        "X-MERCHANT-ID": merchant_id,
                    },
                )
        except httpx.RequestError as exc:
            logger.error("PhonePe intent request failed: %s", exc)
            raise AppException("PhonePe gateway request failed", status_code=502)

        try:
            resp_data = resp.json()
        except Exception:
            resp_data = {"raw": resp.text[:300]}

        if resp.status_code not in (200, 201) or not resp_data.get("success", False):
            msg = resp_data.get("message") or resp.text[:200]
            logger.error("PhonePe intent error: HTTP %s %s", resp.status_code, msg)
            raise AppException(f"PhonePe intent creation failed: {msg}", status_code=502)

        inst = resp_data.get("data", {}).get("instrumentResponse", {}) or {}
        intent_url = (
            inst.get("intentUrl")
            or (inst.get("redirectInfo") or {}).get("url")
            or f"phonepe://pay?merchantId={merchant_id}&merchantTransactionId={merchant_order_id}&amount={int(Decimal(str(amount)) * 100)}"
        )

        payment = self._save_pending_payment(
            order=order,
            gateway=gateway,
            amount=amount,
            transaction_id=merchant_order_id,
            gateway_response=resp_data,
        )

        return {
            "provider": UPIProvider.PHONEPE,
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "payment_id": payment.id,
            "payload": payload,
            "checksum": checksum,
            "api_endpoint": api_endpoint,
            "redirect_url": callback_url,
            "intent_url": intent_url,
        }

    def _create_cashfree_upi_intent(
        self,
        gateway: PaymentGateway,
        order: Order,
        amount: Decimal,
        merchant_order_id: str,
        callback_base: str,
        customer_vpa: Optional[str],
    ) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        app_id = cfg.get("app_id") or creds["api_key"]
        secret_key = cfg.get("secret_key") or creds["api_secret"]
        default_base = (
            CASHFREE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else CASHFREE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

        if not app_id or not secret_key:
            raise AppException("Cashfree app_id or secret_key is not configured", status_code=503)

        notify_url = f"{callback_base}/cashfree"
        customer_phone = (
            order.customer.phone
            if getattr(order, "customer", None) and getattr(order.customer, "phone", None)
            else "9999999999"
        )
        payload = {
            "order_id": merchant_order_id,
            "order_amount": float(amount),
            "order_currency": "INR",
            "customer_details": {
                "customer_id": f"cust_{order.customer_id or order.id}",
                "customer_phone": customer_phone,
            },
            "order_meta": {
                "return_url": f"{callback_base}/cashfree/{merchant_order_id}",
                "notify_url": notify_url,
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-version": "2023-08-01",
            "x-client-id": app_id,
            "x-client-secret": secret_key,
        }
        api_endpoint = f"{base_url}/orders"

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(api_endpoint, json=payload, headers=headers)
        except httpx.RequestError as exc:
            logger.error("Cashfree order request failed: %s", exc)
            raise AppException("Cashfree gateway request failed", status_code=502)

        try:
            order_data = resp.json()
        except Exception:
            order_data = {"raw": resp.text[:300]}

        if resp.status_code not in (200, 201):
            msg = order_data.get("message") or resp.text[:200]
            logger.error("Cashfree order error: HTTP %s %s", resp.status_code, msg)
            raise AppException(f"Cashfree order creation failed: {msg}", status_code=502)

        cf_order_id = str(order_data.get("cf_order_id") or "") or None
        payment_session_id = order_data.get("payment_session_id")
        intent_url = None
        if payment_session_id:
            session_payload = {
                "payment_session_id": payment_session_id,
                "payment_method": {"upi": {"channel": "link"}},
            }
            try:
                with httpx.Client(timeout=30.0) as client:
                    sess_resp = client.post(
                        f"{base_url}/orders/sessions",
                        json=session_payload,
                        headers=headers,
                    )
                if sess_resp.status_code in (200, 201):
                    sess_json = sess_resp.json()
                    upi_payload = (sess_json.get("data") or {}).get("payload") or {}
                    intent_url = (
                        upi_payload.get("default")
                        or upi_payload.get("bhim")
                        or upi_payload.get("gpay")
                        or upi_payload.get("phonepe")
                        or upi_payload.get("paytm")
                        or (sess_json.get("data") or {}).get("url")
                    )
            except Exception as exc:
                logger.warning("Cashfree sessions lookup fallback: %s", exc)

        if not intent_url:
            intent_url = cfg.get("upi_vpa") and (
                f"upi://pay?pa={cfg.get('upi_vpa')}&pn=RetailOS&am={amount:.2f}&cu=INR&tn={merchant_order_id}"
            )

        payment = self._save_pending_payment(
            order=order,
            gateway=gateway,
            amount=amount,
            transaction_id=merchant_order_id,
            gateway_transaction_id=cf_order_id,
            gateway_response=order_data,
        )

        return {
            "provider": UPIProvider.CASH_FREE,
            "merchant_order_id": merchant_order_id,
            "amount": float(amount),
            "payment_id": payment.id,
            "payment_session_id": payment_session_id,
            "payload": payload,
            "app_id": app_id,
            "api_endpoint": api_endpoint,
            "intent_url": intent_url,
        }

    def _create_razorpay_upi_intent(
        self,
        gateway: Optional[PaymentGateway],
        order: Order,
        amount: Decimal,
        merchant_order_id: str,
        callback_base: str,
        customer_vpa: Optional[str],
    ) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        key_id = (cfg.get("key_id") or creds["api_key"] or settings.RAZORPAY_KEY_ID or "").strip()
        key_secret = (cfg.get("key_secret") or creds["api_secret"] or settings.RAZORPAY_KEY_SECRET or "").strip()

        if not key_id or not key_secret:
            raise AppException("Razorpay key_id or key_secret is not configured", status_code=503)

        order_payload = {
            "amount": int(Decimal(str(amount)) * 100),
            "currency": "INR",
            "receipt": merchant_order_id[:40],
            "notes": {
                "tenant_id": str(self.tenant_id),
                "order_id": str(order.id),
                "merchant_order_id": merchant_order_id,
            },
        }
        try:
            with httpx.Client(timeout=30.0, auth=(key_id, key_secret)) as client:
                resp = client.post(f"{RAZORPAY_BASE_URL}/orders", json=order_payload)
        except httpx.RequestError as exc:
            logger.error("Razorpay UPI order request failed: %s", exc)
            raise AppException("Razorpay gateway request failed", status_code=502)

        try:
            rz_order = resp.json()
        except Exception:
            rz_order = {"raw": resp.text[:300]}

        if resp.status_code not in (200, 201) or not rz_order.get("id"):
            msg = ((rz_order.get("error") or {}).get("description")) or resp.text[:200]
            logger.error("Razorpay UPI order error: HTTP %s %s", resp.status_code, msg)
            raise AppException(f"Razorpay UPI order creation failed: {msg}", status_code=502)

        razorpay_order_id = rz_order["id"]
        store = self.db.query(Store).filter(Store.id == order.store_id).first() if order.store_id else None
        payee_vpa = customer_vpa or cfg.get("upi_vpa") or (store.upi_id if store and store.upi_id else None) or settings.SAAS_UPI_VPA
        payee_name = (store.upi_payee_name or store.name) if store else "RetailOS"

        payment = self._save_pending_payment(
            order=order,
            gateway=gateway,
            amount=amount,
            transaction_id=razorpay_order_id,
            gateway_response={**rz_order, "merchant_order_id": merchant_order_id},
        )

        intent_url = None
        if payee_vpa:
            intent_url = (
                f"upi://pay?pa={payee_vpa}&pn={payee_name}"
                f"&am={Decimal(str(amount)):.2f}&cu=INR&tr={razorpay_order_id}&tn={merchant_order_id}"
            )

        return {
            "provider": UPIProvider.RAZORPAY,
            "merchant_order_id": razorpay_order_id,
            "razorpay_order_id": razorpay_order_id,
            "payment_id": payment.id,
            "amount": float(amount),
            "key_id": key_id,
            "intent_url": intent_url,
            "payee_vpa": payee_vpa,
            "razorpay_order_endpoint": f"{RAZORPAY_BASE_URL}/orders",
            "payload": rz_order,
        }

    def _create_generic_upi_deeplink(
        self,
        gateway: Optional[PaymentGateway],
        order: Order,
        amount: Decimal,
        customer_vpa: Optional[str],
        provider: str = "generic",
    ) -> dict:
        store = self.db.query(Store).filter(Store.id == order.store_id).first() if order.store_id else None
        payee_vpa = customer_vpa
        if not payee_vpa and gateway and isinstance(gateway.config, dict):
            payee_vpa = gateway.config.get("upi_vpa")
        if not payee_vpa and store and store.upi_id:
            payee_vpa = store.upi_id
        if not payee_vpa:
            payee_vpa = settings.SAAS_UPI_VPA

        if not payee_vpa:
            raise AppException(
                "No UPI VPA configured for store or gateway",
                status_code=503,
            )

        payee_name = (store.upi_payee_name or store.name) if store else "RetailOS"
        merchant_order_id = f"ORD_{order.id}_{uuid.uuid4().hex[:12]}"
        intent_url = (
            f"upi://pay?pa={payee_vpa}"
            f"&pn={payee_name}&am={Decimal(str(amount)):.2f}&cu=INR"
            f"&tn={merchant_order_id}"
        )

        payment = self._save_pending_payment(
            order=order,
            gateway=gateway,
            amount=amount,
            transaction_id=merchant_order_id,
            gateway_response={"provider": provider, "payee_vpa": payee_vpa},
        )

        return {
            "provider": provider,
            "merchant_order_id": merchant_order_id,
            "payment_id": payment.id,
            "amount": float(amount),
            "intent_url": intent_url,
            "payee_vpa": payee_vpa,
        }

    def _phonepe_checksum(self, payload: str, salt: str, salt_index: str | int = 1) -> str:
        combined = payload + salt
        return hashlib.sha256(combined.encode("utf-8")).hexdigest() + "###" + str(salt_index)

    def verify_phonepe_callback(
        self,
        gateway: PaymentGateway,
        payload: dict,
        *,
        x_verify: Optional[str] = None,
    ) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        salt_key = cfg.get("salt_key") or creds["api_secret"]
        salt_index = str(cfg.get("salt_index", 1))

        if not salt_key:
            raise AppException("PhonePe webhook salt_key is not configured", status_code=403)

        response = payload.get("response")
        if not response:
            raise AppException("Invalid PhonePe callback: missing response")

        # Support official PhonePe webhook: base64 response string + X-VERIFY header
        if isinstance(response, str) and x_verify:
            expected_x_verify = self._phonepe_checksum(response, salt_key, salt_index=salt_index)
            if not hmac.compare_digest(x_verify.strip().lower(), expected_x_verify.lower()):
                raise AppException("PhonePe checksum verification failed", status_code=401)
            try:
                decoded = base64.b64decode(response).decode("utf-8")
                return json.loads(decoded)
            except Exception as exc:
                raise AppException("Invalid base64 PhonePe response payload", status_code=400) from exc

        # Legacy JSON dict response + body checksum or X-VERIFY
        checksum_received = (payload.get("checksum") or x_verify or "").strip()
        if not checksum_received:
            raise AppException("Missing PhonePe callback checksum", status_code=401)

        response_str = (
            response
            if isinstance(response, str)
            else json.dumps(response, separators=(",", ":"))
        )
        expected_checksum = self._phonepe_checksum(response_str, f"{salt_key}###{salt_index}", salt_index=salt_index)
        expected_alt = self._phonepe_checksum(response_str, salt_key, salt_index=salt_index)

        if not (
            hmac.compare_digest(checksum_received.lower(), expected_checksum.lower())
            or hmac.compare_digest(checksum_received.lower(), expected_alt.lower())
        ):
            raise AppException("PhonePe checksum verification failed", status_code=401)

        if isinstance(response, str):
            try:
                decoded = base64.b64decode(response).decode("utf-8")
                return json.loads(decoded)
            except Exception:
                return {"raw": response}
        return response

    def verify_cashfree_webhook(
        self,
        gateway: PaymentGateway,
        *,
        raw_body: bytes,
        signature: Optional[str],
        timestamp: Optional[str],
    ) -> None:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        secret = (creds["webhook_secret"] or cfg.get("secret_key") or creds["api_secret"] or "").strip()
        if not secret:
            raise AppException("Cashfree webhook secret is not configured", status_code=403)
        if not signature or not timestamp:
            raise AppException("Missing Cashfree webhook signature or timestamp headers", status_code=401)

        signed_payload = timestamp.encode("utf-8") + raw_body
        expected_sig = base64.b64encode(
            hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).digest()
        ).decode("utf-8")
        if not hmac.compare_digest(expected_sig, signature.strip()):
            raise AppException("Invalid Cashfree webhook signature", status_code=401)

    def poll_payment_status(
        self,
        merchant_order_id: str,
        provider: str,
        gateway: Optional[PaymentGateway] = None,
    ) -> dict:
        if not gateway:
            gateway = (
                self.db.query(PaymentGateway)
                .filter(
                    PaymentGateway.tenant_id == self.tenant_id,
                    func.lower(PaymentGateway.provider) == provider.lower(),
                    PaymentGateway.is_active == True,
                )
                .first()
            )

        if not gateway:
            if provider == UPIProvider.RAZORPAY and settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET:
                return self._poll_razorpay_status(None, merchant_order_id)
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
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        merchant_id = cfg.get("merchant_id") or creds["merchant_id"] or creds["api_key"]
        salt_key = cfg.get("salt_key") or creds["api_secret"]
        salt_index = str(cfg.get("salt_index", 1))
        default_base = (
            PHONEPE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else PHONEPE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

        url = f"{base_url}/pg/v1/status/{merchant_id}/{merchant_order_id}"
        checksum_path = f"/pg/v1/status/{merchant_id}/{merchant_order_id}{salt_key}"
        checksum = hashlib.sha256(checksum_path.encode("utf-8")).hexdigest() + "###" + salt_index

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
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        app_id = cfg.get("app_id") or creds["api_key"]
        secret_key = cfg.get("secret_key") or creds["api_secret"]
        default_base = (
            CASHFREE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else CASHFREE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

        headers = {
            "Content-Type": "application/json",
            "x-api-version": "2023-08-01",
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

    def _poll_razorpay_status(self, gateway: Optional[PaymentGateway], merchant_order_id: str) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        key_id = (cfg.get("key_id") or creds["api_key"] or settings.RAZORPAY_KEY_ID or "").strip()
        key_secret = (cfg.get("key_secret") or creds["api_secret"] or settings.RAZORPAY_KEY_SECRET or "").strip()

        try:
            with httpx.Client(timeout=30.0, auth=(key_id, key_secret)) as client:
                resp = client.get(f"{RAZORPAY_BASE_URL}/orders/{merchant_order_id}")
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
            or_(
                Payment.transaction_id == merchant_order_id,
                Payment.gateway_transaction_id == merchant_order_id,
            ),
        ).first()

        if payment:
            return {
                "status": payment.status,
                "payment_id": payment.id,
                "transaction_id": payment.transaction_id,
                "gateway_transaction_id": payment.gateway_transaction_id,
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
        if user is not None:
            enforce_single_store_access(
                self.db,
                user,
                order.store_id,
                cross_store_msg="Access denied: order belongs to another store",
            )
        if store_id and store_id != order.store_id:
            raise AppException(
                "Access denied: order does not belong to the selected store",
                status_code=403,
            )

        self._validate_order_payable(order)

        if not customer_vpa or "@" not in customer_vpa:
            raise AppException("Valid customer VPA (UPI ID) is required for collect request")

        gateway = self._get_upi_gateway(order.store_id, provider=provider)
        if not gateway:
            raise AppException(
                f"No active {provider} gateway configured for this store",
                status_code=503,
            )

        merchant_order_id = f"COL_{order_id}_{uuid.uuid4().hex[:12]}"
        callback_base = f"{settings.APP_BASE_URL.rstrip('/')}/api/v1/payments/upi/callback"

        if provider == UPIProvider.PHONEPE:
            return self._create_phonepe_collect(gateway, order, amount, merchant_order_id, customer_vpa, callback_base)
        elif provider == UPIProvider.CASH_FREE:
            return self._create_cashfree_collect(gateway, order, amount, merchant_order_id, customer_vpa, callback_base)
        else:
            raise AppException(f"Collect request not supported for provider {provider}")

    def _create_phonepe_collect(
        self,
        gateway: PaymentGateway,
        order: Order,
        amount: Decimal,
        merchant_order_id: str,
        customer_vpa: str,
        callback_base: str,
    ) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        merchant_id = cfg.get("merchant_id") or creds["merchant_id"] or creds["api_key"]
        salt_key = cfg.get("salt_key") or creds["api_secret"]
        salt_index = str(cfg.get("salt_index", 1))
        default_base = (
            PHONEPE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else PHONEPE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

        if not merchant_id or not salt_key:
            raise AppException("PhonePe merchant_id or salt_key is not configured", status_code=503)

        callback_url = f"{callback_base}/phonepe/{merchant_order_id}"
        payload = {
            "merchantId": merchant_id,
            "merchantTransactionId": merchant_order_id,
            "merchantUserId": f"user_{order.customer_id or order.id}",
            "amount": int(Decimal(str(amount)) * 100),
            "callbackUrl": callback_url,
            "paymentInstrument": {
                "type": "UPI_COLLECT",
                "vpa": customer_vpa,
            },
        }

        payload_b64 = base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("utf-8")
        checksum = self._phonepe_checksum(payload_b64 + "/pg/v1/pay", f"{salt_key}###{salt_index}", salt_index=salt_index)
        api_endpoint = f"{base_url}/pg/v1/pay"

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    api_endpoint,
                    json={"request": payload_b64},
                    headers={
                        "Content-Type": "application/json",
                        "X-VERIFY": checksum,
                        "X-MERCHANT-ID": merchant_id,
                    },
                )
        except httpx.RequestError as exc:
            logger.error("PhonePe collect request failed: %s", exc)
            raise AppException("PhonePe gateway request failed", status_code=502)

        try:
            resp_data = resp.json()
        except Exception:
            resp_data = {"raw": resp.text[:300]}

        if resp.status_code not in (200, 201) or not resp_data.get("success", False):
            msg = resp_data.get("message") or resp.text[:200]
            logger.error("PhonePe collect error: HTTP %s %s", resp.status_code, msg)
            raise AppException(f"PhonePe collect creation failed: {msg}", status_code=502)

        payment = self._save_pending_payment(
            order=order,
            gateway=gateway,
            amount=amount,
            transaction_id=merchant_order_id,
            gateway_response=resp_data,
        )

        return {
            "provider": UPIProvider.PHONEPE,
            "merchant_order_id": merchant_order_id,
            "payment_id": payment.id,
            "status": "pending",
            "amount": float(amount),
            "payload": payload,
            "checksum": checksum,
            "api_endpoint": api_endpoint,
            "vpa": customer_vpa,
        }

    def _create_cashfree_collect(
        self,
        gateway: PaymentGateway,
        order: Order,
        amount: Decimal,
        merchant_order_id: str,
        customer_vpa: str,
        callback_base: str,
    ) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        app_id = cfg.get("app_id") or creds["api_key"]
        secret_key = cfg.get("secret_key") or creds["api_secret"]
        default_base = (
            CASHFREE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else CASHFREE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

        if not app_id or not secret_key:
            raise AppException("Cashfree app_id or secret_key is not configured", status_code=503)

        customer_phone = (
            order.customer.phone
            if getattr(order, "customer", None) and getattr(order.customer, "phone", None)
            else "9999999999"
        )
        payload = {
            "order_id": merchant_order_id,
            "order_amount": float(amount),
            "order_currency": "INR",
            "customer_details": {
                "customer_id": f"cust_{order.customer_id or order.id}",
                "customer_phone": customer_phone,
            },
            "order_meta": {
                "return_url": f"{callback_base}/cashfree/{merchant_order_id}",
                "notify_url": f"{callback_base}/cashfree",
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-version": "2023-08-01",
            "x-client-id": app_id,
            "x-client-secret": secret_key,
        }
        api_endpoint = f"{base_url}/orders"

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(api_endpoint, json=payload, headers=headers)
        except httpx.RequestError as exc:
            logger.error("Cashfree collect order request failed: %s", exc)
            raise AppException("Cashfree gateway request failed", status_code=502)

        try:
            order_data = resp.json()
        except Exception:
            order_data = {"raw": resp.text[:300]}

        if resp.status_code not in (200, 201):
            msg = order_data.get("message") or resp.text[:200]
            logger.error("Cashfree collect error: HTTP %s %s", resp.status_code, msg)
            raise AppException(f"Cashfree collect creation failed: {msg}", status_code=502)

        cf_order_id = str(order_data.get("cf_order_id") or "") or None
        payment_session_id = order_data.get("payment_session_id")
        if payment_session_id:
            session_payload = {
                "payment_session_id": payment_session_id,
                "payment_method": {"upi": {"channel": "collect", "upi_id": customer_vpa}},
            }
            try:
                with httpx.Client(timeout=30.0) as client:
                    client.post(f"{base_url}/orders/sessions", json=session_payload, headers=headers)
            except Exception as exc:
                logger.warning("Cashfree collect session call warning: %s", exc)

        payment = self._save_pending_payment(
            order=order,
            gateway=gateway,
            amount=amount,
            transaction_id=merchant_order_id,
            gateway_transaction_id=cf_order_id,
            gateway_response=order_data,
        )

        return {
            "provider": UPIProvider.CASH_FREE,
            "merchant_order_id": merchant_order_id,
            "payment_id": payment.id,
            "status": "pending",
            "payment_session_id": payment_session_id,
            "amount": float(amount),
            "payload": payload,
            "app_id": app_id,
            "api_endpoint": api_endpoint,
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

        if user is not None:
            order = self.db.query(Order).filter(
                Order.id == payment.order_id,
                Order.tenant_id == self.tenant_id,
            ).first()
            if order is not None:
                enforce_single_store_access(
                    self.db,
                    user,
                    order.store_id,
                    cross_store_msg="Access denied: payment belongs to another store",
                    not_found_msg="Payment not found",
                )

        if (payment.status or "").lower() not in ("completed", "success"):
            raise AppException("Only completed payments can be refunded")

        gateway = self.db.query(PaymentGateway).filter(
            PaymentGateway.id == payment.gateway_id
        ).first() if payment.gateway_id else None

        refund_amount = Decimal(str(amount)) if amount is not None else Decimal(str(payment.amount))
        if refund_amount > Decimal(str(payment.amount)):
            raise AppException("Refund amount cannot exceed payment amount")

        if not gateway:
            if (payment.gateway_transaction_id or "").startswith("pay_") and settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET:
                return self._refund_razorpay(payment, None, refund_amount, reason)
            raise AppException("Payment has no associated gateway for refund")

        provider = (gateway.provider or "").lower()
        if provider == UPIProvider.RAZORPAY:
            return self._refund_razorpay(payment, gateway, refund_amount, reason)
        elif provider == UPIProvider.PHONEPE:
            return self._refund_phonepe(payment, gateway, refund_amount, reason)
        elif provider == UPIProvider.CASH_FREE:
            return self._refund_cashfree(payment, gateway, refund_amount, reason)
        else:
            raise AppException(f"Refund not supported for provider {gateway.provider}")

    def _refund_razorpay(self, payment: Payment, gateway: Optional[PaymentGateway], amount: Decimal, reason: str) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        key_id = (cfg.get("key_id") or creds["api_key"] or settings.RAZORPAY_KEY_ID or "").strip()
        key_secret = (cfg.get("key_secret") or creds["api_secret"] or settings.RAZORPAY_KEY_SECRET or "").strip()
        if not payment.gateway_transaction_id:
            raise AppException("Missing Razorpay payment ID for refund", status_code=400)

        try:
            with httpx.Client(timeout=30.0, auth=(key_id, key_secret)) as client:
                resp = client.post(
                    f"{RAZORPAY_BASE_URL}/payments/{payment.gateway_transaction_id}/refund",
                    json={"amount": int(Decimal(str(amount)) * 100), "notes": {"reason": reason}},
                )
                resp.raise_for_status()
                data = resp.json()

            refund = self._record_refund(payment, amount, reason, data.get("id"))
            return {
                "success": True,
                "refund_id": data.get("id"),
                "local_refund_id": refund.id if refund else None,
                "status": data.get("status"),
            }
        except Exception as e:
            raise AppException(f"Razorpay refund failed: {str(e)}")

    def _refund_phonepe(self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        merchant_id = cfg.get("merchant_id") or creds["merchant_id"] or creds["api_key"]
        salt_key = cfg.get("salt_key") or creds["api_secret"]
        salt_index = str(cfg.get("salt_index", 1))
        default_base = (
            PHONEPE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else PHONEPE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

        refund_id = f"REF_{payment.id}_{uuid.uuid4().hex[:12]}"
        payload = {
            "merchantId": merchant_id,
            "merchantUserId": f"user_{payment.order_id}",
            "merchantTransactionId": refund_id,
            "originalTransactionId": payment.gateway_transaction_id or payment.transaction_id,
            "amount": int(Decimal(str(amount)) * 100),
        }

        payload_b64 = base64.b64encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        ).decode("utf-8")
        checksum = self._phonepe_checksum(payload_b64 + "/pg/v1/refund", salt_key, salt_index=salt_index)

        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(
                    f"{base_url}/pg/v1/refund",
                    json={"request": payload_b64},
                    headers={
                        "Content-Type": "application/json",
                        "X-VERIFY": checksum,
                        "X-MERCHANT-ID": merchant_id,
                    },
                )
                resp.raise_for_status()
                data = resp.json()

            gw_ref = (
                (data.get("data") or {}).get("transactionId")
                or (data.get("data") or {}).get("refundId")
                or (data.get("data") or {}).get("merchantTransactionId")
                or refund_id
            )
            refund = self._record_refund(payment, amount, reason, gw_ref)
            return {
                "success": True,
                "refund_id": gw_ref,
                "local_refund_id": refund.id if refund else None,
                "status": "initiated",
            }
        except Exception as e:
            raise AppException(f"PhonePe refund failed: {str(e)}")

    def _refund_cashfree(self, payment: Payment, gateway: PaymentGateway, amount: Decimal, reason: str) -> dict:
        creds = resolve_gateway_credentials(gateway)
        cfg = creds["config"]
        app_id = cfg.get("app_id") or creds["api_key"]
        secret_key = cfg.get("secret_key") or creds["api_secret"]
        default_base = (
            CASHFREE_SANDBOX_BASE_URL
            if creds["environment"] in ("SANDBOX", "TEST", "UAT")
            else CASHFREE_PROD_BASE_URL
        )
        base_url = str(cfg.get("base_url") or default_base).rstrip("/")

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
                        "x-api-version": "2023-08-01",
                        "x-client-id": app_id,
                        "x-client-secret": secret_key,
                    },
                )
                resp.raise_for_status()
                data = resp.json()

            gw_ref = data.get("refund_id") or refund_id
            refund = self._record_refund(payment, amount, reason, gw_ref)
            return {
                "success": True,
                "refund_id": gw_ref,
                "local_refund_id": refund.id if refund else None,
                "status": data.get("refund_status"),
            }
        except Exception as e:
            raise AppException(f"Cashfree refund failed: {str(e)}")

    def _record_refund(
        self,
        payment: Payment,
        amount: Decimal,
        reason: str,
        gateway_refund_id: Optional[str],
    ) -> Optional[Refund]:
        invoice = (
            self.db.query(Invoice)
            .filter(
                Invoice.order_id == payment.order_id,
                Invoice.tenant_id == self.tenant_id,
            )
            .order_by(Invoice.id.desc())
            .first()
        )
        order = (
            self.db.query(Order)
            .filter(
                Order.id == payment.order_id,
                Order.tenant_id == self.tenant_id,
            )
            .first()
        )
        if Decimal(str(amount)) >= Decimal(str(payment.amount)):
            payment.status = "refunded"
            if order is not None:
                order.payment_status = "refunded"

        refund = None
        if invoice is not None:
            refund = Refund(
                tenant_id=self.tenant_id,
                invoice_id=invoice.id,
                transaction_id=payment.id,
                refund_amount=Decimal(str(amount)),
                refund_method="upi",
                status="initiated",
                refund_reference=gateway_refund_id,
                refund_status="initiated",
                initiated_at=datetime.utcnow(),
                reason=reason,
            )
            self.db.add(refund)

        self.db.commit()
        if refund is not None:
            self.db.refresh(refund)

        self.payment_service._dispatch_payment_notifications(payment, order)
        return refund


class UPIStatusService:
    def __init__(self, db: Session, tenant_id: int):
        self.db = db
        self.tenant_id = tenant_id
        self.upi_service = UPIService(db, tenant_id)

    def get_payment_status(
        self,
        merchant_order_id: str,
        provider: Optional[str] = None,
        user=None,
    ) -> dict:
        if user is not None:
            local_payment = get_payment_by_transaction_id(self.db, self.tenant_id, merchant_order_id)
            if local_payment is not None:
                order = self.db.query(Order).filter(
                    Order.id == local_payment.order_id,
                    Order.tenant_id == self.tenant_id,
                ).first()
                if order is not None:
                    enforce_single_store_access(
                        self.db,
                        user,
                        order.store_id,
                        cross_store_msg="Access denied: payment belongs to another store",
                        not_found_msg="Payment not found",
                    )

        if provider:
            gateway = (
                self.db.query(PaymentGateway)
                .filter(
                    PaymentGateway.tenant_id == self.tenant_id,
                    func.lower(PaymentGateway.provider) == provider.lower(),
                    PaymentGateway.is_active == True,
                )
                .first()
            )
            return self.upi_service.poll_payment_status(merchant_order_id, provider, gateway)
        else:
            for prov in [UPIProvider.PHONEPE, UPIProvider.CASH_FREE, UPIProvider.RAZORPAY]:
                gateway = (
                    self.db.query(PaymentGateway)
                    .filter(
                        PaymentGateway.tenant_id == self.tenant_id,
                        func.lower(PaymentGateway.provider) == prov.lower(),
                        PaymentGateway.is_active == True,
                    )
                    .first()
                )
                if gateway or (prov == UPIProvider.RAZORPAY and settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET):
                    result = self.upi_service.poll_payment_status(merchant_order_id, prov, gateway)
                    if result.get("status") not in ("not_found", "error"):
                        return result
            return self.upi_service._check_local_payment_status(merchant_order_id)

    def get_payment_status_by_local_id(self, payment_id: int, user=None) -> dict:
        payment = self.db.query(Payment).filter(
            Payment.id == payment_id,
            Payment.tenant_id == self.tenant_id,
        ).first()
        if not payment:
            raise NotFoundException("Payment not found")
        if user is not None:
            order = self.db.query(Order).filter(
                Order.id == payment.order_id,
                Order.tenant_id == self.tenant_id,
            ).first()
            if order is not None:
                enforce_single_store_access(
                    self.db,
                    user,
                    order.store_id,
                    cross_store_msg="Access denied: payment belongs to another store",
                    not_found_msg="Payment not found",
                )
        return {
            "status": payment.status,
            "payment_id": payment.id,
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