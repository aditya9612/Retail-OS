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
                db.commit()
                logger.error("SMS %s failed after retries: %s", message_id, exc)
                raise
            if message is not None:
                message.error_message = str(exc)[:2000]
                db.commit()
            raise self.retry(exc=exc, countdown=min(2 ** self.request.retries, 30))
    finally:
        db.close()
