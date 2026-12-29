from datetime import datetime, time
from enum import Enum
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.store import Store
    from app.models.tenant import Tenant


class NotificationScope(str, Enum):
    """Visibility and audience scope of a notification."""

    SYSTEM = "system"
    TENANT = "tenant"
    STORE = "store"
    USER = "user"
    CUSTOMER = "customer"


class NotificationCategory(str, Enum):
    """High-level functional category for filtering and grouping."""

    ORDER = "order"
    PAYMENT = "payment"
    INVENTORY = "inventory"
    PROCUREMENT = "procurement"
    CRM = "crm"
    RBAC = "rbac"
    SYSTEM = "system"
    BILLING = "billing"


class NotificationPriority(str, Enum):
    """Urgency level of a notification."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


class NotificationStatus(str, Enum):
    """Lifecycle status of the master notification record."""

    DRAFT = "draft"
    SCHEDULED = "scheduled"
    DISPATCHED = "dispatched"
    CANCELLED = "cancelled"


class NotificationSenderType(str, Enum):
    """Actor category that originated the notification."""

    SYSTEM = "system"
    USER = "user"
    SUPER_ADMIN = "super_admin"


class NotificationRecipientType(str, Enum):
    """Target actor category for an inbox record."""

    USER = "user"
    CUSTOMER = "customer"
    SUPER_ADMIN = "super_admin"


class NotificationActorType(str, Enum):
    """Actor category owning notification preferences."""

    USER = "user"
    CUSTOMER = "customer"


class NotificationChannel(str, Enum):
    """Supported delivery channels."""

    IN_APP = "in_app"
    EMAIL = "email"
    SMS = "sms"
    WHATSAPP = "whatsapp"
    PUSH = "push"


class DigestMode(str, Enum):
    """Delivery cadence preference."""

    IMMEDIATE = "immediate"
    DAILY_DIGEST = "daily_digest"


class DeliveryStatus(str, Enum):
    """Per-channel transport delivery lifecycle status."""

    PENDING = "pending"
    QUEUED = "queued"
    SENT = "sent"
    DELIVERED = "delivered"
    FAILED = "failed"
    SKIPPED = "skipped"


_BIGINT_PK = BigInteger().with_variant(Integer, "sqlite")


class Notification(Base, TimestampMixin):
    """Master notification event/broadcast record shared across its recipients."""

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint(
            "tenant_scope_key",
            "idempotency_key",
            name="uq_notifications_tenant_idempotency_key",
        ),
        Index("ix_notifications_tenant_created", "tenant_id", "created_at"),
        Index("ix_notifications_tenant_store_cat", "tenant_id", "store_id", "category"),
        Index("ix_notifications_entity", "entity_type", "entity_id"),
        Index("ix_notifications_status_sched", "status", "scheduled_at"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    # Nullable only when scope == 'system' (platform-wide SuperAdmin announcements).
    tenant_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=True,
        index=True,
    )
    tenant_scope_key: Mapped[int] = mapped_column(
        Integer,
        Computed("COALESCE(tenant_id, 0)", persisted=False),
        nullable=False,
    )
    store_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("stores.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    scope: Mapped[str] = mapped_column(
        String(30),
        default=NotificationScope.TENANT.value,
        nullable=False,
        index=True,
    )
    event_code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    category: Mapped[str] = mapped_column(
        String(50),
        default=NotificationCategory.SYSTEM.value,
        nullable=False,
        index=True,
    )
    priority: Mapped[str] = mapped_column(
        String(20),
        default=NotificationPriority.NORMAL.value,
        nullable=False,
        index=True,
    )

    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    data_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    target_roles: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    channels: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)

    entity_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    entity_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    sender_type: Mapped[str] = mapped_column(
        String(30),
        default=NotificationSenderType.SYSTEM.value,
        nullable=False,
    )
    sender_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    status: Mapped[str] = mapped_column(
        String(30),
        default=NotificationStatus.DISPATCHED.value,
        nullable=False,
        index=True,
    )
    scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(191),
        nullable=True,
    )

    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    tenant: Mapped[Optional["Tenant"]] = relationship("Tenant")
    store: Mapped[Optional["Store"]] = relationship("Store")
    recipients: Mapped[list["NotificationRecipient"]] = relationship(
        "NotificationRecipient",
        back_populates="notification",
        cascade="all, delete-orphan",
    )
    delivery_logs: Mapped[list["NotificationDeliveryLog"]] = relationship(
        "NotificationDeliveryLog",
        back_populates="notification",
        cascade="all, delete-orphan",
    )


class NotificationRecipient(Base, TimestampMixin):
    """Per-actor inbox entry enabling independent read, archive, and soft-delete state."""

    __tablename__ = "notification_recipients"
    __table_args__ = (
        UniqueConstraint(
            "notification_id",
            "recipient_type",
            "recipient_id",
            name="uq_notif_recipient",
        ),
        Index(
            "ix_notif_recipient_inbox",
            "tenant_id",
            "recipient_type",
            "recipient_id",
            "is_deleted",
            "is_archived",
            "is_read",
            "created_at",
        ),
        Index("ix_notif_recipient_actor", "recipient_type", "recipient_id", "is_deleted"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    notification_id: Mapped[int] = mapped_column(
        _BIGINT_PK,
        ForeignKey("notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Nullable only when recipient_type == 'super_admin'.
    tenant_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=True,
        index=True,
    )
    store_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("stores.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    recipient_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    recipient_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)

    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    notification: Mapped["Notification"] = relationship(
        "Notification",
        back_populates="recipients",
    )
    tenant: Mapped[Optional["Tenant"]] = relationship("Tenant")
    store: Mapped[Optional["Store"]] = relationship("Store")
    delivery_logs: Mapped[list["NotificationDeliveryLog"]] = relationship(
        "NotificationDeliveryLog",
        back_populates="recipient",
    )


class NotificationPreference(Base, TimestampMixin):
    """Per-actor global and event-specific notification channel preferences."""

    __tablename__ = "notification_preferences"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "actor_type",
            "actor_id",
            "event_code",
            name="uq_notif_pref_actor_event",
        ),
        Index("ix_notif_pref_actor_lookup", "tenant_id", "actor_type", "actor_id"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )
    actor_type: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    actor_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    event_code: Mapped[str] = mapped_column(
        String(100),
        default="GLOBAL",
        nullable=False,
        index=True,
    )

    in_app_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    email_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sms_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    whatsapp_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    push_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    digest_mode: Mapped[str] = mapped_column(
        String(30),
        default=DigestMode.IMMEDIATE.value,
        nullable=False,
    )
    quiet_hours_start: Mapped[Optional[time]] = mapped_column(Time, nullable=True)
    quiet_hours_end: Mapped[Optional[time]] = mapped_column(Time, nullable=True)

    tenant: Mapped["Tenant"] = relationship("Tenant")


class NotificationTemplate(Base, TimestampMixin):
    """Multi-locale notification templates supporting platform defaults and tenant overrides."""

    __tablename__ = "notification_templates"
    __table_args__ = (
        UniqueConstraint(
            "tenant_scope_key",
            "event_code",
            "channel",
            "locale",
            name="uq_notif_template_scope_event_channel_locale",
        ),
        Index(
            "ix_notif_template_lookup",
            "tenant_id",
            "event_code",
            "channel",
            "is_active",
        ),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    # Nullable for platform default templates; omit ondelete CASCADE so MySQL 8
    # allows the virtual generated tenant_scope_key column on tenant_id.
    tenant_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=True,
        index=True,
    )
    tenant_scope_key: Mapped[int] = mapped_column(
        Integer,
        Computed("COALESCE(tenant_id, 0)", persisted=False),
        nullable=False,
    )

    event_code: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    locale: Mapped[str] = mapped_column(String(16), default="en", nullable=False)

    subject_template: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    body_template: Mapped[str] = mapped_column(Text, nullable=False)
    external_template_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)

    tenant: Mapped[Optional["Tenant"]] = relationship("Tenant")


class NotificationDeliveryLog(Base, TimestampMixin):
    """Per-channel delivery attempt, provider tracking, and retry audit log."""

    __tablename__ = "notification_delivery_logs"
    __table_args__ = (
        Index("ix_notif_delivery_retry", "tenant_id", "status", "next_retry_at"),
        Index("ix_notif_delivery_notif_chan", "notification_id", "channel"),
        Index("ix_notif_delivery_created", "tenant_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=True,
        index=True,
    )
    notification_id: Mapped[int] = mapped_column(
        _BIGINT_PK,
        ForeignKey("notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Nullable for external recipients without a user/customer inbox (e.g., Suppliers).
    recipient_id: Mapped[Optional[int]] = mapped_column(
        _BIGINT_PK,
        ForeignKey("notification_recipients.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    channel: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    destination: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(30),
        default=DeliveryStatus.PENDING.value,
        nullable=False,
        index=True,
    )

    provider_name: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    provider_message_id: Mapped[Optional[str]] = mapped_column(
        String(150),
        nullable=True,
        index=True,
    )

    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    tenant: Mapped[Optional["Tenant"]] = relationship("Tenant")
    notification: Mapped["Notification"] = relationship(
        "Notification",
        back_populates="delivery_logs",
    )
    recipient: Mapped[Optional["NotificationRecipient"]] = relationship(
        "NotificationRecipient",
        back_populates="delivery_logs",
    )
