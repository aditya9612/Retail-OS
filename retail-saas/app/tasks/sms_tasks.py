from typing import Any, Optional

from app.core.database import SessionLocal
from app.core.logger import logger
from app.models.sms import SMSMessage
from app.services.sms_provider import SMSRetryableError
from app.services.sms_service import SMSService
from app.tasks.celery_worker import celery_app


@celery_app.task(bind=True, name="send_sms_message", max_retries=3)
def send_sms_message_task(self, message_id: int) -> dict:
    db = SessionLocal()
    try:
        service = SMSService(db)
        try:
            return service.send_message(message_id)
        except SMSRetryableError as exc:
            message = (
                db.query(SMSMessage)
                .filter_by(id=message_id)
                .first()
            )
            if message is not None and self.request.retries >= self.max_retries:
                message.status = "FAILED"
                message.error_message = str(exc)[:2000]
                service._sync_linked_communication(message, "FAILED")
                db.commit()
                logger.error("SMS %s failed after retries: %s", message_id, exc)
                raise
            if message is not None:
                message.error_message = str(exc)[:2000]
                db.commit()
            raise self.retry(exc=exc, countdown=min(2 ** self.request.retries, 30))
    finally:
        db.close()


@celery_app.task(bind=True, name="send_order_confirmation_sms", max_retries=3)
def send_order_confirmation_sms_task(
    self,
    *,
    tenant_id: int,
    store_id: Optional[int],
    customer_id: Optional[int],
    order_id: int,
    order_number: str,
    total: Any,
    phone: str,
    store_name: str = "Retail Store",
) -> dict:
    db = SessionLocal()
    try:
        svc = SMSService(db)
        msg = svc.send_order_confirmation_sms(
            tenant_id=tenant_id,
            store_id=store_id,
            customer_id=customer_id,
            order_id=order_id,
            order_number=order_number,
            total_amount=total,
            phone=phone,
            store_name=store_name,
        )
        return {"status": msg.status.lower(), "message_id": msg.id} if msg else {"status": "skipped"}
    finally:
        db.close()


@celery_app.task(name="process_auto_khata_sms_reminders")
def process_auto_khata_sms_reminders_task(cooldown_hours: int = 24) -> dict:
    db = SessionLocal()
    try:
        return SMSService(db).run_scheduled_khata_reminders(cooldown_hours=cooldown_hours)
    finally:
        db.close()


@celery_app.task(name="broadcast_khata_sms_reminders")
def broadcast_khata_sms_reminders_task(
    *,
    tenant_id: int,
    store_id: Optional[int] = None,
    min_balance: Optional[str] = None,
) -> dict:
    from decimal import Decimal

    db = SessionLocal()
    try:
        parsed_balance = Decimal(min_balance) if min_balance is not None else None
        return SMSService(db).broadcast_khata_reminders(
            tenant_id=tenant_id,
            store_id=store_id,
            min_balance=parsed_balance,
            async_mode=False,
        )
    finally:
        db.close()
