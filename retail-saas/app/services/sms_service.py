from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Optional
from urllib.parse import urlencode

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.core.secrets import decrypt_secret, encrypt_secret
from app.core.security import enforce_single_store_access, resolve_effective_store_id
from app.models.customer import Customer, CustomerCommunication
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.sms import SMSMessage, SMSSetting
from app.models.store import Store
from app.services.sms_provider import (
    SMSProviderError,
    SMSRetryableError,
    get_sms_provider,
)
from app.utils.pagination import compute_total_pages
from app.utils.public_links import create_public_invoice_token


class SMSService:
    def __init__(self, db: Session):
        self.db = db

    def _is_real_session(self) -> bool:
        return isinstance(self.db, Session)

    def _get_setting_row(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> Optional[SMSSetting]:
        if not self._is_real_session():
            return None
        if store_id is not None:
            store_row = (
                self.db.query(SMSSetting)
                .filter(
                    SMSSetting.tenant_id == tenant_id,
                    SMSSetting.store_id == store_id,
                )
                .first()
            )
            if store_row is not None:
                return store_row
        return (
            self.db.query(SMSSetting)
            .filter(
                SMSSetting.tenant_id == tenant_id,
                SMSSetting.store_id.is_(None),
            )
            .order_by(SMSSetting.id.asc())
            .first()
        )

    def _resolve_provider_and_overrides(
        self,
        tenant_id: Optional[int],
        store_id: Optional[int] = None,
        *,
        for_invoice: bool = True,
        message_type: str = "invoice",
    ) -> tuple[str, dict[str, Any]]:
        settings = get_settings()
        default_provider = (
            getattr(settings, "INVOICE_SMS_PROVIDER", "mock")
            if for_invoice
            else getattr(settings, "SMS_PROVIDER", "mock")
        ).lower()

        row = self._get_setting_row(tenant_id, store_id) if tenant_id is not None else None
        event_env_map = {
            "order_confirmation": "SMS_ORDER_DLT_TEMPLATE_ID",
            "payment_confirmation": "SMS_PAYMENT_DLT_TEMPLATE_ID",
            "delivery_update": "SMS_DELIVERY_DLT_TEMPLATE_ID",
            "return_update": "SMS_RETURN_DLT_TEMPLATE_ID",
            "khata_reminder": "SMS_KHATA_DLT_TEMPLATE_ID",
        }
        event_row_attr_map = {
            "invoice": "dlt_invoice_template_id",
            "otp": "dlt_otp_template_id",
            "order_confirmation": "dlt_order_template_id",
            "payment_confirmation": "dlt_payment_template_id",
            "delivery_update": "dlt_delivery_template_id",
            "return_update": "dlt_return_template_id",
            "khata_reminder": "dlt_khata_template_id",
        }

        if row is None:
            env_overrides: dict[str, Any] = {}
            env_key = event_env_map.get(message_type)
            env_tpl = getattr(settings, env_key, "") if env_key else ""
            if env_tpl:
                env_overrides["SMS_DLT_TEMPLATE_ID"] = env_tpl
            elif message_type != "invoice" and getattr(settings, "SMS_GENERAL_DLT_TEMPLATE_ID", ""):
                env_overrides["SMS_DLT_TEMPLATE_ID"] = settings.SMS_GENERAL_DLT_TEMPLATE_ID
            return default_provider, env_overrides

        provider_name = (row.provider or default_provider).strip().lower()
        overrides: dict[str, Any] = {}
        if row.twilio_account_sid:
            overrides["TWILIO_ACCOUNT_SID"] = row.twilio_account_sid
        twilio_token = decrypt_secret(row.twilio_auth_token)
        if twilio_token:
            overrides["TWILIO_AUTH_TOKEN"] = twilio_token
        if row.twilio_messaging_service_sid:
            overrides["TWILIO_MESSAGING_SERVICE_SID"] = row.twilio_messaging_service_sid
        if row.sender_id:
            if provider_name == "twilio":
                overrides["TWILIO_FROM_NUMBER"] = row.sender_id
            else:
                overrides["SMS_SENDER_ID"] = row.sender_id
        exo_key = decrypt_secret(row.exotel_api_key)
        if exo_key:
            overrides["SMS_API_KEY"] = exo_key
        exo_secret = decrypt_secret(row.exotel_api_secret)
        if exo_secret:
            overrides["SMS_API_SECRET"] = exo_secret
        if row.exotel_account_sid:
            overrides["SMS_ACCOUNT_SID"] = row.exotel_account_sid
        if row.exotel_base_url:
            overrides["SMS_BASE_URL"] = row.exotel_base_url
        if row.dlt_entity_id:
            overrides["SMS_DLT_ENTITY_ID"] = row.dlt_entity_id

        event_attr = event_row_attr_map.get(message_type)
        resolved_tpl = getattr(row, event_attr, None) if event_attr else None
        if not resolved_tpl and message_type != "otp":
            resolved_tpl = row.dlt_general_template_id
        if resolved_tpl:
            overrides["SMS_DLT_TEMPLATE_ID"] = resolved_tpl
        else:
            env_key = event_env_map.get(message_type)
            env_tpl = getattr(settings, env_key, "") if env_key else ""
            if env_tpl:
                overrides["SMS_DLT_TEMPLATE_ID"] = env_tpl
            elif message_type != "invoice" and getattr(settings, "SMS_GENERAL_DLT_TEMPLATE_ID", ""):
                overrides["SMS_DLT_TEMPLATE_ID"] = settings.SMS_GENERAL_DLT_TEMPLATE_ID

        if row.dlt_otp_template_id:
            overrides["SMS_OTP_DLT_TEMPLATE_ID"] = row.dlt_otp_template_id

        return provider_name, overrides

    def is_automation_enabled(
        self,
        tenant_id: int,
        feature: str,
        store_id: Optional[int] = None,
    ) -> bool:
        row = self._get_setting_row(tenant_id, store_id)
        if row is None:
            if feature == "auto_send_invoice":
                return bool(getattr(get_settings(), "SMS_AUTO_SEND_INVOICES", False))
            return False
        if not row.is_enabled:
            return False
        return bool(getattr(row, feature, False))

    def get_effective_settings(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict[str, Any]:
        settings = get_settings()
        row = self._get_setting_row(tenant_id, store_id)
        if row is None:
            provider = str(getattr(settings, "INVOICE_SMS_PROVIDER", "mock") or "mock").lower()
            return {
                "id": None,
                "tenant_id": tenant_id,
                "store_id": store_id,
                "provider": provider,
                "is_enabled": True,
                "auto_send_invoice": bool(getattr(settings, "SMS_AUTO_SEND_INVOICES", False)),
                "auto_send_order_confirm": False,
                "auto_send_payment_confirm": False,
                "auto_send_khata_reminder": False,
                "auto_send_delivery": False,
                "auto_send_return": False,
                "sender_id": getattr(settings, "TWILIO_FROM_NUMBER", "") or getattr(settings, "SMS_SENDER_ID", "") or None,
                "twilio_account_sid": getattr(settings, "TWILIO_ACCOUNT_SID", "") or None,
                "twilio_messaging_service_sid": getattr(settings, "TWILIO_MESSAGING_SERVICE_SID", "") or None,
                "has_twilio_auth_token": bool(getattr(settings, "TWILIO_AUTH_TOKEN", "")),
                "exotel_account_sid": getattr(settings, "SMS_ACCOUNT_SID", "") or None,
                "exotel_base_url": getattr(settings, "SMS_BASE_URL", "") or None,
                "has_exotel_credentials": bool(
                    getattr(settings, "SMS_API_KEY", "") and getattr(settings, "SMS_API_SECRET", "")
                ),
                "dlt_entity_id": getattr(settings, "SMS_DLT_ENTITY_ID", "") or None,
                "dlt_invoice_template_id": getattr(settings, "SMS_DLT_TEMPLATE_ID", "") or None,
                "dlt_otp_template_id": getattr(settings, "SMS_OTP_DLT_TEMPLATE_ID", "") or None,
                "dlt_general_template_id": getattr(settings, "SMS_GENERAL_DLT_TEMPLATE_ID", "") or None,
                "dlt_order_template_id": getattr(settings, "SMS_ORDER_DLT_TEMPLATE_ID", "") or None,
                "dlt_payment_template_id": getattr(settings, "SMS_PAYMENT_DLT_TEMPLATE_ID", "") or None,
                "dlt_delivery_template_id": getattr(settings, "SMS_DELIVERY_DLT_TEMPLATE_ID", "") or None,
                "dlt_return_template_id": getattr(settings, "SMS_RETURN_DLT_TEMPLATE_ID", "") or None,
                "dlt_khata_template_id": getattr(settings, "SMS_KHATA_DLT_TEMPLATE_ID", "") or None,
                "khata_min_balance": Decimal("100.00"),
                "source": "env_default",
                "updated_at": None,
            }

        provider = (row.provider or getattr(settings, "INVOICE_SMS_PROVIDER", "mock") or "mock").lower()
        return {
            "id": row.id,
            "tenant_id": row.tenant_id,
            "store_id": row.store_id,
            "provider": provider,
            "is_enabled": row.is_enabled,
            "auto_send_invoice": row.auto_send_invoice,
            "auto_send_order_confirm": row.auto_send_order_confirm,
            "auto_send_payment_confirm": row.auto_send_payment_confirm,
            "auto_send_khata_reminder": row.auto_send_khata_reminder,
            "auto_send_delivery": row.auto_send_delivery,
            "auto_send_return": row.auto_send_return,
            "sender_id": row.sender_id,
            "twilio_account_sid": row.twilio_account_sid,
            "twilio_messaging_service_sid": row.twilio_messaging_service_sid,
            "has_twilio_auth_token": bool(decrypt_secret(row.twilio_auth_token)),
            "exotel_account_sid": row.exotel_account_sid,
            "exotel_base_url": row.exotel_base_url,
            "has_exotel_credentials": bool(
                decrypt_secret(row.exotel_api_key) and decrypt_secret(row.exotel_api_secret)
            ),
            "dlt_entity_id": row.dlt_entity_id,
            "dlt_invoice_template_id": row.dlt_invoice_template_id,
            "dlt_otp_template_id": row.dlt_otp_template_id,
            "dlt_general_template_id": row.dlt_general_template_id,
            "dlt_order_template_id": getattr(row, "dlt_order_template_id", None),
            "dlt_payment_template_id": getattr(row, "dlt_payment_template_id", None),
            "dlt_delivery_template_id": getattr(row, "dlt_delivery_template_id", None),
            "dlt_return_template_id": getattr(row, "dlt_return_template_id", None),
            "dlt_khata_template_id": getattr(row, "dlt_khata_template_id", None),
            "khata_min_balance": row.khata_min_balance,
            "source": "store_override" if row.store_id is not None else "tenant_setting",
            "updated_at": row.updated_at,
        }

    def update_settings(
        self,
        tenant_id: int,
        data: Any,
        store_id: Optional[int] = None,
    ) -> dict[str, Any]:
        target_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        if target_store_id is not None:
            store = (
                self.db.query(Store)
                .filter(Store.id == target_store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not store:
                raise NotFoundException("Store not found")

        query = self.db.query(SMSSetting).filter(SMSSetting.tenant_id == tenant_id)
        if target_store_id is not None:
            row = query.filter(SMSSetting.store_id == target_store_id).first()
        else:
            row = query.filter(SMSSetting.store_id.is_(None)).first()

        if row is None:
            row = SMSSetting(
                tenant_id=tenant_id,
                store_id=target_store_id,
            )
            self.db.add(row)

        updates = data.model_dump(exclude_unset=True)
        updates.pop("store_id", None)
        secret_fields = {"twilio_auth_token", "exotel_api_key", "exotel_api_secret"}
        for key, value in updates.items():
            if key in secret_fields:
                setattr(row, key, encrypt_secret(value))
            else:
                setattr(row, key, value)

        self.db.commit()
        self.db.refresh(row)
        return self.get_effective_settings(tenant_id, store_id=target_store_id)

    def enforce_invoice_cooldown(
        self,
        tenant_id: int,
        invoice_id: int,
        cooldown_seconds: int = 60,
    ) -> None:
        if not self._is_real_session() or cooldown_seconds <= 0:
            return
        cutoff = datetime.utcnow() - timedelta(seconds=cooldown_seconds)
        recent = (
            self.db.query(SMSMessage.id)
            .filter(
                SMSMessage.tenant_id == tenant_id,
                SMSMessage.invoice_id == invoice_id,
                SMSMessage.message_type == "invoice",
                SMSMessage.status.in_(["PENDING", "SENT", "DELIVERED"]),
                SMSMessage.created_at >= cutoff,
            )
            .first()
        )
        if recent is not None:
            raise ConflictException(
                f"An invoice SMS was already sent within the last {cooldown_seconds} seconds. "
                "Pass force=true to resend."
            )

    def _recent_duplicate(
        self,
        tenant_id: int,
        *,
        message_type: str,
        cooldown_seconds: int = 60,
        phone: Optional[str] = None,
        message_text: Optional[str] = None,
        order_id: Optional[int] = None,
        customer_id: Optional[int] = None,
    ) -> bool:
        if not self._is_real_session() or cooldown_seconds <= 0:
            return False
        cutoff = datetime.utcnow() - timedelta(seconds=cooldown_seconds)
        query = self.db.query(SMSMessage.id).filter(
            SMSMessage.tenant_id == tenant_id,
            SMSMessage.message_type == message_type,
            SMSMessage.status.in_(["PENDING", "SENT", "DELIVERED"]),
            SMSMessage.created_at >= cutoff,
        )
        if phone:
            query = query.filter(SMSMessage.recipient_phone == phone)
        if message_text is not None:
            query = query.filter(SMSMessage.message == message_text)
        if order_id is not None:
            query = query.filter(SMSMessage.order_id == order_id)
        if customer_id is not None:
            query = query.filter(SMSMessage.customer_id == customer_id)
        return query.first() is not None

    def get_otp_provider(self, tenant_id: Optional[int] = None):
        """Return the OTP provider using tenant SMS settings when a tenant row exists."""
        parsed_tenant_id: Optional[int] = None
        if tenant_id is not None and str(tenant_id).strip().isdigit():
            parsed_tenant_id = int(str(tenant_id).strip())
        provider_name, overrides = self._resolve_provider_and_overrides(
            parsed_tenant_id,
            None,
            for_invoice=False,
            message_type="otp",
        )
        return get_sms_provider(provider_name, overrides or None)

    @staticmethod
    def _format_khata_reminder_message(customer_name: str, due: Decimal) -> str:
        return (
            f"Dear {customer_name.strip()}, gentle reminder of your outstanding Khata balance "
            f"of Rs. {due:.2f}. Please settle at your convenience. Thank you!"
        )

    def create_invoice_message(self, invoice: Invoice) -> SMSMessage:
        if self._is_real_session():
            row = self._get_setting_row(invoice.tenant_id, getattr(invoice, "store_id", None))
            if row is not None and not row.is_enabled:
                raise AppException(
                    "SMS delivery is disabled for this store/organization",
                    status_code=400,
                )

        if invoice.order is None or invoice.order.customer is None:
            raise AppException(
                "Invoice has no customer to receive an SMS",
                status_code=422,
            )

        customer = invoice.order.customer
        if (customer.status or "").lower() != "active":
            raise AppException(
                f"Cannot send SMS to {customer.status} customer",
                status_code=422,
            )
        if customer.sms_opt_in is False:
            raise AppException(
                "Customer has opted out of SMS communications",
                status_code=422,
            )
        if not customer.phone:
            raise AppException(
                "Customer does not have a valid phone number",
                status_code=422,
            )

        settings = get_settings()
        token = create_public_invoice_token(invoice.id, invoice.tenant_id)
        query = urlencode({"token": token})
        public_api_url = settings.SMS_PUBLIC_API_URL or settings.APP_BASE_URL
        bill_url = (
            f"{public_api_url.rstrip('/')}"
            f"{settings.API_V1_PREFIX}/invoices/{invoice.id}/public-pdf?{query}"
        )
        payment_status = (
            (invoice.order.payment_status or invoice.status or "pending")
            .replace("_", " ")
            .title()
        )
        amount = Decimal(str(invoice.total_amount or 0))
        message = (
            f"Dear {customer.name.strip()}, invoice {invoice.invoice_number} "
            f"is generated. Total: Rs. {amount:.2f}. "
            f"Payment status: {payment_status}. Bill: {bill_url} "
            "Thank you for shopping with us!"
        )

        provider_name, overrides = self._resolve_provider_and_overrides(
            getattr(invoice, "tenant_id", None),
            getattr(invoice, "store_id", None),
            for_invoice=True,
            message_type="invoice",
        )

        return SMSMessage(
            tenant_id=invoice.tenant_id,
            store_id=invoice.store_id,
            customer_id=customer.id,
            invoice_id=invoice.id,
            order_id=getattr(invoice, "order_id", None),
            message_type="invoice",
            dlt_template_id=overrides.get("SMS_DLT_TEMPLATE_ID") or None,
            recipient_phone=customer.phone,
            message=message,
            provider=provider_name,
            status="PENDING",
        )

    def _dispatch_message_record(
        self,
        message: SMSMessage,
        *,
        raise_on_queue_error: bool = True,
        force_sync_mock: bool = True,
    ) -> SMSMessage:
        if message.provider == "mock" and force_sync_mock:
            self.send_message(message.id)
            return message

        try:
            from app.tasks.sms_tasks import send_sms_message_task

            send_sms_message_task.delay(message.id)
        except Exception as exc:
            message.status = "FAILED"
            message.error_message = "Could not queue SMS delivery"
            self._sync_linked_communication(message, "FAILED")
            self.db.commit()
            if raise_on_queue_error:
                raise AppException(
                    "Could not queue SMS delivery",
                    status_code=503,
                ) from exc

        return message

    def queue_invoice_sms(self, invoice: Invoice) -> SMSMessage:
        message = self.create_invoice_message(invoice)
        self.db.add(message)
        self.db.commit()
        self.db.refresh(message)
        return self._dispatch_message_record(message)

    def queue_custom_sms(
        self,
        tenant_id: int,
        phone: str,
        message_text: str,
        *,
        store_id: Optional[int] = None,
        customer_id: Optional[int] = None,
        order_id: Optional[int] = None,
        invoice_id: Optional[int] = None,
        communication_id: Optional[int] = None,
        message_type: str = "custom",
        dlt_template_id: Optional[str] = None,
        raise_on_queue_error: bool = True,
        force_sync: bool = False,
        enforce_cooldown: bool = False,
        force: bool = False,
        cooldown_seconds: int = 60,
    ) -> SMSMessage:
        if not phone or not str(phone).strip():
            raise AppException("Recipient phone number is required", status_code=422)

        normalized_phone = str(phone).strip()
        normalized_text = message_text.strip()
        if (
            enforce_cooldown
            and not force
            and self._recent_duplicate(
                tenant_id,
                message_type=message_type,
                phone=normalized_phone,
                message_text=normalized_text,
                cooldown_seconds=cooldown_seconds,
            )
        ):
            raise ConflictException(
                f"An identical {message_type.replace('_', ' ')} SMS was already sent to this number "
                f"within the last {cooldown_seconds} seconds. Pass force=true to resend."
            )

        row = self._get_setting_row(tenant_id, store_id)
        if row is not None and not row.is_enabled:
            raise AppException("SMS delivery is disabled for this store/organization", status_code=400)

        provider_name, overrides = self._resolve_provider_and_overrides(
            tenant_id,
            store_id,
            for_invoice=True,
            message_type=message_type,
        )
        effective_template = (dlt_template_id or "").strip() or overrides.get("SMS_DLT_TEMPLATE_ID") or None

        msg = SMSMessage(
            tenant_id=tenant_id,
            store_id=store_id,
            customer_id=customer_id,
            invoice_id=invoice_id,
            order_id=order_id,
            communication_id=communication_id,
            message_type=message_type,
            dlt_template_id=effective_template,
            recipient_phone=normalized_phone,
            message=normalized_text,
            provider=provider_name,
            status="PENDING",
        )
        self.db.add(msg)
        self.db.commit()
        self.db.refresh(msg)

        if force_sync:
            self.send_message(msg.id)
            return msg

        return self._dispatch_message_record(
            msg,
            raise_on_queue_error=raise_on_queue_error,
            force_sync_mock=True,
        )

    def send_custom_sms(
        self,
        tenant_id: int,
        payload: Any,
        user: Optional[Any] = None,
        force: bool = False,
    ) -> SMSMessage:
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                getattr(payload, "store_id", None),
                cross_store_msg="Access denied: cannot send SMS for another store",
            )
            if user is not None
            else getattr(payload, "store_id", None)
        )

        target_phone = getattr(payload, "phone", None)
        customer_id = getattr(payload, "customer_id", None)
        if customer_id is not None:
            from app.services.customer_service import CustomerService

            customer = CustomerService(self.db).get_customer(
                tenant_id,
                customer_id,
                user=user,
                store_id=effective_store_id,
            )
            if (customer.status or "").lower() != "active":
                raise AppException(f"Cannot send SMS to {customer.status} customer", status_code=422)
            if customer.sms_opt_in is False:
                raise AppException("Customer has opted out of SMS communications", status_code=422)
            if not customer.phone:
                raise AppException("Customer does not have a valid phone number", status_code=422)
            target_phone = target_phone or customer.phone

        return self.queue_custom_sms(
            tenant_id=tenant_id,
            phone=target_phone,
            message_text=payload.message,
            store_id=effective_store_id,
            customer_id=customer_id,
            message_type=getattr(payload, "message_type", "custom"),
            dlt_template_id=getattr(payload, "dlt_template_id", None),
            enforce_cooldown=True,
            force=force,
        )

    def _sync_linked_communication(
        self,
        message: SMSMessage,
        comm_status: str,
    ) -> None:
        if not self._is_real_session():
            return
        comm_id = getattr(message, "communication_id", None)
        if not comm_id:
            return
        comm = (
            self.db.query(CustomerCommunication)
            .filter(CustomerCommunication.id == comm_id)
            .first()
        )
        if comm is not None:
            comm.delivery_status = comm_status

    def send_message(self, message_id: int) -> dict:
        message = (
            self.db.query(SMSMessage)
            .filter(SMSMessage.id == message_id)
            .first()
        )
        if not message:
            raise NotFoundException("SMS message not found")
        if message.status in ("SENT", "DELIVERED"):
            return {"status": message.status.lower(), "message_id": message.id}

        message.attempt_count += 1
        self.db.commit()

        overrides: dict[str, Any] = {}
        if self._is_real_session() and getattr(message, "tenant_id", None) is not None:
            _, overrides = self._resolve_provider_and_overrides(
                message.tenant_id,
                getattr(message, "store_id", None),
                for_invoice=True,
                message_type=getattr(message, "message_type", "invoice"),
            )

        try:
            provider = (
                get_sms_provider(message.provider, config_overrides=overrides)
                if overrides
                else get_sms_provider(message.provider)
            )
            dlt_tpl = getattr(message, "dlt_template_id", None)
            if dlt_tpl:
                result = provider.send_message(
                    message.recipient_phone,
                    message.message,
                    dlt_template_id=dlt_tpl,
                )
            else:
                result = provider.send_message(
                    message.recipient_phone,
                    message.message,
                )
        except SMSRetryableError as exc:
            message.error_message = str(exc)[:2000]
            self.db.commit()
            raise
        except SMSProviderError as exc:
            message.status = "FAILED"
            message.error_message = str(exc)[:2000]
            self._sync_linked_communication(message, "FAILED")
            self.db.commit()
            raise

        self.db.refresh(message)
        provider_status = str(result.get("status", "queued")).lower()
        message.provider_message_id = result.get("provider_message_id")
        message.error_message = None
        if message.status not in {"DELIVERED", "FAILED"}:
            if provider_status == "delivered":
                message.status = "DELIVERED"
                message.delivered_at = datetime.utcnow()
                message.sent_at = message.sent_at or message.delivered_at
                self._sync_linked_communication(message, "SENT")
            elif provider_status in {"failed", "undelivered", "canceled"}:
                message.status = "FAILED"
                message.error_message = provider_status
                self._sync_linked_communication(message, "FAILED")
            else:
                message.status = "SENT"
                message.sent_at = datetime.utcnow()
                self._sync_linked_communication(message, "SENT")
        self.db.commit()

        return {
            "status": message.status.lower(),
            "message_id": message.id,
            "provider_message_id": message.provider_message_id,
        }

    def get_message(
        self,
        tenant_id: int,
        message_id: int,
        user: Optional[Any] = None,
    ) -> SMSMessage:
        message = (
            self.db.query(SMSMessage)
            .filter(SMSMessage.id == message_id, SMSMessage.tenant_id == tenant_id)
            .first()
        )
        if not message:
            raise NotFoundException("SMS message not found")
        if user is not None and message.store_id is not None:
            enforce_single_store_access(
                self.db,
                user,
                message.store_id,
                cross_store_msg="Access denied: SMS belongs to another store",
                not_found_msg="SMS message not found",
            )
        return message

    def retry_message(
        self,
        tenant_id: int,
        message_id: int,
        user: Optional[Any] = None,
    ) -> SMSMessage:
        message = self.get_message(tenant_id, message_id, user=user)
        if message.status in ("SENT", "DELIVERED"):
            raise ConflictException(
                f"SMS message {message.id} is already '{message.status}' and cannot be retried"
            )
        message.status = "PENDING"
        message.error_message = None
        self._sync_linked_communication(message, "PENDING")
        self.db.commit()
        self.db.refresh(message)
        return self._dispatch_message_record(message)

    def send_test_sms(
        self,
        tenant_id: int,
        phone: str,
        store_id: Optional[int] = None,
        message_text: Optional[str] = None,
        user: Optional[Any] = None,
    ) -> dict[str, Any]:
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot test SMS for another store",
            )
            if user is not None
            else store_id
        )
        body = (message_text or "Test SMS from Retail-OS: SMS configuration is working.").strip()
        msg = self.queue_custom_sms(
            tenant_id=tenant_id,
            phone=phone,
            message_text=body,
            store_id=effective_store_id,
            message_type="test",
            force_sync=True,
        )
        self.db.refresh(msg)
        return {
            "success": msg.status != "FAILED",
            "provider": msg.provider,
            "sms_message_id": msg.id,
            "status": msg.status,
            "provider_message_id": msg.provider_message_id,
            "message": f"Test SMS {msg.status.lower()} via {msg.provider}",
        }

    def send_khata_reminder(
        self,
        tenant_id: int,
        customer_id: int,
        store_id: Optional[int] = None,
        custom_message: Optional[str] = None,
        user: Optional[Any] = None,
    ) -> SMSMessage:
        from app.services.customer_service import CustomerService

        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot send Khata reminder for another store",
            )
            if user is not None
            else store_id
        )
        customer = CustomerService(self.db).get_customer(
            tenant_id,
            customer_id,
            user=user,
            store_id=effective_store_id,
        )
        if (customer.status or "").lower() != "active":
            raise AppException(f"Cannot send SMS to {customer.status} customer", status_code=422)
        if customer.sms_opt_in is False:
            raise AppException("Customer has opted out of SMS communications", status_code=422)
        if not customer.phone:
            raise AppException("Customer does not have a valid phone number", status_code=422)

        due = Decimal(str(customer.outstanding_balance or 0))
        if due <= Decimal("0.00") and not custom_message:
            raise AppException("Customer has no outstanding Khata balance", status_code=422)

        body = (
            custom_message.strip()
            if custom_message and custom_message.strip()
            else self._format_khata_reminder_message(customer.name, due)
        )
        return self.queue_custom_sms(
            tenant_id=tenant_id,
            phone=customer.phone,
            message_text=body,
            store_id=effective_store_id,
            customer_id=customer.id,
            message_type="khata_reminder",
        )

    def broadcast_khata_reminders(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        min_balance: Optional[Decimal] = None,
        user: Optional[Any] = None,
        async_mode: bool = False,
    ) -> dict[str, Any]:
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot broadcast Khata reminders for another store",
            )
            if user is not None
            else store_id
        )
        if async_mode:
            from app.tasks.sms_tasks import broadcast_khata_sms_reminders_task

            try:
                task = broadcast_khata_sms_reminders_task.delay(
                    tenant_id=tenant_id,
                    store_id=effective_store_id,
                    min_balance=str(min_balance) if min_balance is not None else None,
                )
            except Exception as exc:
                raise AppException(
                    "Could not queue Khata SMS broadcast task",
                    status_code=503,
                ) from exc
            return {
                "success": True,
                "status": "queued",
                "task_id": task.id,
                "total_eligible": 0,
                "queued_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "message": "Khata SMS broadcast task queued for background processing",
            }
        eff_cfg = self.get_effective_settings(tenant_id, store_id=effective_store_id)
        threshold = min_balance if min_balance is not None else Decimal(str(eff_cfg["khata_min_balance"]))

        query = self.db.query(Customer).filter(
            Customer.tenant_id == tenant_id,
            Customer.status == "active",
            Customer.outstanding_balance >= threshold,
        )
        if effective_store_id is not None:
            from app.services.customer_service import CustomerService

            query = query.filter(
                Customer.id.in_(
                    CustomerService(self.db)._store_customer_subquery(tenant_id, effective_store_id)
                )
            )
        customers = query.all()

        queued_count = 0
        skipped_count = 0
        failed_count = 0
        for cust in customers:
            if cust.sms_opt_in is False or not cust.phone:
                skipped_count += 1
                continue
            try:
                due = Decimal(str(cust.outstanding_balance or 0))
                body = self._format_khata_reminder_message(cust.name, due)
                self.queue_custom_sms(
                    tenant_id=tenant_id,
                    phone=cust.phone,
                    message_text=body,
                    store_id=effective_store_id,
                    customer_id=cust.id,
                    message_type="khata_reminder",
                    raise_on_queue_error=False,
                )
                queued_count += 1
            except Exception:
                failed_count += 1

        return {
            "success": True,
            "total_eligible": len(customers),
            "queued_count": queued_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "message": f"Processed {len(customers)} Khata customers: {queued_count} queued, {skipped_count} skipped, {failed_count} failed",
        }

    def run_scheduled_khata_reminders(self, cooldown_hours: int = 24) -> dict[str, Any]:
        """Dispatch automatic Khata reminders for tenants/stores with auto_send_khata_reminder enabled."""
        if not self._is_real_session():
            return {
                "processed_settings": 0,
                "total_eligible": 0,
                "queued_count": 0,
                "skipped_cooldown": 0,
                "skipped_opt_out": 0,
                "failed_count": 0,
            }

        from app.services.customer_service import CustomerService

        all_settings = self.db.query(SMSSetting).all()
        store_overrides: dict[tuple[int, int], SMSSetting] = {
            (row.tenant_id, row.store_id): row
            for row in all_settings
            if row.store_id is not None
        }
        active_targets = [
            row
            for row in all_settings
            if row.is_enabled and row.auto_send_khata_reminder
        ]

        total_eligible = 0
        queued_count = 0
        skipped_cooldown = 0
        skipped_opt_out = 0
        failed_count = 0
        cooldown_seconds = max(0, cooldown_hours) * 3600

        for setting in active_targets:
            threshold = Decimal(str(setting.khata_min_balance or Decimal("100.00")))
            query = self.db.query(Customer).filter(
                Customer.tenant_id == setting.tenant_id,
                Customer.status == "active",
                Customer.outstanding_balance >= threshold,
            )
            if setting.store_id is not None:
                query = query.filter(
                    Customer.id.in_(
                        CustomerService(self.db)._store_customer_subquery(
                            setting.tenant_id,
                            setting.store_id,
                        )
                    )
                )

            customers = query.all()
            for cust in customers:
                cust_store_id = getattr(cust, "store_id", None)
                if setting.store_id is None and cust_store_id is not None:
                    override = store_overrides.get((setting.tenant_id, cust_store_id))
                    if override is not None:
                        # Store has an explicit override (handled by its own setting row if enabled)
                        continue

                total_eligible += 1
                if cust.sms_opt_in is False or not cust.phone:
                    skipped_opt_out += 1
                    continue

                if cooldown_seconds > 0 and self._recent_duplicate(
                    setting.tenant_id,
                    message_type="khata_reminder",
                    customer_id=cust.id,
                    cooldown_seconds=cooldown_seconds,
                ):
                    skipped_cooldown += 1
                    continue

                target_store_id = setting.store_id if setting.store_id is not None else cust_store_id
                try:
                    due = Decimal(str(cust.outstanding_balance or 0))
                    self.queue_custom_sms(
                        tenant_id=setting.tenant_id,
                        phone=cust.phone,
                        message_text=self._format_khata_reminder_message(cust.name, due),
                        store_id=target_store_id,
                        customer_id=cust.id,
                        message_type="khata_reminder",
                        raise_on_queue_error=False,
                    )
                    queued_count += 1
                except Exception:
                    failed_count += 1

        return {
            "processed_settings": len(active_targets),
            "total_eligible": total_eligible,
            "queued_count": queued_count,
            "skipped_cooldown": skipped_cooldown,
            "skipped_opt_out": skipped_opt_out,
            "failed_count": failed_count,
        }

    def _get_eligible_customer_phone(
        self,
        tenant_id: int,
        customer_id: Optional[int],
        phone: Optional[str] = None,
    ) -> Optional[str]:
        resolved_phone = (phone or "").strip() or None
        if customer_id is not None and self._is_real_session():
            cust = (
                self.db.query(Customer)
                .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
                .first()
            )
            if cust:
                if cust.sms_opt_in is False or (cust.status or "").lower() != "active":
                    return None
                if not resolved_phone and cust.phone:
                    resolved_phone = cust.phone.strip()
        return resolved_phone

    def send_order_confirmation_sms(
        self,
        *,
        tenant_id: int,
        store_id: Optional[int],
        customer_id: Optional[int],
        order_id: int,
        order_number: str,
        total_amount: Any,
        phone: Optional[str],
        store_name: str = "Retail Store",
    ) -> Optional[SMSMessage]:
        target_phone = self._get_eligible_customer_phone(tenant_id, customer_id, phone)
        if not target_phone:
            return None

        amt = Decimal(str(total_amount or 0))
        body = (
            f"Thank you for your order #{order_number} at {store_name}! "
            f"Total: Rs. {amt:.2f}. We are preparing your order."
        )
        return self.queue_custom_sms(
            tenant_id=tenant_id,
            phone=target_phone,
            message_text=body,
            store_id=store_id,
            customer_id=customer_id,
            order_id=order_id,
            message_type="order_confirmation",
            raise_on_queue_error=False,
        )

    def send_payment_confirmation_sms(
        self,
        *,
        tenant_id: int,
        store_id: Optional[int],
        customer_id: Optional[int],
        order_id: int,
        order_number: str,
        amount: Any,
        phone: Optional[str],
    ) -> Optional[SMSMessage]:
        target_phone = self._get_eligible_customer_phone(tenant_id, customer_id, phone)
        if not target_phone:
            return None

        amt = Decimal(str(amount or 0))
        body = (
            f"Payment received for order #{order_number}. "
            f"Amount: Rs. {amt:.2f}. Thank you for shopping with us!"
        )
        return self.queue_custom_sms(
            tenant_id=tenant_id,
            phone=target_phone,
            message_text=body,
            store_id=store_id,
            customer_id=customer_id,
            order_id=order_id,
            message_type="payment_confirmation",
            raise_on_queue_error=False,
        )

    def send_delivery_status_sms(
        self,
        *,
        tenant_id: int,
        store_id: Optional[int],
        customer_id: Optional[int],
        order_id: int,
        order_number: str,
        delivery_status: str,
        phone: Optional[str] = None,
        failure_reason: Optional[str] = None,
        tracking_number: Optional[str] = None,
    ) -> Optional[SMSMessage]:
        if not self.is_automation_enabled(tenant_id, "auto_send_delivery", store_id=store_id):
            return None
        target_phone = self._get_eligible_customer_phone(tenant_id, customer_id, phone)
        if not target_phone:
            return None

        normalized = (delivery_status or "").strip().lower()
        tracking_suffix = f" Tracking ID: {tracking_number}." if tracking_number else ""
        if normalized == "out_for_delivery":
            body = f"Order #{order_number} is out for delivery today.{tracking_suffix}"
        elif normalized == "shipped":
            body = f"Order #{order_number} has been shipped.{tracking_suffix}"
        elif normalized == "delivered":
            body = f"Order #{order_number} has been delivered. Thank you for shopping with us!"
        elif normalized == "failed":
            reason_suffix = f" Reason: {failure_reason}." if failure_reason else ""
            body = f"Delivery attempt for order #{order_number} could not be completed.{reason_suffix}"
        elif normalized == "cancelled":
            body = f"Delivery for order #{order_number} has been cancelled."
        else:
            readable = normalized.replace("_", " ")
            body = f"Delivery update for order #{order_number}: status is now {readable}.{tracking_suffix}"

        return self.queue_custom_sms(
            tenant_id=tenant_id,
            phone=target_phone,
            message_text=body,
            store_id=store_id,
            customer_id=customer_id,
            order_id=order_id,
            message_type="delivery_update",
            raise_on_queue_error=False,
        )

    def send_return_status_sms(
        self,
        *,
        tenant_id: int,
        store_id: Optional[int],
        customer_id: Optional[int],
        order_id: Optional[int],
        order_number: str,
        return_number: Optional[str],
        status_label: str,
        refund_amount: Any = None,
        phone: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Optional[SMSMessage]:
        if not self.is_automation_enabled(tenant_id, "auto_send_return", store_id=store_id):
            return None
        target_phone = self._get_eligible_customer_phone(tenant_id, customer_id, phone)
        if not target_phone:
            return None

        normalized = (status_label or "").strip().lower()
        ref_label = return_number or f"order #{order_number}"
        amount_suffix = ""
        if refund_amount is not None:
            amt = Decimal(str(refund_amount or 0))
            if amt > Decimal("0.00"):
                amount_suffix = f" Refund amount: Rs. {amt:.2f}."

        if normalized == "approved":
            body = f"Your return request {ref_label} (Order #{order_number}) has been approved.{amount_suffix}"
        elif normalized == "rejected":
            reason_suffix = f" Reason: {reason}." if reason else ""
            body = f"Your return request {ref_label} (Order #{order_number}) was declined.{reason_suffix}"
        elif normalized in ("completed", "return_processed"):
            body = f"Your return {ref_label} (Order #{order_number}) is completed.{amount_suffix}"
        elif normalized == "refunded":
            body = f"Your refund for Order #{order_number} has been processed.{amount_suffix}"
        else:
            body = f"Return update for {ref_label} (Order #{order_number}): {normalized}.{amount_suffix}"

        return self.queue_custom_sms(
            tenant_id=tenant_id,
            phone=target_phone,
            message_text=body,
            store_id=store_id,
            customer_id=customer_id,
            order_id=order_id,
            message_type="return_update",
            raise_on_queue_error=False,
        )

    def update_delivery_status(
        self,
        provider_message_id: Optional[str],
        provider_status: str,
        detail: Optional[str] = None,
        provider: str = "twilio",
    ) -> bool:
        query = self.db.query(SMSMessage).filter(SMSMessage.provider == provider)
        message = None
        if provider_message_id:
            message = query.filter(
                SMSMessage.provider_message_id == provider_message_id
            ).first()
        if message is None:
            return False

        normalized_status = provider_status.strip().lower()
        if normalized_status == "delivered":
            message.status = "DELIVERED"
            message.delivered_at = datetime.utcnow()
            message.sent_at = message.sent_at or message.delivered_at
            message.error_message = None
            self._sync_linked_communication(message, "SENT")
        elif normalized_status in {"failed", "undelivered", "canceled", "failed-dnd", "dnd"}:
            message.status = "FAILED"
            message.error_message = (detail or normalized_status)[:2000]
            self._sync_linked_communication(message, "FAILED")
        elif normalized_status in {"accepted", "queued", "sending", "sent", "submitted"}:
            if message.status not in {"DELIVERED", "FAILED"}:
                message.status = "SENT"
                message.sent_at = message.sent_at or datetime.utcnow()
                self._sync_linked_communication(message, "SENT")

        self.db.commit()
        return True

    def list_messages(
        self,
        tenant_id: int,
        page: int,
        page_size: int,
        store_id: Optional[int] = None,
        invoice_id: Optional[int] = None,
        customer_id: Optional[int] = None,
        message_type: Optional[str] = None,
        status: Optional[str] = None,
    ) -> dict:
        query = self.db.query(SMSMessage).filter(
            SMSMessage.tenant_id == tenant_id
        )
        if store_id is not None:
            query = query.filter(SMSMessage.store_id == store_id)
        if invoice_id is not None:
            query = query.filter(SMSMessage.invoice_id == invoice_id)
        if customer_id is not None:
            query = query.filter(SMSMessage.customer_id == customer_id)
        if message_type is not None:
            query = query.filter(SMSMessage.message_type == message_type.strip().lower())
        if status is not None:
            query = query.filter(SMSMessage.status == status)

        total = query.with_entities(func.count(SMSMessage.id)).scalar() or 0
        items = (
            query.order_by(SMSMessage.created_at.desc(), SMSMessage.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
        }
