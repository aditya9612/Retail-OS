from datetime import datetime
from typing import Optional

from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.models.notification import (
    DeliveryStatus,
    Notification,
    NotificationDeliveryLog,
    NotificationPreference,
    NotificationRecipient,
    NotificationStatus,
    NotificationTemplate,
)
from app.utils.pagination import paginate_query


class NotificationRepository:
    """Data-access layer for notifications, recipients, preferences, templates, and delivery logs."""

    def __init__(self, db: Session):
        self.db = db

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------

    def create_notification(self, notification: Notification) -> Notification:
        self.db.add(notification)
        self.db.flush()
        return notification

    def add_recipients(self, recipients: list[NotificationRecipient]) -> None:
        if recipients:
            self.db.add_all(recipients)
            self.db.flush()

    def replace_recipients(
        self,
        notification_id: int,
        recipients: list[NotificationRecipient],
    ) -> None:
        (
            self.db.query(NotificationRecipient)
            .filter(NotificationRecipient.notification_id == notification_id)
            .delete(synchronize_session=False)
        )
        self.db.flush()
        if recipients:
            self.db.add_all(recipients)
            self.db.flush()

    def get_by_idempotency_key(
        self,
        idempotency_key: str,
        tenant_id: Optional[int] = None,
    ) -> Optional[Notification]:
        query = self.db.query(Notification).filter(
            Notification.idempotency_key == idempotency_key
        )
        if tenant_id is None:
            query = query.filter(Notification.tenant_id.is_(None))
        else:
            query = query.filter(Notification.tenant_id == tenant_id)
        return query.first()

    def get_notification(
        self,
        notification_id: int,
        tenant_id: Optional[int],
        is_super_admin: bool = False,
        include_deleted: bool = False,
    ) -> Optional[Notification]:
        query = self.db.query(Notification).filter(Notification.id == notification_id)
        if not include_deleted:
            query = query.filter(Notification.is_deleted.is_(False))
        if is_super_admin:
            if tenant_id is not None:
                query = query.filter(Notification.tenant_id == tenant_id)
        else:
            query = query.filter(Notification.tenant_id == tenant_id)
        return query.first()

    def get_recipient_stats_map(
        self,
        notification_ids: list[int],
    ) -> dict[int, tuple[int, int]]:
        if not notification_ids:
            return {}
        rows = (
            self.db.query(
                NotificationRecipient.notification_id,
                func.count(NotificationRecipient.id).label("total"),
                func.count(
                    case((NotificationRecipient.is_read.is_(True), 1))
                ).label("read_cnt"),
            )
            .filter(
                NotificationRecipient.notification_id.in_(notification_ids),
                NotificationRecipient.is_deleted.is_(False),
            )
            .group_by(NotificationRecipient.notification_id)
            .all()
        )
        return {int(nid): (int(tot or 0), int(rd or 0)) for nid, tot, rd in rows}

    def list_notifications(
        self,
        *,
        tenant_id: Optional[int],
        is_super_admin: bool = False,
        include_all_tenants: bool = False,
        store_id: Optional[int] = None,
        category: Optional[str] = None,
        event_code: Optional[str] = None,
        priority: Optional[str] = None,
        status: Optional[str] = None,
        scope: Optional[str] = None,
        search: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Notification], int, int, int, int, dict[str, int]]:
        base_query = self.db.query(Notification).filter(Notification.is_deleted.is_(False))

        if is_super_admin:
            if tenant_id is not None:
                base_query = base_query.filter(Notification.tenant_id == tenant_id)
            elif not include_all_tenants:
                base_query = base_query.filter(Notification.tenant_id.is_(None))
        else:
            base_query = base_query.filter(Notification.tenant_id == tenant_id)

        if store_id is not None:
            base_query = base_query.filter(Notification.store_id == store_id)
        if category:
            base_query = base_query.filter(Notification.category == category)
        if event_code:
            base_query = base_query.filter(Notification.event_code == event_code)
        if priority:
            base_query = base_query.filter(Notification.priority == priority)
        if status:
            base_query = base_query.filter(Notification.status == status)
        if scope:
            base_query = base_query.filter(Notification.scope == scope)
        if search:
            term = f"%{search}%"
            base_query = base_query.filter(
                or_(
                    Notification.title.ilike(term),
                    Notification.message.ilike(term),
                    Notification.event_code.ilike(term),
                )
            )
        if date_from is not None:
            base_query = base_query.filter(Notification.created_at >= date_from)
        if date_to is not None:
            base_query = base_query.filter(Notification.created_at <= date_to)

        status_rows = (
            base_query.with_entities(Notification.status, func.count(Notification.id))
            .group_by(Notification.status)
            .all()
        )
        by_status = {str(s): int(c) for s, c in status_rows if s is not None}
        counts = {
            "total": sum(by_status.values()),
            NotificationStatus.DRAFT.value: by_status.get(NotificationStatus.DRAFT.value, 0),
            NotificationStatus.SCHEDULED.value: by_status.get(NotificationStatus.SCHEDULED.value, 0),
            NotificationStatus.DISPATCHED.value: by_status.get(NotificationStatus.DISPATCHED.value, 0),
            NotificationStatus.CANCELLED.value: by_status.get(NotificationStatus.CANCELLED.value, 0),
        }

        items, total, eff_page, eff_size, total_pages = paginate_query(
            base_query.order_by(Notification.created_at.desc(), Notification.id.desc()),
            page=page,
            page_size=page_size,
            default_page_size=20,
        )
        return items, total, eff_page, eff_size, total_pages, counts

    # ------------------------------------------------------------------
    # Recipient Inbox
    # ------------------------------------------------------------------

    def _inbox_base_query(
        self,
        actor_type: str,
        actor_id: int,
        tenant_id: Optional[int],
    ):
        now = datetime.utcnow()
        query = (
            self.db.query(NotificationRecipient, Notification)
            .join(Notification, Notification.id == NotificationRecipient.notification_id)
            .filter(
                NotificationRecipient.recipient_type == actor_type,
                NotificationRecipient.recipient_id == actor_id,
                NotificationRecipient.is_deleted.is_(False),
                Notification.is_deleted.is_(False),
                Notification.status == NotificationStatus.DISPATCHED.value,
                or_(Notification.expires_at.is_(None), Notification.expires_at > now),
            )
        )
        if tenant_id is None:
            query = query.filter(NotificationRecipient.tenant_id.is_(None))
        else:
            query = query.filter(NotificationRecipient.tenant_id == tenant_id)
        return query

    def list_inbox(
        self,
        *,
        actor_type: str,
        actor_id: int,
        tenant_id: Optional[int],
        is_read: Optional[bool] = None,
        is_archived: Optional[bool] = False,
        category: Optional[str] = None,
        priority: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[tuple[NotificationRecipient, Notification]], int, int, int, int, dict[str, int]]:
        actor_query = self._inbox_base_query(actor_type, actor_id, tenant_id)
        summary_row = actor_query.with_entities(
            func.count(NotificationRecipient.id).label("total"),
            func.count(
                case(
                    (
                        (NotificationRecipient.is_read.is_(False))
                        & (NotificationRecipient.is_archived.is_(False)),
                        1,
                    )
                )
            ).label("unread"),
            func.count(case((NotificationRecipient.is_archived.is_(True), 1))).label("archived"),
        ).one()

        counts = {
            "total": int(summary_row.total or 0),
            "unread": int(summary_row.unread or 0),
            "archived": int(summary_row.archived or 0),
        }

        filtered = actor_query
        if is_read is not None:
            filtered = filtered.filter(NotificationRecipient.is_read.is_(is_read))
        if is_archived is not None:
            filtered = filtered.filter(NotificationRecipient.is_archived.is_(is_archived))
        if category:
            filtered = filtered.filter(Notification.category == category)
        if priority:
            filtered = filtered.filter(Notification.priority == priority)
        if search:
            term = f"%{search}%"
            filtered = filtered.filter(
                or_(
                    Notification.title.ilike(term),
                    Notification.message.ilike(term),
                    Notification.event_code.ilike(term),
                )
            )

        rows, total, eff_page, eff_size, total_pages = paginate_query(
            filtered.order_by(NotificationRecipient.created_at.desc(), NotificationRecipient.id.desc()),
            page=page,
            page_size=page_size,
            default_page_size=20,
        )
        return rows, total, eff_page, eff_size, total_pages, counts

    def get_unread_counts(
        self,
        *,
        actor_type: str,
        actor_id: int,
        tenant_id: Optional[int],
    ) -> dict[str, int]:
        row = (
            self._inbox_base_query(actor_type, actor_id, tenant_id)
            .with_entities(
                func.count(NotificationRecipient.id).label("total"),
                func.count(
                    case(
                        (
                            (NotificationRecipient.is_read.is_(False))
                            & (NotificationRecipient.is_archived.is_(False)),
                            1,
                        )
                    )
                ).label("unread_count"),
                func.count(
                    case(
                        (
                            (NotificationRecipient.is_read.is_(False))
                            & (NotificationRecipient.is_archived.is_(False))
                            & (Notification.priority == "critical"),
                            1,
                        )
                    )
                ).label("critical_unread_count"),
            )
            .one()
        )
        return {
            "total": int(row.total or 0),
            "unread_count": int(row.unread_count or 0),
            "critical_unread_count": int(row.critical_unread_count or 0),
        }

    def get_recipient_by_notification(
        self,
        *,
        notification_id: int,
        actor_type: str,
        actor_id: int,
        tenant_id: Optional[int],
    ) -> Optional[NotificationRecipient]:
        now = datetime.utcnow()
        query = (
            self.db.query(NotificationRecipient)
            .join(Notification, Notification.id == NotificationRecipient.notification_id)
            .filter(
                NotificationRecipient.notification_id == notification_id,
                NotificationRecipient.recipient_type == actor_type,
                NotificationRecipient.recipient_id == actor_id,
                NotificationRecipient.is_deleted.is_(False),
                Notification.is_deleted.is_(False),
                Notification.status == NotificationStatus.DISPATCHED.value,
                or_(Notification.expires_at.is_(None), Notification.expires_at > now),
            )
        )
        if tenant_id is None:
            query = query.filter(NotificationRecipient.tenant_id.is_(None))
        else:
            query = query.filter(NotificationRecipient.tenant_id == tenant_id)
        return query.first()

    def mark_all_read(
        self,
        *,
        actor_type: str,
        actor_id: int,
        tenant_id: Optional[int],
        now: datetime,
        notification_ids: Optional[list[int]] = None,
    ) -> int:
        active_notification_exists = (
            self.db.query(Notification.id)
            .filter(
                Notification.id == NotificationRecipient.notification_id,
                Notification.is_deleted.is_(False),
                Notification.status == NotificationStatus.DISPATCHED.value,
                or_(Notification.expires_at.is_(None), Notification.expires_at > now),
            )
            .exists()
        )
        query = self.db.query(NotificationRecipient).filter(
            NotificationRecipient.recipient_type == actor_type,
            NotificationRecipient.recipient_id == actor_id,
            NotificationRecipient.is_deleted.is_(False),
            NotificationRecipient.is_archived.is_(False),
            NotificationRecipient.is_read.is_(False),
            active_notification_exists,
        )
        if notification_ids:
            query = query.filter(NotificationRecipient.notification_id.in_(notification_ids))
        if tenant_id is None:
            query = query.filter(NotificationRecipient.tenant_id.is_(None))
        else:
            query = query.filter(NotificationRecipient.tenant_id == tenant_id)
        return int(
            query.update(
                {
                    NotificationRecipient.is_read: True,
                    NotificationRecipient.read_at: now,
                    NotificationRecipient.updated_at: now,
                },
                synchronize_session="fetch",
            )
            or 0
        )

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------

    def list_preferences(
        self,
        *,
        tenant_id: int,
        actor_type: str,
        actor_id: int,
    ) -> list[NotificationPreference]:
        return (
            self.db.query(NotificationPreference)
            .filter(
                NotificationPreference.tenant_id == tenant_id,
                NotificationPreference.actor_type == actor_type,
                NotificationPreference.actor_id == actor_id,
            )
            .order_by(
                case((NotificationPreference.event_code == "GLOBAL", 0), else_=1),
                NotificationPreference.event_code.asc(),
            )
            .all()
        )

    def get_preference(
        self,
        *,
        tenant_id: int,
        actor_type: str,
        actor_id: int,
        event_code: str,
    ) -> Optional[NotificationPreference]:
        return (
            self.db.query(NotificationPreference)
            .filter(
                NotificationPreference.tenant_id == tenant_id,
                NotificationPreference.actor_type == actor_type,
                NotificationPreference.actor_id == actor_id,
                NotificationPreference.event_code == event_code,
            )
            .first()
        )

    def save_preference(self, pref: NotificationPreference) -> NotificationPreference:
        self.db.add(pref)
        self.db.flush()
        return pref

    def get_effective_preference(
        self,
        *,
        tenant_id: Optional[int],
        actor_type: str,
        actor_id: int,
        event_code: str,
    ) -> Optional[NotificationPreference]:
        if tenant_id is None or actor_type not in ("user", "customer"):
            return None
        specific = self.get_preference(
            tenant_id=tenant_id,
            actor_type=actor_type,
            actor_id=actor_id,
            event_code=event_code,
        )
        if specific is not None:
            return specific
        return self.get_preference(
            tenant_id=tenant_id,
            actor_type=actor_type,
            actor_id=actor_id,
            event_code="GLOBAL",
        )

    def resolve_template(
        self,
        *,
        tenant_id: Optional[int],
        event_code: str,
        channel: str,
        locale: str = "en",
    ) -> Optional[NotificationTemplate]:
        candidates: list[tuple[Optional[int], str]] = []
        if tenant_id is not None:
            candidates.append((tenant_id, locale))
            if locale != "en":
                candidates.append((tenant_id, "en"))
        candidates.append((None, locale))
        if locale != "en":
            candidates.append((None, "en"))

        for tid, loc in candidates:
            q = self.db.query(NotificationTemplate).filter(
                NotificationTemplate.event_code == event_code,
                NotificationTemplate.channel == channel,
                NotificationTemplate.locale == loc,
                NotificationTemplate.is_active.is_(True),
            )
            if tid is None:
                q = q.filter(NotificationTemplate.tenant_id.is_(None))
            else:
                q = q.filter(NotificationTemplate.tenant_id == tid)
            tpl = q.first()
            if tpl is not None:
                return tpl
        return None

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    def get_template_by_id(self, template_id: int) -> Optional[NotificationTemplate]:
        return (
            self.db.query(NotificationTemplate)
            .filter(NotificationTemplate.id == template_id)
            .first()
        )

    def find_duplicate_template(
        self,
        *,
        tenant_id: Optional[int],
        event_code: str,
        channel: str,
        locale: str,
        exclude_id: Optional[int] = None,
    ) -> Optional[NotificationTemplate]:
        query = self.db.query(NotificationTemplate).filter(
            NotificationTemplate.event_code == event_code,
            NotificationTemplate.channel == channel,
            NotificationTemplate.locale == locale,
        )
        if tenant_id is None:
            query = query.filter(NotificationTemplate.tenant_id.is_(None))
        else:
            query = query.filter(NotificationTemplate.tenant_id == tenant_id)
        if exclude_id is not None:
            query = query.filter(NotificationTemplate.id != exclude_id)
        return query.first()

    def list_templates(
        self,
        *,
        tenant_id: Optional[int],
        is_super_admin: bool = False,
        include_platform_defaults: bool = True,
        event_code: Optional[str] = None,
        channel: Optional[str] = None,
        locale: Optional[str] = None,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[NotificationTemplate], int, int, int, int]:
        query = self.db.query(NotificationTemplate)
        if is_super_admin:
            if tenant_id is not None:
                query = query.filter(NotificationTemplate.tenant_id == tenant_id)
            elif include_platform_defaults:
                query = query.filter(NotificationTemplate.tenant_id.is_(None))
        else:
            if include_platform_defaults:
                query = query.filter(
                    or_(
                        NotificationTemplate.tenant_id == tenant_id,
                        NotificationTemplate.tenant_id.is_(None),
                    )
                )
            else:
                query = query.filter(NotificationTemplate.tenant_id == tenant_id)

        if event_code:
            query = query.filter(NotificationTemplate.event_code == event_code)
        if channel:
            query = query.filter(NotificationTemplate.channel == channel)
        if locale:
            query = query.filter(NotificationTemplate.locale == locale)
        if is_active is not None:
            query = query.filter(NotificationTemplate.is_active.is_(is_active))
        if search:
            term = f"%{search}%"
            query = query.filter(
                or_(
                    NotificationTemplate.event_code.ilike(term),
                    NotificationTemplate.subject_template.ilike(term),
                    NotificationTemplate.body_template.ilike(term),
                    NotificationTemplate.external_template_name.ilike(term),
                )
            )

        return paginate_query(
            query.order_by(
                case((NotificationTemplate.tenant_id.is_(None), 1), else_=0).asc(),
                NotificationTemplate.tenant_id.desc(),
                NotificationTemplate.event_code.asc(),
                NotificationTemplate.id.desc(),
            ),
            page=page,
            page_size=page_size,
            default_page_size=20,
        )

    def save_template(self, template: NotificationTemplate) -> NotificationTemplate:
        self.db.add(template)
        self.db.flush()
        return template

    def delete_template(self, template: NotificationTemplate) -> None:
        self.db.delete(template)
        self.db.flush()

    # ------------------------------------------------------------------
    # Delivery Logs
    # ------------------------------------------------------------------

    def list_delivery_logs(
        self,
        *,
        notification_id: int,
        channel: Optional[str] = None,
        status: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[NotificationDeliveryLog], int, int, int, int, dict[str, int]]:
        base_query = self.db.query(NotificationDeliveryLog).filter(
            NotificationDeliveryLog.notification_id == notification_id
        )
        if channel:
            base_query = base_query.filter(NotificationDeliveryLog.channel == channel)
        if status:
            base_query = base_query.filter(NotificationDeliveryLog.status == status)
        if date_from is not None:
            base_query = base_query.filter(NotificationDeliveryLog.created_at >= date_from)
        if date_to is not None:
            base_query = base_query.filter(NotificationDeliveryLog.created_at <= date_to)

        status_rows = (
            base_query.with_entities(NotificationDeliveryLog.status, func.count(NotificationDeliveryLog.id))
            .group_by(NotificationDeliveryLog.status)
            .all()
        )
        by_status = {str(s): int(c) for s, c in status_rows if s is not None}
        counts = {
            "total": sum(by_status.values()),
            DeliveryStatus.PENDING.value: by_status.get(DeliveryStatus.PENDING.value, 0),
            DeliveryStatus.QUEUED.value: by_status.get(DeliveryStatus.QUEUED.value, 0),
            DeliveryStatus.SENT.value: by_status.get(DeliveryStatus.SENT.value, 0),
            DeliveryStatus.DELIVERED.value: by_status.get(DeliveryStatus.DELIVERED.value, 0),
            DeliveryStatus.FAILED.value: by_status.get(DeliveryStatus.FAILED.value, 0),
            DeliveryStatus.SKIPPED.value: by_status.get(DeliveryStatus.SKIPPED.value, 0),
        }

        items, total, eff_page, eff_size, total_pages = paginate_query(
            base_query.order_by(NotificationDeliveryLog.created_at.desc(), NotificationDeliveryLog.id.desc()),
            page=page,
            page_size=page_size,
            default_page_size=20,
        )
        return items, total, eff_page, eff_size, total_pages, counts

    def add_delivery_logs(self, logs: list[NotificationDeliveryLog]) -> None:
        if logs:
            self.db.add_all(logs)
            self.db.flush()

    def list_due_scheduled_notifications(
        self,
        *,
        now: datetime,
        limit: int = 100,
    ) -> list[Notification]:
        return (
            self.db.query(Notification)
            .filter(
                Notification.is_deleted.is_(False),
                Notification.status == NotificationStatus.SCHEDULED.value,
                Notification.scheduled_at.is_not(None),
                Notification.scheduled_at <= now,
            )
            .order_by(Notification.scheduled_at.asc(), Notification.id.asc())
            .limit(limit)
            .all()
        )

    def list_retryable_delivery_logs(
        self,
        *,
        now: datetime,
        limit: int = 100,
    ) -> list[NotificationDeliveryLog]:
        return (
            self.db.query(NotificationDeliveryLog)
            .filter(
                NotificationDeliveryLog.status.in_(
                    [DeliveryStatus.PENDING.value, DeliveryStatus.FAILED.value, DeliveryStatus.QUEUED.value]
                ),
                NotificationDeliveryLog.attempt_count < NotificationDeliveryLog.max_attempts,
                or_(
                    NotificationDeliveryLog.next_retry_at.is_(None),
                    NotificationDeliveryLog.next_retry_at <= now,
                ),
            )
            .order_by(NotificationDeliveryLog.id.asc())
            .limit(limit)
            .all()
        )
