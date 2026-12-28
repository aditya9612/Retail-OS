import asyncio
from datetime import datetime, time, timedelta
import logging
import smtplib
from email.message import EmailMessage
from typing import Any, Optional

from fastapi import WebSocket
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.notification import (
    DeliveryStatus,
    DigestMode,
    Notification,
    NotificationChannel,
    NotificationDeliveryLog,
    NotificationPreference,
    NotificationPriority,
)

logger = logging.getLogger(__name__)


class _SafeFormatDict(dict):
    """Preserve missing placeholders rather than crashing template rendering."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def render_template_text(template_str: Optional[str], context: Optional[dict[str, Any]]) -> Optional[str]:
    if template_str is None:
        return None
    if not context:
        return template_str
    try:
        return str(template_str).format_map(_SafeFormatDict(context))
    except Exception:
        return template_str


def is_in_quiet_hours(now_t: time, start_t: Optional[time], end_t: Optional[time]) -> bool:
    if start_t is None or end_t is None:
        return False
    if start_t < end_t:
        return start_t <= now_t < end_t
    # Overnight window e.g. 22:00 -> 07:00
    return now_t >= start_t or now_t < end_t


def next_quiet_end_utc(now_dt: datetime, start_t: Optional[time], end_t: Optional[time]) -> Optional[datetime]:
    if start_t is None or end_t is None:
        return None
    candidate = datetime.combine(now_dt.date(), end_t)
    if candidate <= now_dt:
        candidate += timedelta(days=1)
    return candidate


def resolve_channel_decision(
    *,
    channel: str,
    priority: str,
    pref: Optional[NotificationPreference],
    now_dt: datetime,
) -> tuple[str, Optional[datetime], Optional[str]]:
    """
    Decide how a channel should be processed based on actor preferences, quiet hours, and digest mode.
    Returns (action, next_retry_at, skip_reason) where action is 'send' | 'queue' | 'skip'.
    """
    if pref is None:
        return "send", None, None

    enabled_attr = {
        NotificationChannel.IN_APP.value: "in_app_enabled",
        NotificationChannel.EMAIL.value: "email_enabled",
        NotificationChannel.SMS.value: "sms_enabled",
        NotificationChannel.WHATSAPP.value: "whatsapp_enabled",
        NotificationChannel.PUSH.value: "push_enabled",
    }.get(channel)

    is_enabled = bool(getattr(pref, enabled_attr, True)) if enabled_attr else True
    is_critical = priority == NotificationPriority.CRITICAL.value

    if not is_enabled and not is_critical:
        return "skip", None, f"Disabled by recipient preference ({channel})"

    if channel != NotificationChannel.IN_APP.value and not is_critical:
        if pref.digest_mode == DigestMode.DAILY_DIGEST.value:
            next_digest = datetime.combine(now_dt.date() + timedelta(days=1), time(8, 0))
            return "queue", next_digest, "Queued for daily digest"

        if is_in_quiet_hours(now_dt.time(), pref.quiet_hours_start, pref.quiet_hours_end):
            resume_at = next_quiet_end_utc(now_dt, pref.quiet_hours_start, pref.quiet_hours_end)
            return "queue", resume_at, "Queued during quiet hours"

    return "send", None, None


class NotificationRealtimeManager:
    """In-process WebSocket and SSE fanout manager for live UI bell/toast notifications."""

    def __init__(self) -> None:
        self._ws_connections: dict[tuple[str, int], set[WebSocket]] = {}
        self._sse_queues: dict[tuple[str, int], set[asyncio.Queue]] = {}

    async def connect_ws(self, websocket: WebSocket, actor_type: str, actor_id: int) -> None:
        await websocket.accept()
        key = (actor_type, int(actor_id))
        self._ws_connections.setdefault(key, set()).add(websocket)

    def disconnect_ws(self, websocket: WebSocket, actor_type: str, actor_id: int) -> None:
        key = (actor_type, int(actor_id))
        conns = self._ws_connections.get(key)
        if conns:
            conns.discard(websocket)
            if not conns:
                self._ws_connections.pop(key, None)

    def register_sse(self, actor_type: str, actor_id: int) -> asyncio.Queue:
        key = (actor_type, int(actor_id))
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._sse_queues.setdefault(key, set()).add(q)
        return q

    def unregister_sse(self, actor_type: str, actor_id: int, queue: asyncio.Queue) -> None:
        key = (actor_type, int(actor_id))
        queues = self._sse_queues.get(key)
        if queues:
            queues.discard(queue)
            if not queues:
                self._sse_queues.pop(key, None)

    async def broadcast_to_actor(self, actor_type: str, actor_id: int, payload: dict[str, Any]) -> None:
        key = (actor_type, int(actor_id))
        dead_ws: set[WebSocket] = set()
        for ws in list(self._ws_connections.get(key, set())):
            try:
                await ws.send_json(payload)
            except Exception:
                dead_ws.add(ws)
        for ws in dead_ws:
            self.disconnect_ws(ws, actor_type, actor_id)

        for q in list(self._sse_queues.get(key, set())):
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait(payload)
            except Exception:
                pass

    def push_sync(self, actor_type: str, actor_id: int, payload: dict[str, Any]) -> None:
        key = (actor_type, int(actor_id))
        if key not in self._ws_connections and key not in self._sse_queues:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.broadcast_to_actor(actor_type, actor_id, payload))
        except RuntimeError:
            # No running loop in sync worker/thread; skip websocket/SSE push safely
            pass
        except Exception:
            pass


notification_realtime_manager = NotificationRealtimeManager()


def deliver_channel_log(
    db: Session,
    log: NotificationDeliveryLog,
    notification: Notification,
) -> None:
    """Attempt synchronous delivery for a single NotificationDeliveryLog entry and update status."""
    now = datetime.utcnow()
    channel = log.channel
    destination = (log.destination or "").strip()

    if channel == NotificationChannel.IN_APP.value:
        log.status = DeliveryStatus.DELIVERED.value
        log.provider_name = "in_app"
        log.attempt_count = (log.attempt_count or 0) + 1
        log.sent_at = now
        log.delivered_at = now
        log.error_message = None
        return

    if not destination:
        log.status = DeliveryStatus.SKIPPED.value
        log.error_message = f"No {channel} destination available for recipient"
        return

    log.attempt_count = (log.attempt_count or 0) + 1

    if channel == NotificationChannel.SMS.value:
        try:
            from app.services.sms_provider import (
                SMSProviderError,
                SMSRetryableError,
                get_sms_provider,
                normalize_sms_phone,
            )
            from app.services.sms_service import SMSService

            sms_svc = SMSService(db)
            provider_name, overrides = sms_svc._resolve_provider_and_overrides(
                notification.tenant_id,
                notification.store_id,
                for_invoice=False,
                message_type="general",
            )
            provider = get_sms_provider(provider_name, overrides)
            norm_phone = normalize_sms_phone(destination)
            body = f"{notification.title}: {notification.message}"[:320]
            dlt_tpl = overrides.get("SMS_DLT_TEMPLATE_ID")
            res = provider.send_message(norm_phone, body, dlt_template_id=dlt_tpl)
            log.provider_name = provider_name
            log.status = DeliveryStatus.SENT.value
            log.provider_message_id = res.get("provider_message_id") if isinstance(res, dict) else None
            log.sent_at = now
            log.error_message = None
            log.next_retry_at = None
        except SMSRetryableError as exc:
            log.provider_name = log.provider_name or "sms"
            log.status = DeliveryStatus.FAILED.value
            log.error_message = str(exc)[:500]
            log.next_retry_at = now + timedelta(minutes=5 * log.attempt_count)
        except (SMSProviderError, Exception) as exc:
            log.provider_name = log.provider_name or "sms"
            log.status = DeliveryStatus.FAILED.value
            log.error_message = str(exc)[:500]
            log.next_retry_at = now + timedelta(minutes=5 * log.attempt_count)
        return

    if channel == NotificationChannel.WHATSAPP.value:
        try:
            from app.services.whatsapp_service import WhatsAppService

            if notification.tenant_id is None:
                log.status = DeliveryStatus.SKIPPED.value
                log.provider_name = "whatsapp"
                log.error_message = "WhatsApp skipped for system-scoped notification"
                return

            wa_svc = WhatsAppService(
                db=db,
                tenant_id=notification.tenant_id,
                store_id=notification.store_id,
            )
            text_body = f"*{notification.title}*\n{notification.message}"
            res = wa_svc.send_message(to=destination, message=text_body)
            log.provider_name = "whatsapp_cloud"
            if isinstance(res, dict) and res.get("status") in ("sent", "mock_sent", "queued"):
                log.status = DeliveryStatus.SENT.value
                log.provider_message_id = res.get("message_id")
                log.sent_at = now
                log.error_message = None
                log.next_retry_at = None
            elif isinstance(res, dict) and res.get("status") == "skipped":
                log.status = DeliveryStatus.SKIPPED.value
                log.error_message = res.get("reason") or "WhatsApp not configured"
            else:
                log.status = DeliveryStatus.FAILED.value
                log.error_message = (res.get("error") if isinstance(res, dict) else None) or "WhatsApp send failed"
                log.next_retry_at = now + timedelta(minutes=5 * log.attempt_count)
        except Exception as exc:
            log.provider_name = "whatsapp_cloud"
            log.status = DeliveryStatus.FAILED.value
            log.error_message = str(exc)[:500]
            log.next_retry_at = now + timedelta(minutes=5 * log.attempt_count)
        return

    if channel == NotificationChannel.EMAIL.value:
        settings = get_settings()
        smtp_host = getattr(settings, "SMTP_HOST", "") or ""
        smtp_port = int(getattr(settings, "SMTP_PORT", 587) or 587)
        smtp_user = getattr(settings, "SMTP_USER", "") or ""
        smtp_pass = getattr(settings, "SMTP_PASSWORD", "") or ""
        smtp_from = getattr(settings, "SMTP_FROM_EMAIL", "") or smtp_user or "noreply@retailos.in"
        log.provider_name = "smtp"
        if not smtp_host:
            log.status = DeliveryStatus.SKIPPED.value
            log.error_message = "SMTP_HOST not configured"
            return
        try:
            msg = EmailMessage()
            msg["Subject"] = notification.title
            msg["From"] = smtp_from
            msg["To"] = destination
            msg.set_content(notification.message)
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                server.starttls()
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
            log.status = DeliveryStatus.SENT.value
            log.sent_at = now
            log.error_message = None
            log.next_retry_at = None
        except Exception as exc:
            log.status = DeliveryStatus.FAILED.value
            log.error_message = str(exc)[:500]
            log.next_retry_at = now + timedelta(minutes=5 * log.attempt_count)
        return

    if channel == NotificationChannel.PUSH.value:
        log.provider_name = "fcm"
        log.status = DeliveryStatus.SKIPPED.value
        log.error_message = "Push notification provider / device token not configured"
        return

    log.status = DeliveryStatus.SKIPPED.value
    log.error_message = f"Unsupported channel: {channel}"
