from datetime import datetime
import logging

from app.core.database import SessionLocal
from app.models.notification import DeliveryStatus, Notification
from app.repositories.notification_repository import NotificationRepository
from app.services.notification_dispatcher import deliver_channel_log
from app.services.notification_service import NotificationService
from app.tasks.celery_worker import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="dispatch_scheduled_notifications")
def dispatch_scheduled_notifications_task(limit: int = 100) -> dict:
    db = SessionLocal()
    try:
        dispatched = NotificationService(db).dispatch_due_scheduled(limit=limit)
        return {"dispatched": dispatched}
    finally:
        db.close()


@celery_app.task(name="retry_notification_deliveries")
def retry_notification_deliveries_task(limit: int = 100) -> dict:
    db = SessionLocal()
    try:
        repo = NotificationRepository(db)
        now = datetime.utcnow()
        logs = repo.list_retryable_delivery_logs(now=now, limit=limit)
        processed = 0
        succeeded = 0
        for log in logs:
            notif = db.query(Notification).filter(Notification.id == log.notification_id).first()
            if not notif or notif.is_deleted:
                log.status = DeliveryStatus.SKIPPED.value
                log.error_message = "Parent notification deleted"
                processed += 1
                continue
            deliver_channel_log(db, log, notif)
            processed += 1
            if log.status in (DeliveryStatus.SENT.value, DeliveryStatus.DELIVERED.value):
                succeeded += 1
        db.commit()
        return {"processed": processed, "succeeded": succeeded}
    except Exception as exc:
        db.rollback()
        logger.warning("retry_notification_deliveries_task failed: %s", exc)
        return {"processed": 0, "succeeded": 0, "error": str(exc)}
    finally:
        db.close()
