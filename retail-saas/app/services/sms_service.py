from datetime import datetime
from decimal import Decimal
from typing import Optional
from urllib.parse import urlencode

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import AppException, NotFoundException
from app.models.invoice import Invoice
from app.models.sms import SMSMessage
from app.services.sms_provider import (
    SMSProviderError,
    SMSRetryableError,
    get_sms_provider,
)
from app.utils.public_links import create_public_invoice_token


class SMSService:
    def __init__(self, db: Session):
        self.db = db

    def create_invoice_message(self, invoice: Invoice) -> SMSMessage:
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

        return SMSMessage(
            tenant_id=invoice.tenant_id,
            store_id=invoice.store_id,
            customer_id=customer.id,
            invoice_id=invoice.id,
            recipient_phone=customer.phone,
            message=message,
            provider=get_settings().INVOICE_SMS_PROVIDER.lower(),
            status="PENDING",
        )

    def queue_invoice_sms(self, invoice: Invoice) -> SMSMessage:
        message = self.create_invoice_message(invoice)
        self.db.add(message)
        self.db.commit()
        self.db.refresh(message)

        if message.provider == "mock":
            self.send_message(message.id)
            return message

        try:
            from app.tasks.sms_tasks import send_sms_message_task

            send_sms_message_task.delay(message.id)
        except Exception as exc:
            message.status = "FAILED"
            message.error_message = "Could not queue SMS delivery"
            self.db.commit()
            raise AppException(
                "Could not queue SMS delivery",
                status_code=503,
            ) from exc

        return message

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

        try:
            result = get_sms_provider(message.provider).send_message(
                message.recipient_phone,
                message.message,
                custom_field=str(message.id),
            )
        except SMSRetryableError as exc:
            message.error_message = str(exc)[:2000]
            self.db.commit()
            raise
        except SMSProviderError as exc:
            message.status = "FAILED"
            message.error_message = str(exc)[:2000]
            self.db.commit()
            raise

        self.db.refresh(message)
        provider_status = str(result.get("status", "queued")).lower()
        message.provider_message_id = result.get("provider_message_id")
        message.error_message = None
        if message.status not in {"DELIVERED", "FAILED"}:
            if provider_status in {"sent", "delivered"}:
                message.status = "DELIVERED"
                message.delivered_at = datetime.utcnow()
                message.sent_at = message.sent_at or message.delivered_at
            elif provider_status.startswith("failed"):
                message.status = "FAILED"
                message.error_message = provider_status
            else:
                message.status = "SENT"
                message.sent_at = datetime.utcnow()
        self.db.commit()

        return {
            "status": message.status.lower(),
            "message_id": message.id,
            "provider_message_id": message.provider_message_id,
        }

    def update_delivery_status(
        self,
        provider_message_id: Optional[str],
        custom_field: Optional[str],
        provider_status: str,
        detail: Optional[str] = None,
    ) -> bool:
        query = self.db.query(SMSMessage).filter(SMSMessage.provider == "exotel")
        message = None
        if provider_message_id:
            message = query.filter(
                SMSMessage.provider_message_id == provider_message_id
            ).first()
        if message is None and custom_field:
            try:
                message_id = int(custom_field)
            except ValueError:
                message_id = None
            if message_id is not None:
                message = query.filter(SMSMessage.id == message_id).first()
        if message is None:
            return False

        normalized_status = provider_status.strip().lower()
        if normalized_status in {"sent", "delivered"}:
            message.status = "DELIVERED"
            message.delivered_at = datetime.utcnow()
            message.sent_at = message.sent_at or message.delivered_at
            message.error_message = None
        elif normalized_status.startswith("failed"):
            message.status = "FAILED"
            message.error_message = (detail or normalized_status)[:2000]
        elif normalized_status in {"queued", "sending", "submitted"}:
            if message.status not in {"DELIVERED", "FAILED"}:
                message.status = "SENT"
                message.sent_at = message.sent_at or datetime.utcnow()

        self.db.commit()
        return True

    def list_messages(
        self,
        tenant_id: int,
        page: int,
        page_size: int,
        store_id: Optional[int] = None,
        invoice_id: Optional[int] = None,
        status: Optional[str] = None,
    ) -> dict:
        query = self.db.query(SMSMessage).filter(
            SMSMessage.tenant_id == tenant_id
        )
        if store_id is not None:
            query = query.filter(SMSMessage.store_id == store_id)
        if invoice_id is not None:
            query = query.filter(SMSMessage.invoice_id == invoice_id)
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
        }
