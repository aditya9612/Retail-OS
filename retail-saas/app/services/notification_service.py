from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import (
    AppException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.customer import Customer
from app.models.notification import (
    Notification,
    NotificationActorType,
    NotificationPreference,
    NotificationRecipient,
    NotificationRecipientType,
    NotificationScope,
    NotificationSenderType,
    NotificationStatus,
    NotificationTemplate,
)
from app.models.super_admin import SuperAdmin
from app.models.user import User
from app.repositories.notification_repository import NotificationRepository
from app.schemas.common import TotalCountOnly
from app.schemas.notification import (
    DeliveryLogCounts,
    InboxCounts,
    InboxListResponse,
    InboxNotificationItem,
    InboxStateActionResponse,
    MarkAllReadResponse,
    NotificationCountResponse,
    NotificationCreate,
    NotificationDeleteResponse,
    NotificationDeliveryLogListResponse,
    NotificationDeliveryLogResponse,
    NotificationListCounts,
    NotificationListResponse,
    NotificationPreferenceCreate,
    NotificationPreferenceListResponse,
    NotificationPreferenceResponse,
    NotificationPreferenceUpdate,
    NotificationRecipientInput,
    NotificationResponse,
    NotificationTemplateCreate,
    NotificationTemplateDeleteResponse,
    NotificationTemplateListResponse,
    NotificationTemplateResponse,
    NotificationTemplateUpdate,
    NotificationUpdate,
    _validate_event_code_str,
    _validate_quiet_window,
)


@dataclass(frozen=True)
class NotificationActorContext:
    """Resolved authenticated actor for Notification endpoints."""

    actor_type: str  # 'user' | 'customer' | 'super_admin'
    actor_id: int
    tenant_id: Optional[int]
    store_id: Optional[int]
    is_super_admin: bool = False
    user: Optional[User] = None
    customer: Optional[Customer] = None
    super_admin: Optional[SuperAdmin] = None


class NotificationService:
    """Business logic layer for Notifications, Inbox, Preferences, Templates, and Delivery Logs."""

    def __init__(self, db: Session):
        self.db = db
        self.repo = NotificationRepository(db)

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_date_window(date_from: Optional[datetime], date_to: Optional[datetime]) -> None:
        if date_from is not None and date_to is not None and date_from > date_to:
            raise AppException("date_from cannot be greater than date_to", status_code=422)

    @staticmethod
    def _validate_scope_recipients(
        scope: NotificationScope,
        recipients_in: list[NotificationRecipientInput],
    ) -> None:
        if scope == NotificationScope.USER:
            if not recipients_in:
                raise AppException("recipients must include at least one user when scope is 'user'", status_code=422)
            if any(r.recipient_type != NotificationRecipientType.USER for r in recipients_in):
                raise AppException("All recipients must have recipient_type 'user' when scope is 'user'", status_code=422)
        elif scope == NotificationScope.CUSTOMER:
            if not recipients_in:
                raise AppException(
                    "recipients must include at least one customer when scope is 'customer'",
                    status_code=422,
                )
            if any(r.recipient_type != NotificationRecipientType.CUSTOMER for r in recipients_in):
                raise AppException(
                    "All recipients must have recipient_type 'customer' when scope is 'customer'",
                    status_code=422,
                )

    @staticmethod
    def _ensure_non_null_patch_fields(data: object, field_names: tuple[str, ...]) -> None:
        fields = getattr(data, "model_fields_set", set())
        for field_name in field_names:
            if field_name in fields and getattr(data, field_name) is None:
                raise AppException(f"{field_name} cannot be null", status_code=422)

    @staticmethod
    def _to_notification_response(
        notification: Notification,
        recipient_count: int = 0,
        read_count: int = 0,
    ) -> NotificationResponse:
        return NotificationResponse(
            id=notification.id,
            tenant_id=notification.tenant_id,
            store_id=notification.store_id,
            scope=notification.scope,
            event_code=notification.event_code,
            category=notification.category,
            priority=notification.priority,
            title=notification.title,
            message=notification.message,
            data_payload=notification.data_payload,
            entity_type=notification.entity_type,
            entity_id=notification.entity_id,
            sender_type=notification.sender_type,
            sender_id=notification.sender_id,
            status=notification.status,
            scheduled_at=notification.scheduled_at,
            expires_at=notification.expires_at,
            idempotency_key=notification.idempotency_key,
            recipient_count=recipient_count,
            read_count=read_count,
            created_at=notification.created_at,
            updated_at=notification.updated_at,
        )

    @staticmethod
    def _to_template_response(template: NotificationTemplate) -> NotificationTemplateResponse:
        return NotificationTemplateResponse(
            id=template.id,
            tenant_id=template.tenant_id,
            is_platform_default=template.tenant_id is None,
            event_code=template.event_code,
            channel=template.channel,
            locale=template.locale,
            subject_template=template.subject_template,
            body_template=template.body_template,
            external_template_name=template.external_template_name,
            is_active=template.is_active,
            created_at=template.created_at,
            updated_at=template.updated_at,
        )

    @staticmethod
    def _to_inbox_item(
        rec: NotificationRecipient,
        notif: Notification,
    ) -> InboxNotificationItem:
        return InboxNotificationItem(
            recipient_id=rec.id,
            notification_id=notif.id,
            tenant_id=rec.tenant_id,
            store_id=rec.store_id,
            scope=notif.scope,
            event_code=notif.event_code,
            category=notif.category,
            priority=notif.priority,
            title=notif.title,
            message=notif.message,
            data_payload=notif.data_payload,
            entity_type=notif.entity_type,
            entity_id=notif.entity_id,
            sender_type=notif.sender_type,
            is_read=rec.is_read,
            read_at=rec.read_at,
            is_archived=rec.is_archived,
            archived_at=rec.archived_at,
            expires_at=notif.expires_at,
            created_at=rec.created_at,
        )

    def _resolve_and_validate_recipients(
        self,
        *,
        actor: NotificationActorContext,
        effective_tenant_id: Optional[int],
        effective_store_id: Optional[int],
        recipients_in: list[NotificationRecipientInput],
    ) -> list[NotificationRecipient]:
        if not recipients_in:
            return []

        deduped: list[NotificationRecipientInput] = []
        seen: set[tuple[str, int]] = set()
        for item in recipients_in:
            key = (item.recipient_type.value, int(item.recipient_id))
            if key not in seen:
                seen.add(key)
                deduped.append(item)

        user_ids = [
            int(r.recipient_id)
            for r in deduped
            if r.recipient_type == NotificationRecipientType.USER
        ]
        customer_ids = [
            int(r.recipient_id)
            for r in deduped
            if r.recipient_type == NotificationRecipientType.CUSTOMER
        ]
        super_admin_ids = [
            int(r.recipient_id)
            for r in deduped
            if r.recipient_type == NotificationRecipientType.SUPER_ADMIN
        ]

        if not actor.is_super_admin and super_admin_ids:
            raise ForbiddenException("Tenant users cannot target super_admin recipients")

        user_map: dict[int, User] = {}
        if user_ids:
            u_query = self.db.query(User).filter(
                User.id.in_(user_ids),
                User.is_deleted.is_(False),
                User.is_active.is_(True),
            )
            if effective_tenant_id is not None:
                u_query = u_query.filter(User.tenant_id == effective_tenant_id)
            user_map = {u.id: u for u in u_query.all()}
            if len(user_map) != len(set(user_ids)):
                raise NotFoundException("One or more target user recipients were not found")

            if (
                not actor.is_super_admin
                and actor.user is not None
                and not is_tenant_wide_authorized(actor.user, self.db)
                and effective_store_id is not None
            ):
                for u in user_map.values():
                    if u.store_id != effective_store_id:
                        raise ForbiddenException(
                            "Store-scoped users cannot target staff outside their assigned store"
                        )

        cust_map: dict[int, Customer] = {}
        if customer_ids:
            c_query = self.db.query(Customer).filter(
                Customer.id.in_(customer_ids),
                Customer.status == "active",
            )
            if effective_tenant_id is not None:
                c_query = c_query.filter(Customer.tenant_id == effective_tenant_id)
            cust_map = {c.id: c for c in c_query.all()}
            if len(cust_map) != len(set(customer_ids)):
                raise NotFoundException("One or more target customer recipients were not found")

        sa_map: dict[int, SuperAdmin] = {}
        if super_admin_ids:
            sa_map = {
                s.id: s
                for s in self.db.query(SuperAdmin)
                .filter(SuperAdmin.id.in_(super_admin_ids), SuperAdmin.is_active.is_(True))
                .all()
            }
            if len(sa_map) != len(set(super_admin_ids)):
                raise NotFoundException("One or more target super_admin recipients were not found")

        rows: list[NotificationRecipient] = []
        for item in deduped:
            rtype = item.recipient_type.value
            rid = int(item.recipient_id)
            rec_tenant_id = effective_tenant_id
            rec_store_id = effective_store_id

            if rtype == NotificationRecipientType.USER.value:
                target_u = user_map[rid]
                rec_tenant_id = target_u.tenant_id
                rec_store_id = effective_store_id if effective_store_id is not None else target_u.store_id
            elif rtype == NotificationRecipientType.CUSTOMER.value:
                target_c = cust_map[rid]
                rec_tenant_id = target_c.tenant_id
            elif rtype == NotificationRecipientType.SUPER_ADMIN.value:
                rec_tenant_id = None
                rec_store_id = None

            rows.append(
                NotificationRecipient(
                    tenant_id=rec_tenant_id,
                    store_id=rec_store_id,
                    recipient_type=rtype,
                    recipient_id=rid,
                )
            )
        return rows

    def _get_scoped_notification(
        self,
        *,
        actor: NotificationActorContext,
        notification_id: int,
        requested_store_id: Optional[int] = None,
    ) -> Notification:
        notification = self.repo.get_notification(
            notification_id=notification_id,
            tenant_id=None if actor.is_super_admin else actor.tenant_id,
            is_super_admin=actor.is_super_admin,
        )
        if not notification:
            raise NotFoundException("Notification not found")

        if not actor.is_super_admin:
            enforce_single_store_access(
                self.db,
                actor.user,
                notification.store_id,
                active_store_id=requested_store_id,
                cross_store_msg="Access denied: cannot access notifications of another store",
                not_found_msg="Notification not found",
            )
        return notification

    # ------------------------------------------------------------------
    # Management CRUD
    # ------------------------------------------------------------------

    def create_notification(
        self,
        actor: NotificationActorContext,
        data: NotificationCreate,
    ) -> NotificationResponse:
        if data.idempotency_key:
            existing = self.repo.get_by_idempotency_key(data.idempotency_key)
            if existing is not None:
                raise ConflictException("A notification with this idempotency_key already exists")

        if actor.is_super_admin:
            if data.scope != NotificationScope.SYSTEM:
                raise ForbiddenException("Super Admins can only create system-scoped notifications")
            if data.store_id is not None:
                raise AppException("System notifications cannot be bound to a store_id", status_code=422)
            effective_tenant_id: Optional[int] = None
            effective_store_id: Optional[int] = None
            sender_type = NotificationSenderType.SUPER_ADMIN.value
            sender_id = actor.actor_id
        else:
            if data.scope == NotificationScope.SYSTEM:
                raise ForbiddenException("Only Super Admins can create system-scoped notifications")
            effective_tenant_id = actor.tenant_id
            sender_type = NotificationSenderType.USER.value
            sender_id = actor.actor_id
            tenant_wide = is_tenant_wide_authorized(actor.user, self.db)

            if not tenant_wide and data.scope == NotificationScope.TENANT:
                raise ForbiddenException("Store-scoped users cannot create tenant-wide notifications")

            if data.scope == NotificationScope.STORE:
                effective_store_id = resolve_authorized_store_id(
                    self.db,
                    actor.user,
                    data.store_id,
                    allow_tenant_default=False,
                    allow_unscoped_if_tenant_wide=False,
                    cross_store_msg="Access denied: cannot create notification for another store",
                )
            elif data.scope == NotificationScope.TENANT:
                if data.store_id is not None:
                    raise AppException(
                        "store_id must be omitted for tenant-wide notifications",
                        status_code=422,
                    )
                effective_store_id = None
            else:
                effective_store_id = resolve_effective_store_id(
                    self.db,
                    actor.user,
                    data.store_id,
                    require_active=True,
                    cross_store_msg="Access denied: cannot create notification for another store",
                )

        self._validate_scope_recipients(data.scope, data.recipients)

        recipient_rows = self._resolve_and_validate_recipients(
            actor=actor,
            effective_tenant_id=effective_tenant_id,
            effective_store_id=effective_store_id,
            recipients_in=data.recipients,
        )

        notification = Notification(
            tenant_id=effective_tenant_id,
            store_id=effective_store_id,
            scope=data.scope.value,
            event_code=data.event_code,
            category=data.category.value,
            priority=data.priority.value,
            title=data.title,
            message=data.message,
            data_payload=data.data_payload,
            entity_type=data.entity_type,
            entity_id=data.entity_id,
            sender_type=sender_type,
            sender_id=sender_id,
            status=data.status.value,
            scheduled_at=data.scheduled_at,
            expires_at=data.expires_at,
            idempotency_key=data.idempotency_key,
        )

        try:
            self.repo.create_notification(notification)
            for rec in recipient_rows:
                rec.notification_id = notification.id
            self.repo.add_recipients(recipient_rows)
            self.db.commit()
            self.db.refresh(notification)
        except IntegrityError as exc:
            self.db.rollback()
            raise ConflictException(
                "Duplicate notification constraint violation (idempotency_key or recipient)"
            ) from exc
        except Exception:
            self.db.rollback()
            raise

        return self._to_notification_response(
            notification,
            recipient_count=len(recipient_rows),
            read_count=0,
        )

    def list_notifications(
        self,
        actor: NotificationActorContext,
        *,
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
    ) -> NotificationListResponse:
        self._validate_date_window(date_from, date_to)

        effective_store_id: Optional[int] = None
        if not actor.is_super_admin:
            effective_store_id = resolve_effective_store_id(
                self.db,
                actor.user,
                store_id,
                cross_store_msg="Access denied: cannot view notifications for another store",
            )

        items, total, eff_page, eff_size, total_pages, counts = self.repo.list_notifications(
            tenant_id=None if actor.is_super_admin else actor.tenant_id,
            is_super_admin=actor.is_super_admin,
            store_id=effective_store_id,
            category=category,
            event_code=event_code,
            priority=priority,
            status=status,
            scope=scope,
            search=search.strip() if search else None,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
        )

        stats_map = self.repo.get_recipient_stats_map([n.id for n in items])
        responses = [
            self._to_notification_response(
                n,
                recipient_count=stats_map.get(n.id, (0, 0))[0],
                read_count=stats_map.get(n.id, (0, 0))[1],
            )
            for n in items
        ]

        return NotificationListResponse(
            success=True,
            message="Notifications retrieved successfully" if responses else "No notifications found",
            items=responses,
            total=total,
            page=eff_page,
            page_size=eff_size,
            total_pages=total_pages,
            counts=NotificationListCounts(**counts),
        )

    def get_notification(
        self,
        actor: NotificationActorContext,
        notification_id: int,
        store_id: Optional[int] = None,
    ) -> NotificationResponse:
        notification = self._get_scoped_notification(
            actor=actor,
            notification_id=notification_id,
            requested_store_id=store_id,
        )
        stats = self.repo.get_recipient_stats_map([notification.id]).get(notification.id, (0, 0))
        return self._to_notification_response(
            notification,
            recipient_count=stats[0],
            read_count=stats[1],
        )

    def update_notification(
        self,
        actor: NotificationActorContext,
        notification_id: int,
        data: NotificationUpdate,
        store_id: Optional[int] = None,
    ) -> NotificationResponse:
        notification = self._get_scoped_notification(
            actor=actor,
            notification_id=notification_id,
            requested_store_id=store_id,
        )

        if notification.status in (
            NotificationStatus.DISPATCHED.value,
            NotificationStatus.CANCELLED.value,
        ):
            raise ConflictException(
                f"Cannot update notification in '{notification.status}' status"
            )

        fields = data.model_fields_set
        self._ensure_non_null_patch_fields(
            data,
            ("category", "priority", "title", "message", "status"),
        )
        eff_scheduled = data.scheduled_at if "scheduled_at" in fields else notification.scheduled_at
        eff_expires = data.expires_at if "expires_at" in fields else notification.expires_at
        eff_status = data.status.value if ("status" in fields and data.status is not None) else notification.status

        if eff_status == NotificationStatus.SCHEDULED.value and eff_scheduled is None:
            raise AppException("scheduled_at is required when status is 'scheduled'", status_code=422)
        if eff_scheduled is not None and eff_expires is not None and eff_expires <= eff_scheduled:
            raise AppException("expires_at must be later than scheduled_at", status_code=422)
        if "scheduled_at" in fields and data.scheduled_at is not None and data.scheduled_at <= datetime.utcnow():
            raise AppException("scheduled_at must be in the future", status_code=422)
        if "expires_at" in fields and data.expires_at is not None and data.expires_at <= datetime.utcnow():
            raise AppException("expires_at must be in the future", status_code=422)

        if "category" in fields and data.category is not None:
            notification.category = data.category.value
        if "priority" in fields and data.priority is not None:
            notification.priority = data.priority.value
        if "title" in fields and data.title is not None:
            notification.title = data.title
        if "message" in fields and data.message is not None:
            notification.message = data.message
        if "data_payload" in fields:
            notification.data_payload = data.data_payload
        if "entity_type" in fields:
            notification.entity_type = data.entity_type
        if "entity_id" in fields:
            notification.entity_id = data.entity_id
        if "status" in fields and data.status is not None:
            notification.status = data.status.value
        if "scheduled_at" in fields:
            notification.scheduled_at = data.scheduled_at
        if "expires_at" in fields:
            notification.expires_at = data.expires_at

        try:
            self.db.commit()
            self.db.refresh(notification)
        except Exception:
            self.db.rollback()
            raise

        stats = self.repo.get_recipient_stats_map([notification.id]).get(notification.id, (0, 0))
        return self._to_notification_response(
            notification,
            recipient_count=stats[0],
            read_count=stats[1],
        )

    def delete_notification(
        self,
        actor: NotificationActorContext,
        notification_id: int,
        store_id: Optional[int] = None,
    ) -> NotificationDeleteResponse:
        notification = self._get_scoped_notification(
            actor=actor,
            notification_id=notification_id,
            requested_store_id=store_id,
        )
        now = datetime.utcnow()
        notification.is_deleted = True
        notification.deleted_at = now
        try:
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return NotificationDeleteResponse(
            success=True,
            message="Notification deleted successfully",
            deleted_id=notification.id,
        )

    # ------------------------------------------------------------------
    # User / Customer / SuperAdmin Inbox
    # ------------------------------------------------------------------

    def get_my_inbox(
        self,
        actor: NotificationActorContext,
        *,
        is_read: Optional[bool] = None,
        is_archived: Optional[bool] = False,
        category: Optional[str] = None,
        priority: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> InboxListResponse:
        rows, total, eff_page, eff_size, total_pages, counts = self.repo.list_inbox(
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            tenant_id=actor.tenant_id,
            is_read=is_read,
            is_archived=is_archived,
            category=category,
            priority=priority,
            search=search.strip() if search else None,
            page=page,
            page_size=page_size,
        )
        items = [self._to_inbox_item(rec, notif) for rec, notif in rows]
        return InboxListResponse(
            success=True,
            message="Notifications retrieved successfully" if items else "No notifications found",
            items=items,
            total=total,
            page=eff_page,
            page_size=eff_size,
            total_pages=total_pages,
            counts=InboxCounts(**counts),
        )

    def get_my_unread_count(self, actor: NotificationActorContext) -> NotificationCountResponse:
        counts = self.repo.get_unread_counts(
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            tenant_id=actor.tenant_id,
        )
        return NotificationCountResponse(success=True, **counts)

    def _update_recipient_state(
        self,
        *,
        actor: NotificationActorContext,
        notification_id: int,
        action: str,
    ) -> InboxStateActionResponse:
        rec = self.repo.get_recipient_by_notification(
            notification_id=notification_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            tenant_id=actor.tenant_id,
        )
        if not rec:
            raise NotFoundException("Notification not found")

        now = datetime.utcnow()
        if action == "read":
            if not rec.is_read:
                rec.is_read = True
                rec.read_at = now
            msg = "Notification marked as read"
        elif action == "unread":
            if rec.is_read:
                rec.is_read = False
                rec.read_at = None
            msg = "Notification marked as unread"
        elif action == "archive":
            if not rec.is_archived:
                rec.is_archived = True
                rec.archived_at = now
            msg = "Notification archived"
        else:
            raise AppException("Unsupported inbox action", status_code=400)

        try:
            self.db.commit()
            self.db.refresh(rec)
        except Exception:
            self.db.rollback()
            raise

        return InboxStateActionResponse(
            success=True,
            message=msg,
            notification_id=rec.notification_id,
            recipient_id=rec.id,
            is_read=rec.is_read,
            read_at=rec.read_at,
            is_archived=rec.is_archived,
            archived_at=rec.archived_at,
        )

    def mark_as_read(self, actor: NotificationActorContext, notification_id: int) -> InboxStateActionResponse:
        return self._update_recipient_state(actor=actor, notification_id=notification_id, action="read")

    def mark_as_unread(self, actor: NotificationActorContext, notification_id: int) -> InboxStateActionResponse:
        return self._update_recipient_state(actor=actor, notification_id=notification_id, action="unread")

    def archive_notification(self, actor: NotificationActorContext, notification_id: int) -> InboxStateActionResponse:
        return self._update_recipient_state(actor=actor, notification_id=notification_id, action="archive")

    def mark_all_as_read(self, actor: NotificationActorContext) -> MarkAllReadResponse:
        now = datetime.utcnow()
        try:
            updated = self.repo.mark_all_read(
                actor_type=actor.actor_type,
                actor_id=actor.actor_id,
                tenant_id=actor.tenant_id,
                now=now,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return MarkAllReadResponse(
            success=True,
            message=f"Marked {updated} notification(s) as read",
            updated_count=updated,
        )

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------

    @staticmethod
    def _ensure_preference_actor(actor: NotificationActorContext) -> int:
        if actor.is_super_admin or actor.tenant_id is None or actor.actor_type not in (
            NotificationActorType.USER.value,
            NotificationActorType.CUSTOMER.value,
        ):
            raise ForbiddenException(
                "Notification preferences are available only for tenant users and customers"
            )
        return actor.tenant_id

    def get_preferences(self, actor: NotificationActorContext) -> NotificationPreferenceListResponse:
        tenant_id = self._ensure_preference_actor(actor)
        prefs = self.repo.list_preferences(
            tenant_id=tenant_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
        )
        return NotificationPreferenceListResponse(
            success=True,
            message="Preferences retrieved successfully" if prefs else "No custom preferences configured",
            items=[NotificationPreferenceResponse.model_validate(p) for p in prefs],
        )

    def upsert_preference(
        self,
        actor: NotificationActorContext,
        data: NotificationPreferenceCreate,
    ) -> NotificationPreferenceResponse:
        tenant_id = self._ensure_preference_actor(actor)
        pref = self.repo.get_preference(
            tenant_id=tenant_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            event_code=data.event_code,
        )
        if pref is None:
            pref = NotificationPreference(
                tenant_id=tenant_id,
                actor_type=actor.actor_type,
                actor_id=actor.actor_id,
                event_code=data.event_code,
            )

        pref.in_app_enabled = data.in_app_enabled
        pref.email_enabled = data.email_enabled
        pref.sms_enabled = data.sms_enabled
        pref.whatsapp_enabled = data.whatsapp_enabled
        pref.push_enabled = data.push_enabled
        pref.digest_mode = data.digest_mode.value
        pref.quiet_hours_start = data.quiet_hours_start
        pref.quiet_hours_end = data.quiet_hours_end

        try:
            self.repo.save_preference(pref)
            self.db.commit()
            self.db.refresh(pref)
        except IntegrityError as exc:
            self.db.rollback()
            raise ConflictException("Preference already exists for this event") from exc
        except Exception:
            self.db.rollback()
            raise

        return NotificationPreferenceResponse.model_validate(pref)

    def patch_event_preference(
        self,
        actor: NotificationActorContext,
        event_type: str,
        data: NotificationPreferenceUpdate,
    ) -> NotificationPreferenceResponse:
        tenant_id = self._ensure_preference_actor(actor)
        try:
            clean_event = _validate_event_code_str(event_type, allow_global=True)
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc

        pref = self.repo.get_preference(
            tenant_id=tenant_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            event_code=clean_event,
        )
        if pref is None:
            pref = NotificationPreference(
                tenant_id=tenant_id,
                actor_type=actor.actor_type,
                actor_id=actor.actor_id,
                event_code=clean_event,
            )

        fields = data.model_fields_set
        self._ensure_non_null_patch_fields(
            data,
            (
                "in_app_enabled",
                "email_enabled",
                "sms_enabled",
                "whatsapp_enabled",
                "push_enabled",
                "digest_mode",
            ),
        )
        eff_start = data.quiet_hours_start if "quiet_hours_start" in fields else pref.quiet_hours_start
        eff_end = data.quiet_hours_end if "quiet_hours_end" in fields else pref.quiet_hours_end
        try:
            _validate_quiet_window(eff_start, eff_end)
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc

        if "in_app_enabled" in fields and data.in_app_enabled is not None:
            pref.in_app_enabled = data.in_app_enabled
        if "email_enabled" in fields and data.email_enabled is not None:
            pref.email_enabled = data.email_enabled
        if "sms_enabled" in fields and data.sms_enabled is not None:
            pref.sms_enabled = data.sms_enabled
        if "whatsapp_enabled" in fields and data.whatsapp_enabled is not None:
            pref.whatsapp_enabled = data.whatsapp_enabled
        if "push_enabled" in fields and data.push_enabled is not None:
            pref.push_enabled = data.push_enabled
        if "digest_mode" in fields and data.digest_mode is not None:
            pref.digest_mode = data.digest_mode.value
        if "quiet_hours_start" in fields:
            pref.quiet_hours_start = data.quiet_hours_start
        if "quiet_hours_end" in fields:
            pref.quiet_hours_end = data.quiet_hours_end

        try:
            self.repo.save_preference(pref)
            self.db.commit()
            self.db.refresh(pref)
        except IntegrityError as exc:
            self.db.rollback()
            raise ConflictException("Preference conflict for this event") from exc
        except Exception:
            self.db.rollback()
            raise

        return NotificationPreferenceResponse.model_validate(pref)

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    def create_template(
        self,
        actor: NotificationActorContext,
        data: NotificationTemplateCreate,
    ) -> NotificationTemplateResponse:
        target_tenant_id = None if actor.is_super_admin else actor.tenant_id

        dup = self.repo.find_duplicate_template(
            tenant_id=target_tenant_id,
            event_code=data.event_code,
            channel=data.channel.value,
            locale=data.locale,
        )
        if dup is not None:
            raise ConflictException(
                f"Template already exists for event '{data.event_code}', channel '{data.channel.value}', locale '{data.locale}'"
            )

        template = NotificationTemplate(
            tenant_id=target_tenant_id,
            event_code=data.event_code,
            channel=data.channel.value,
            locale=data.locale,
            subject_template=data.subject_template,
            body_template=data.body_template,
            external_template_name=data.external_template_name,
            is_active=data.is_active,
        )

        try:
            self.repo.save_template(template)
            self.db.commit()
            self.db.refresh(template)
        except IntegrityError as exc:
            self.db.rollback()
            raise ConflictException("Duplicate notification template already exists") from exc
        except Exception:
            self.db.rollback()
            raise

        return self._to_template_response(template)

    def list_templates(
        self,
        actor: NotificationActorContext,
        *,
        include_platform_defaults: bool = True,
        event_code: Optional[str] = None,
        channel: Optional[str] = None,
        locale: Optional[str] = None,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> NotificationTemplateListResponse:
        items, total, eff_page, eff_size, total_pages = self.repo.list_templates(
            tenant_id=None if actor.is_super_admin else actor.tenant_id,
            is_super_admin=actor.is_super_admin,
            include_platform_defaults=include_platform_defaults,
            event_code=event_code,
            channel=channel,
            locale=locale,
            is_active=is_active,
            search=search.strip() if search else None,
            page=page,
            page_size=page_size,
        )
        responses = [self._to_template_response(t) for t in items]
        return NotificationTemplateListResponse(
            success=True,
            message="Notification templates retrieved successfully" if responses else "No templates found",
            items=responses,
            total=total,
            page=eff_page,
            page_size=eff_size,
            total_pages=total_pages,
            counts=TotalCountOnly(total=total),
        )

    def get_template(
        self,
        actor: NotificationActorContext,
        template_id: int,
    ) -> NotificationTemplateResponse:
        template = self.repo.get_template_by_id(template_id)
        if not template:
            raise NotFoundException("Notification template not found")

        if actor.is_super_admin:
            return self._to_template_response(template)

        if template.tenant_id is not None and template.tenant_id != actor.tenant_id:
            raise NotFoundException("Notification template not found")
        return self._to_template_response(template)

    def update_template(
        self,
        actor: NotificationActorContext,
        template_id: int,
        data: NotificationTemplateUpdate,
    ) -> NotificationTemplateResponse:
        template = self.repo.get_template_by_id(template_id)
        if not template:
            raise NotFoundException("Notification template not found")

        if actor.is_super_admin:
            if template.tenant_id is not None:
                raise ForbiddenException("Super Admin cannot overwrite tenant-owned templates")
        else:
            if template.tenant_id is None:
                raise ForbiddenException("Tenants cannot modify platform default templates")
            if template.tenant_id != actor.tenant_id:
                raise NotFoundException("Notification template not found")

        dup = self.repo.find_duplicate_template(
            tenant_id=template.tenant_id,
            event_code=data.event_code,
            channel=data.channel.value,
            locale=data.locale,
            exclude_id=template.id,
        )
        if dup is not None:
            raise ConflictException(
                f"Another template already exists for event '{data.event_code}', channel '{data.channel.value}', locale '{data.locale}'"
            )

        template.event_code = data.event_code
        template.channel = data.channel.value
        template.locale = data.locale
        template.subject_template = data.subject_template
        template.body_template = data.body_template
        template.external_template_name = data.external_template_name
        template.is_active = data.is_active

        try:
            self.repo.save_template(template)
            self.db.commit()
            self.db.refresh(template)
        except IntegrityError as exc:
            self.db.rollback()
            raise ConflictException("Duplicate notification template already exists") from exc
        except Exception:
            self.db.rollback()
            raise

        return self._to_template_response(template)

    def delete_template(
        self,
        actor: NotificationActorContext,
        template_id: int,
    ) -> NotificationTemplateDeleteResponse:
        template = self.repo.get_template_by_id(template_id)
        if not template:
            raise NotFoundException("Notification template not found")

        if actor.is_super_admin:
            if template.tenant_id is not None:
                raise ForbiddenException("Super Admin cannot delete tenant-owned templates")
        else:
            if template.tenant_id is None:
                raise ForbiddenException("Tenants cannot delete platform default templates")
            if template.tenant_id != actor.tenant_id:
                raise NotFoundException("Notification template not found")

        deleted_id = template.id
        try:
            self.repo.delete_template(template)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return NotificationTemplateDeleteResponse(
            success=True,
            message="Notification template deleted successfully",
            deleted_id=deleted_id,
        )

    # ------------------------------------------------------------------
    # Delivery Logs
    # ------------------------------------------------------------------

    def get_delivery_logs(
        self,
        actor: NotificationActorContext,
        notification_id: int,
        *,
        store_id: Optional[int] = None,
        channel: Optional[str] = None,
        status: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> NotificationDeliveryLogListResponse:
        self._validate_date_window(date_from, date_to)
        self._get_scoped_notification(
            actor=actor,
            notification_id=notification_id,
            requested_store_id=store_id,
        )

        items, total, eff_page, eff_size, total_pages, counts = self.repo.list_delivery_logs(
            notification_id=notification_id,
            channel=channel,
            status=status,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
        )

        return NotificationDeliveryLogListResponse(
            success=True,
            message="Delivery logs retrieved successfully" if items else "No delivery logs found",
            items=[NotificationDeliveryLogResponse.model_validate(item) for item in items],
            total=total,
            page=eff_page,
            page_size=eff_size,
            total_pages=total_pages,
            counts=DeliveryLogCounts(**counts),
        )
