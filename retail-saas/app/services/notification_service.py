from dataclasses import dataclass
from datetime import datetime
import logging
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import (
    AppException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from app.core.security import (
    enforce_single_store_access,
    get_user_assigned_store_ids,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.customer import Customer
from app.models.notification import (
    DeliveryStatus,
    Notification,
    NotificationActorType,
    NotificationChannel,
    NotificationDeliveryLog,
    NotificationPreference,
    NotificationPriority,
    NotificationRecipient,
    NotificationRecipientType,
    NotificationScope,
    NotificationSenderType,
    NotificationStatus,
    NotificationTemplate,
)
from app.models.role import Role
from app.models.super_admin import SuperAdmin
from app.models.tenant import Tenant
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
    NotificationTemplatePreviewResponse,
    NotificationTemplateResponse,
    NotificationTemplateUpdate,
    NotificationUpdate,
    _validate_event_code_str,
    _validate_quiet_window,
)
from app.services.notification_dispatcher import (
    deliver_channel_log,
    notification_realtime_manager,
    render_template_text,
    resolve_channel_decision,
)

logger = logging.getLogger(__name__)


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
            target_roles=notification.target_roles,
            channels=notification.channels,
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
                    if effective_store_id not in get_user_assigned_store_ids(u, self.db):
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

    def _resolve_role_based_recipients(
        self,
        *,
        scope: str,
        effective_tenant_id: Optional[int],
        effective_store_id: Optional[int],
        target_roles: Optional[list[str]] = None,
        include_tenant_admins: bool = True,
    ) -> list[NotificationRecipient]:
        role_set = {r.strip().lower() for r in (target_roles or []) if r and r.strip()}
        rows: list[NotificationRecipient] = []
        seen: set[tuple[str, int]] = set()

        if scope == NotificationScope.SYSTEM.value:
            include_super_admins = (not role_set) or ("super_admin" in role_set) or ("superadmin" in role_set)
            if include_super_admins:
                for sa in self.db.query(SuperAdmin).filter(SuperAdmin.is_active.is_(True)).all():
                    key = (NotificationRecipientType.SUPER_ADMIN.value, sa.id)
                    if key not in seen:
                        seen.add(key)
                        rows.append(
                            NotificationRecipient(
                                tenant_id=None,
                                store_id=None,
                                recipient_type=NotificationRecipientType.SUPER_ADMIN.value,
                                recipient_id=sa.id,
                            )
                        )

            user_roles = {r for r in role_set if r not in ("super_admin", "superadmin")}
            if user_roles or not role_set:
                desired_roles = user_roles if user_roles else {"owner", "admin"}
                users = (
                    self.db.query(User)
                    .join(Role, Role.id == User.role_id)
                    .join(Tenant, Tenant.id == User.tenant_id)
                    .filter(
                        User.is_active.is_(True),
                        User.is_deleted.is_(False),
                        Tenant.is_active.is_(True),
                    )
                    .all()
                )
                for u in users:
                    rname = (u.role.name or "").strip().lower() if u.role else ""
                    if rname in desired_roles:
                        key = (NotificationRecipientType.USER.value, u.id)
                        if key not in seen:
                            seen.add(key)
                            rows.append(
                                NotificationRecipient(
                                    tenant_id=u.tenant_id,
                                    store_id=u.store_id,
                                    recipient_type=NotificationRecipientType.USER.value,
                                    recipient_id=u.id,
                                )
                            )
            return rows

        if effective_tenant_id is None:
            return []

        users = (
            self.db.query(User)
            .options(joinedload(User.role))
            .filter(
                User.tenant_id == effective_tenant_id,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
            )
            .all()
        )
        for u in users:
            rname = (u.role.name or "").strip().lower() if u.role else ""
            rperms = (u.role.permissions or []) if u.role else []
            is_admin_role = rname in ("owner", "admin", "superadmin") or ("*" in rperms)

            if scope == NotificationScope.STORE.value and effective_store_id is not None:
                u_store_ids = get_user_assigned_store_ids(u, self.db)
                in_target_store = effective_store_id in u_store_ids
                tenant_wide_admin = (not u_store_ids) and is_admin_role and include_tenant_admins
                if not (in_target_store or tenant_wide_admin):
                    continue

            if role_set:
                matches_role = rname in role_set or (
                    include_tenant_admins and is_admin_role and rname in ("owner", "admin") and (
                        "owner" in role_set or "admin" in role_set
                    )
                )
                if not matches_role:
                    continue

            key = (NotificationRecipientType.USER.value, u.id)
            if key not in seen:
                seen.add(key)
                rows.append(
                    NotificationRecipient(
                        tenant_id=u.tenant_id,
                        store_id=effective_store_id if effective_store_id is not None else u.store_id,
                        recipient_type=NotificationRecipientType.USER.value,
                        recipient_id=u.id,
                    )
                )
        return rows

    def _resolve_contact_destinations(
        self,
        recipients: list[NotificationRecipient],
    ) -> dict[tuple[str, int], dict[str, Optional[str]]]:
        user_ids = [r.recipient_id for r in recipients if r.recipient_type == NotificationRecipientType.USER.value]
        cust_ids = [r.recipient_id for r in recipients if r.recipient_type == NotificationRecipientType.CUSTOMER.value]
        sa_ids = [r.recipient_id for r in recipients if r.recipient_type == NotificationRecipientType.SUPER_ADMIN.value]
        contacts: dict[tuple[str, int], dict[str, Optional[str]]] = {}

        if user_ids:
            for u in self.db.query(User).filter(User.id.in_(user_ids)).all():
                contacts[(NotificationRecipientType.USER.value, u.id)] = {
                    "email": u.email,
                    "phone": u.phone,
                    "whatsapp": u.phone,
                }
        if cust_ids:
            for c in self.db.query(Customer).filter(Customer.id.in_(cust_ids)).all():
                wa_phone = c.phone if getattr(c, "whatsapp_opt_in", True) is not False else None
                contacts[(NotificationRecipientType.CUSTOMER.value, c.id)] = {
                    "email": c.email,
                    "phone": c.phone,
                    "whatsapp": wa_phone,
                }
        if sa_ids:
            for sa in self.db.query(SuperAdmin).filter(SuperAdmin.id.in_(sa_ids)).all():
                contacts[(NotificationRecipientType.SUPER_ADMIN.value, sa.id)] = {
                    "email": getattr(sa, "email", None),
                    "phone": getattr(sa, "phone", None),
                    "whatsapp": None,
                }
        return contacts

    def _prepare_and_dispatch(
        self,
        *,
        notification: Notification,
        recipient_rows: list[NotificationRecipient],
        channels: list[str],
        now: Optional[datetime] = None,
    ) -> tuple[list[NotificationRecipient], list[NotificationDeliveryLog]]:
        """
        Enforce actor channel preferences, quiet hours, digest mode, create delivery logs,
        and return (kept_in_app_recipients, delivery_logs).
        """
        now_dt = now or datetime.utcnow()
        contacts = self._resolve_contact_destinations(recipient_rows)
        kept_recipients: list[NotificationRecipient] = []
        delivery_logs: list[NotificationDeliveryLog] = []
        channel_list = channels or [NotificationChannel.IN_APP.value]

        for rec in recipient_rows:
            pref = self.repo.get_effective_preference(
                tenant_id=rec.tenant_id,
                actor_type=rec.recipient_type,
                actor_id=rec.recipient_id,
                event_code=notification.event_code,
            )

            in_app_allowed = True
            if NotificationChannel.IN_APP.value in channel_list:
                action, _, _ = resolve_channel_decision(
                    channel=NotificationChannel.IN_APP.value,
                    priority=notification.priority,
                    pref=pref,
                    now_dt=now_dt,
                )
                in_app_allowed = action != "skip"

            if in_app_allowed:
                kept_recipients.append(rec)

        return kept_recipients, delivery_logs

    def _finalize_delivery_logs_and_realtime(
        self,
        *,
        notification: Notification,
        all_target_recipients: list[NotificationRecipient],
        kept_recipients: list[NotificationRecipient],
        channels: list[str],
    ) -> None:
        now_dt = datetime.utcnow()
        contacts = self._resolve_contact_destinations(all_target_recipients)
        kept_by_key = {(r.recipient_type, r.recipient_id): r for r in kept_recipients}
        channel_list = channels or [NotificationChannel.IN_APP.value]
        logs: list[NotificationDeliveryLog] = []

        for rec in all_target_recipients:
            key = (rec.recipient_type, rec.recipient_id)
            persisted_rec = kept_by_key.get(key)
            pref = self.repo.get_effective_preference(
                tenant_id=rec.tenant_id,
                actor_type=rec.recipient_type,
                actor_id=rec.recipient_id,
                event_code=notification.event_code,
            )
            dest_info = contacts.get(key, {})

            for ch in channel_list:
                action, next_retry_at, skip_reason = resolve_channel_decision(
                    channel=ch,
                    priority=notification.priority,
                    pref=pref,
                    now_dt=now_dt,
                )
                dest_val: Optional[str] = None
                if ch == NotificationChannel.IN_APP.value:
                    dest_val = f"{rec.recipient_type}:{rec.recipient_id}"
                elif ch == NotificationChannel.EMAIL.value:
                    dest_val = dest_info.get("email")
                elif ch == NotificationChannel.SMS.value:
                    dest_val = dest_info.get("phone")
                elif ch == NotificationChannel.WHATSAPP.value:
                    dest_val = dest_info.get("whatsapp")

                log = NotificationDeliveryLog(
                    tenant_id=notification.tenant_id,
                    notification_id=notification.id,
                    recipient_id=persisted_rec.id if persisted_rec is not None else None,
                    channel=ch,
                    destination=dest_val,
                    status=DeliveryStatus.PENDING.value,
                    attempt_count=0,
                    max_attempts=3,
                )

                if action == "skip":
                    log.status = DeliveryStatus.SKIPPED.value
                    log.error_message = skip_reason
                elif action == "queue":
                    log.status = DeliveryStatus.QUEUED.value
                    log.next_retry_at = next_retry_at
                    log.error_message = skip_reason
                else:
                    deliver_channel_log(self.db, log, notification)

                logs.append(log)

        self.repo.add_delivery_logs(logs)
        self.db.flush()

        for rec in kept_recipients:
            try:
                counts = self.repo.get_unread_counts(
                    actor_type=rec.recipient_type,
                    actor_id=rec.recipient_id,
                    tenant_id=rec.tenant_id,
                )
                item_payload = self._to_inbox_item(rec, notification).model_dump(mode="json")
                notification_realtime_manager.push_sync(
                    rec.recipient_type,
                    rec.recipient_id,
                    {
                        "type": "notification",
                        "notification": item_payload,
                        "unread_count": counts["unread_count"],
                        "critical_unread_count": counts["critical_unread_count"],
                    },
                )
            except Exception:
                pass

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

        if data.idempotency_key:
            existing = self.repo.get_by_idempotency_key(
                data.idempotency_key,
                tenant_id=effective_tenant_id,
            )
            if existing is not None:
                raise ConflictException("A notification with this idempotency_key already exists")

        self._validate_scope_recipients(data.scope, data.recipients)

        if data.recipients:
            recipient_rows = self._resolve_and_validate_recipients(
                actor=actor,
                effective_tenant_id=effective_tenant_id,
                effective_store_id=effective_store_id,
                recipients_in=data.recipients,
            )
        elif data.scope in (
            NotificationScope.SYSTEM,
            NotificationScope.TENANT,
            NotificationScope.STORE,
        ):
            recipient_rows = self._resolve_role_based_recipients(
                scope=data.scope.value,
                effective_tenant_id=effective_tenant_id,
                effective_store_id=effective_store_id,
                target_roles=data.target_roles,
                include_tenant_admins=True,
            )
        else:
            recipient_rows = []

        channel_values = (
            [ch.value for ch in data.channels]
            if data.channels
            else [NotificationChannel.IN_APP.value]
        )

        final_title = data.title
        final_message = data.message
        if data.template_context is not None:
            tpl = self.repo.resolve_template(
                tenant_id=effective_tenant_id,
                event_code=data.event_code,
                channel=NotificationChannel.IN_APP.value,
            )
            if tpl is not None:
                if tpl.subject_template:
                    final_title = render_template_text(tpl.subject_template, data.template_context) or final_title
                final_message = render_template_text(tpl.body_template, data.template_context) or final_message

        notification = Notification(
            tenant_id=effective_tenant_id,
            store_id=effective_store_id,
            scope=data.scope.value,
            event_code=data.event_code,
            category=data.category.value,
            priority=data.priority.value,
            title=final_title,
            message=final_message,
            data_payload=data.data_payload,
            target_roles=data.target_roles,
            channels=channel_values,
            entity_type=data.entity_type,
            entity_id=data.entity_id,
            sender_type=sender_type,
            sender_id=sender_id,
            status=data.status.value,
            scheduled_at=data.scheduled_at,
            expires_at=data.expires_at,
            idempotency_key=data.idempotency_key,
        )

        kept_recipients = recipient_rows
        if notification.status == NotificationStatus.DISPATCHED.value:
            kept_recipients, _ = self._prepare_and_dispatch(
                notification=notification,
                recipient_rows=recipient_rows,
                channels=channel_values,
            )

        try:
            self.repo.create_notification(notification)
            for rec in kept_recipients:
                rec.notification_id = notification.id
            self.repo.add_recipients(kept_recipients)
            if notification.status == NotificationStatus.DISPATCHED.value:
                self._finalize_delivery_logs_and_realtime(
                    notification=notification,
                    all_target_recipients=recipient_rows,
                    kept_recipients=kept_recipients,
                    channels=channel_values,
                )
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
            recipient_count=len(kept_recipients),
            read_count=0,
        )

    def list_notifications(
        self,
        actor: NotificationActorContext,
        *,
        tenant_id: Optional[int] = None,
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
            effective_tenant_id = actor.tenant_id
        else:
            effective_tenant_id = tenant_id
            effective_store_id = store_id

        items, total, eff_page, eff_size, total_pages, counts = self.repo.list_notifications(
            tenant_id=effective_tenant_id,
            is_super_admin=actor.is_super_admin,
            include_all_tenants=include_all_tenants,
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
        if "target_roles" in fields:
            notification.target_roles = data.target_roles
        if "channels" in fields and data.channels is not None:
            notification.channels = [ch.value for ch in data.channels]

        if notification.status == NotificationStatus.DISPATCHED.value:
            notification.scheduled_at = None

        if "recipients" in fields and data.recipients is not None:
            self._validate_scope_recipients(NotificationScope(notification.scope), data.recipients)
            new_rows = self._resolve_and_validate_recipients(
                actor=actor,
                effective_tenant_id=notification.tenant_id,
                effective_store_id=notification.store_id,
                recipients_in=data.recipients,
            )
            for rec in new_rows:
                rec.notification_id = notification.id
            self.repo.replace_recipients(notification.id, new_rows)
        elif "target_roles" in fields and notification.scope in (
            NotificationScope.SYSTEM.value,
            NotificationScope.TENANT.value,
            NotificationScope.STORE.value,
        ):
            new_rows = self._resolve_role_based_recipients(
                scope=notification.scope,
                effective_tenant_id=notification.tenant_id,
                effective_store_id=notification.store_id,
                target_roles=notification.target_roles,
                include_tenant_admins=True,
            )
            for rec in new_rows:
                rec.notification_id = notification.id
            self.repo.replace_recipients(notification.id, new_rows)

        if notification.status == NotificationStatus.DISPATCHED.value:
            current_recipients = (
                self.db.query(NotificationRecipient)
                .filter(
                    NotificationRecipient.notification_id == notification.id,
                    NotificationRecipient.is_deleted.is_(False),
                )
                .all()
            )
            channels_list = notification.channels or [NotificationChannel.IN_APP.value]
            kept_recipients, _ = self._prepare_and_dispatch(
                notification=notification,
                recipient_rows=current_recipients,
                channels=channels_list,
            )
            kept_keys = {(r.recipient_type, r.recipient_id) for r in kept_recipients}
            for rec in current_recipients:
                if (rec.recipient_type, rec.recipient_id) not in kept_keys:
                    self.db.delete(rec)
            self.db.flush()
            self._finalize_delivery_logs_and_realtime(
                notification=notification,
                all_target_recipients=current_recipients,
                kept_recipients=kept_recipients,
                channels=channels_list,
            )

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
        elif action == "unarchive":
            if rec.is_archived:
                rec.is_archived = False
                rec.archived_at = None
            msg = "Notification unarchived"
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

    def unarchive_notification(self, actor: NotificationActorContext, notification_id: int) -> InboxStateActionResponse:
        return self._update_recipient_state(actor=actor, notification_id=notification_id, action="unarchive")

    def delete_my_notification(self, actor: NotificationActorContext, notification_id: int) -> NotificationDeleteResponse:
        rec = self.repo.get_recipient_by_notification(
            notification_id=notification_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            tenant_id=actor.tenant_id,
        )
        if not rec:
            raise NotFoundException("Notification not found")
        rec.is_deleted = True
        rec.deleted_at = datetime.utcnow()
        try:
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return NotificationDeleteResponse(
            success=True,
            message="Notification removed from inbox",
            deleted_id=notification_id,
        )

    def mark_selected_read(
        self,
        actor: NotificationActorContext,
        notification_ids: list[int],
    ) -> MarkAllReadResponse:
        now = datetime.utcnow()
        try:
            updated = self.repo.mark_all_read(
                actor_type=actor.actor_type,
                actor_id=actor.actor_id,
                tenant_id=actor.tenant_id,
                now=now,
                notification_ids=notification_ids,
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

    def preview_template(
        self,
        actor: NotificationActorContext,
        template_id: int,
        context: dict[str, Any],
    ) -> NotificationTemplatePreviewResponse:
        tpl_resp = self.get_template(actor, template_id)
        return NotificationTemplatePreviewResponse(
            template_id=tpl_resp.id,
            event_code=tpl_resp.event_code,
            channel=tpl_resp.channel,
            locale=tpl_resp.locale,
            rendered_subject=render_template_text(tpl_resp.subject_template, context),
            rendered_body=render_template_text(tpl_resp.body_template, context) or tpl_resp.body_template,
        )

    # ------------------------------------------------------------------
    # Scheduled Dispatch & Domain Event Emitter
    # ------------------------------------------------------------------

    def dispatch_due_scheduled(self, limit: int = 100) -> int:
        now = datetime.utcnow()
        due = self.repo.list_due_scheduled_notifications(now=now, limit=limit)
        dispatched_count = 0
        for notif in due:
            try:
                notif.status = NotificationStatus.DISPATCHED.value
                notif.scheduled_at = None
                existing_recs = (
                    self.db.query(NotificationRecipient)
                    .filter(
                        NotificationRecipient.notification_id == notif.id,
                        NotificationRecipient.is_deleted.is_(False),
                    )
                    .all()
                )
                if not existing_recs and notif.scope in (
                    NotificationScope.SYSTEM.value,
                    NotificationScope.TENANT.value,
                    NotificationScope.STORE.value,
                ):
                    existing_recs = self._resolve_role_based_recipients(
                        scope=notif.scope,
                        effective_tenant_id=notif.tenant_id,
                        effective_store_id=notif.store_id,
                        target_roles=notif.target_roles,
                        include_tenant_admins=True,
                    )
                    for rec in existing_recs:
                        rec.notification_id = notif.id
                    self.repo.add_recipients(existing_recs)

                channels_list = notif.channels or [NotificationChannel.IN_APP.value]
                kept_recs, _ = self._prepare_and_dispatch(
                    notification=notif,
                    recipient_rows=existing_recs,
                    channels=channels_list,
                    now=now,
                )
                kept_keys = {(r.recipient_type, r.recipient_id) for r in kept_recs}
                for rec in existing_recs:
                    if (rec.recipient_type, rec.recipient_id) not in kept_keys:
                        self.db.delete(rec)
                self.db.flush()
                self._finalize_delivery_logs_and_realtime(
                    notification=notif,
                    all_target_recipients=existing_recs,
                    kept_recipients=kept_recs,
                    channels=channels_list,
                )
                self.db.commit()
                dispatched_count += 1
            except Exception as exc:
                self.db.rollback()
                logger.warning("Failed to dispatch scheduled notification %s: %s", notif.id, exc)
        return dispatched_count

    @classmethod
    def emit_event(
        cls,
        db: Session,
        *,
        tenant_id: Optional[int],
        store_id: Optional[int] = None,
        event_code: str,
        category: str,
        priority: str = NotificationPriority.NORMAL.value,
        title: str,
        message: str,
        target_roles: Optional[list[str]] = None,
        include_tenant_admins: bool = True,
        customer_id: Optional[int] = None,
        user_ids: Optional[list[int]] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[int] = None,
        data_payload: Optional[dict[str, Any]] = None,
        channels: Optional[list[str]] = None,
        idempotency_key: Optional[str] = None,
        actor_user_id: Optional[int] = None,
        template_context: Optional[dict[str, Any]] = None,
    ) -> Optional[Notification]:
        """
        Fail-safe domain event emitter for role-wise & customer notifications.
        Never raises to callers so core business transactions cannot be disrupted.
        """
        try:
            svc = cls(db)
            if idempotency_key:
                existing = svc.repo.get_by_idempotency_key(idempotency_key, tenant_id=tenant_id)
                if existing is not None:
                    return existing

            scope = (
                NotificationScope.SYSTEM.value
                if tenant_id is None
                else (NotificationScope.STORE.value if store_id is not None else NotificationScope.TENANT.value)
            )
            channel_list = channels or [NotificationChannel.IN_APP.value]

            final_title = title
            final_message = message
            if template_context:
                tpl = svc.repo.resolve_template(
                    tenant_id=tenant_id,
                    event_code=event_code,
                    channel=NotificationChannel.IN_APP.value,
                )
                if tpl is not None:
                    if tpl.subject_template:
                        final_title = render_template_text(tpl.subject_template, template_context) or final_title
                    final_message = render_template_text(tpl.body_template, template_context) or final_message

            recipients: list[NotificationRecipient] = []
            seen: set[tuple[str, int]] = set()

            if target_roles is not None or (not user_ids and customer_id is None):
                role_rows = svc._resolve_role_based_recipients(
                    scope=scope,
                    effective_tenant_id=tenant_id,
                    effective_store_id=store_id,
                    target_roles=target_roles,
                    include_tenant_admins=include_tenant_admins,
                )
                for r in role_rows:
                    key = (r.recipient_type, r.recipient_id)
                    if key not in seen:
                        seen.add(key)
                        recipients.append(r)

            if user_ids:
                active_users = (
                    db.query(User)
                    .filter(
                        User.id.in_(list(set(user_ids))),
                        User.is_active.is_(True),
                        User.is_deleted.is_(False),
                    )
                    .all()
                )
                for u in active_users:
                    if tenant_id is not None and u.tenant_id != tenant_id:
                        continue
                    key = (NotificationRecipientType.USER.value, u.id)
                    if key not in seen:
                        seen.add(key)
                        recipients.append(
                            NotificationRecipient(
                                tenant_id=u.tenant_id,
                                store_id=store_id if store_id is not None else u.store_id,
                                recipient_type=NotificationRecipientType.USER.value,
                                recipient_id=u.id,
                            )
                        )

            if customer_id is not None:
                cust = (
                    db.query(Customer)
                    .filter(Customer.id == customer_id, Customer.status == "active")
                    .first()
                )
                if cust and (tenant_id is None or cust.tenant_id == tenant_id):
                    key = (NotificationRecipientType.CUSTOMER.value, cust.id)
                    if key not in seen:
                        seen.add(key)
                        recipients.append(
                            NotificationRecipient(
                                tenant_id=cust.tenant_id,
                                store_id=store_id,
                                recipient_type=NotificationRecipientType.CUSTOMER.value,
                                recipient_id=cust.id,
                            )
                        )

            if not recipients:
                return None

            notif = Notification(
                tenant_id=tenant_id,
                store_id=store_id,
                scope=scope,
                event_code=event_code,
                category=category,
                priority=priority,
                title=final_title,
                message=final_message,
                data_payload=data_payload,
                target_roles=[r.strip().lower() for r in target_roles] if target_roles else None,
                channels=channel_list,
                entity_type=entity_type,
                entity_id=entity_id,
                sender_type=(
                    NotificationSenderType.USER.value
                    if actor_user_id is not None
                    else NotificationSenderType.SYSTEM.value
                ),
                sender_id=actor_user_id,
                status=NotificationStatus.DISPATCHED.value,
                idempotency_key=idempotency_key,
            )
            kept_recipients, _ = svc._prepare_and_dispatch(
                notification=notif,
                recipient_rows=recipients,
                channels=channel_list,
            )
            svc.repo.create_notification(notif)
            for rec in kept_recipients:
                rec.notification_id = notif.id
            svc.repo.add_recipients(kept_recipients)
            svc._finalize_delivery_logs_and_realtime(
                notification=notif,
                all_target_recipients=recipients,
                kept_recipients=kept_recipients,
                channels=channel_list,
            )
            db.commit()
            db.refresh(notif)
            return notif
        except Exception as exc:
            try:
                db.rollback()
            except Exception:
                pass
            logger.warning("NotificationService.emit_event(%s) failed: %s", event_code, exc)
            return None
