import json
import re
import string
from datetime import datetime, time, timezone
from typing import Any, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from app.models.notification import (
    DeliveryStatus,
    DigestMode,
    NotificationCategory,
    NotificationChannel,
    NotificationPriority,
    NotificationRecipientType,
    NotificationScope,
    NotificationStatus,
)
from app.schemas.common import ListWithCountsResponse, TotalCountOnly

_EVENT_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{1,98}[a-z0-9]$")
_LOCALE_PATTERN = re.compile(r"^[a-z]{2}([_-][A-Za-z]{2})?$")
_PLACEHOLDER_NAME_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_XSS_PATTERN = re.compile(r"(<\s*script\b|javascript\s*:|on(?:error|load|click)\s*=)", re.IGNORECASE)

_FORBIDDEN_PAYLOAD_KEYS = {
    "tenant_id",
    "sender_id",
    "sender_type",
    "recipient_id",
    "password",
    "password_hash",
    "pin_hash",
    "auth_pin",
    "access_token",
    "refresh_token",
    "otp",
}
_MAX_PAYLOAD_BYTES = 16384


def _strip_required_str(value: Any, field_name: str, min_len: int, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty or whitespace")
    if len(cleaned) < min_len or len(cleaned) > max_len:
        raise ValueError(f"{field_name} must be between {min_len} and {max_len} characters")
    if _XSS_PATTERN.search(cleaned):
        raise ValueError(f"{field_name} contains unsafe script content")
    return cleaned


def _strip_optional_str(
    value: Any,
    field_name: str,
    min_len: int,
    max_len: int,
) -> Optional[str]:
    if value is None:
        return None
    return _strip_required_str(value, field_name, min_len, max_len)


def _validate_event_code_str(value: Any, allow_global: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("event_code must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("event_code cannot be empty or whitespace")
    if allow_global and cleaned.upper() == "GLOBAL":
        return "GLOBAL"
    if not _EVENT_CODE_PATTERN.fullmatch(cleaned):
        raise ValueError(
            "event_code must be 3-100 lowercase characters (letters, digits, '.', '_', '-') starting with a letter"
        )
    return cleaned


def _validate_locale_str(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("locale must be a string")
    cleaned = value.strip()
    if not cleaned or not _LOCALE_PATTERN.fullmatch(cleaned):
        raise ValueError("locale must be a valid language tag (e.g., 'en', 'hi', 'mr', 'en_US')")
    return cleaned


def _validate_template_text(value: str, field_name: str) -> str:
    try:
        parsed = list(string.Formatter().parse(value))
    except ValueError as exc:
        raise ValueError(f"{field_name} has invalid template placeholder syntax: {exc}") from exc

    for _, field_expr, _, _ in parsed:
        if field_expr is not None:
            if not field_expr or not _PLACEHOLDER_NAME_PATTERN.fullmatch(field_expr):
                raise ValueError(
                    f"{field_name} contains invalid placeholder '{{{field_expr}}}'; use simple identifiers like {{order_number}}"
                )
    return value


def _validate_data_payload_dict(value: Any) -> Optional[dict[str, Any]]:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("data_payload must be a JSON object")
    for key in value.keys():
        if str(key).strip().lower() in _FORBIDDEN_PAYLOAD_KEYS:
            raise ValueError(f"data_payload cannot contain restricted key '{key}'")
    try:
        serialized = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("data_payload must be JSON-serializable") from exc
    if len(serialized.encode("utf-8")) > _MAX_PAYLOAD_BYTES:
        raise ValueError(f"data_payload exceeds maximum allowed size of {_MAX_PAYLOAD_BYTES} bytes")
    return value


def _normalize_utc_naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _validate_quiet_time(value: Any, field_name: str) -> Optional[time]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a valid time (HH:MM or HH:MM:SS)")
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"{field_name} cannot be empty or whitespace")
        for fmt in ("%H:%M", "%H:%M:%S"):
            try:
                return datetime.strptime(cleaned, fmt).time()
            except ValueError:
                continue
    raise ValueError(f"{field_name} must be a valid time in HH:MM or HH:MM:SS format")


def _validate_quiet_window(start: Optional[time], end: Optional[time]) -> None:
    if (start is None) ^ (end is None):
        raise ValueError("Both quiet_hours_start and quiet_hours_end must be provided together")
    if start is not None and end is not None and start == end:
        raise ValueError("quiet_hours_start and quiet_hours_end cannot be identical")


# ==============================================================================
# NOTIFICATION MANAGEMENT SCHEMAS
# ==============================================================================


class NotificationRecipientInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipient_type: NotificationRecipientType = Field(
        ...,
        description="Recipient actor type: user, customer, or super_admin",
    )
    recipient_id: StrictInt = Field(
        ...,
        gt=0,
        description="Positive ID of the target user, customer, or super_admin",
    )


class NotificationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: NotificationScope = Field(
        default=NotificationScope.TENANT,
        description="Audience scope: system, tenant, store, user, or customer",
    )
    event_code: str = Field(
        ...,
        min_length=3,
        max_length=100,
        description="Dot/underscore event identifier (e.g., 'order.confirmed', 'store.announcement')",
    )
    category: NotificationCategory = Field(
        default=NotificationCategory.SYSTEM,
        description="Notification category",
    )
    priority: NotificationPriority = Field(
        default=NotificationPriority.NORMAL,
        description="Urgency priority level",
    )
    title: str = Field(
        ...,
        min_length=2,
        max_length=255,
        description="Notification headline",
    )
    message: str = Field(
        ...,
        min_length=2,
        max_length=5000,
        description="Notification body content",
    )
    store_id: Optional[StrictInt] = Field(
        default=None,
        gt=0,
        description="Optional store ID (required when scope='store' for multi-store tenants)",
    )
    data_payload: Optional[dict[str, Any]] = Field(
        default=None,
        description="Optional structured metadata JSON object",
    )
    entity_type: Optional[str] = Field(
        default=None,
        max_length=50,
        description="Optional related domain entity type (e.g., 'order', 'product')",
    )
    entity_id: Optional[StrictInt] = Field(
        default=None,
        gt=0,
        description="Optional related domain entity ID",
    )
    status: Literal[
        NotificationStatus.DRAFT,
        NotificationStatus.SCHEDULED,
        NotificationStatus.DISPATCHED,
    ] = Field(
        default=NotificationStatus.DISPATCHED,
        description="Initial lifecycle status (draft, scheduled, or dispatched)",
    )
    scheduled_at: Optional[datetime] = Field(
        default=None,
        description="UTC timestamp when a scheduled notification should be dispatched",
    )
    expires_at: Optional[datetime] = Field(
        default=None,
        description="Optional UTC expiration timestamp",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        max_length=191,
        description="Optional unique key to prevent duplicate notification creation",
    )
    recipients: list[NotificationRecipientInput] = Field(
        default_factory=list,
        max_length=500,
        description="Explicit list of target recipients",
    )
    target_roles: Optional[list[str]] = Field(
        default=None,
        max_length=20,
        description="Optional role names to auto-target (e.g. ['manager', 'inventory_manager'])",
    )
    channels: Optional[list[NotificationChannel]] = Field(
        default=None,
        max_length=5,
        description="Delivery channels (defaults to ['in_app'])",
    )
    template_context: Optional[dict[str, Any]] = Field(
        default=None,
        description="Optional context dict for rendering a matching NotificationTemplate",
    )

    @field_validator("target_roles")
    @classmethod
    def check_target_roles(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return None
        cleaned: list[str] = []
        seen: set[str] = set()
        for r in v:
            role_name = str(r or "").strip().lower()
            if not role_name:
                continue
            if len(role_name) > 50:
                raise ValueError("Role name in target_roles cannot exceed 50 characters")
            if role_name not in seen:
                seen.add(role_name)
                cleaned.append(role_name)
        return cleaned or None

    @field_validator("channels")
    @classmethod
    def check_channels(cls, v: Optional[list[NotificationChannel]]) -> Optional[list[NotificationChannel]]:
        if v is None:
            return None
        deduped: list[NotificationChannel] = []
        for ch in v:
            if ch not in deduped:
                deduped.append(ch)
        return deduped or None

    @field_validator("template_context")
    @classmethod
    def check_template_context(cls, v: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if v is None:
            return None
        return _validate_data_payload_dict(v)

    @field_validator("event_code")
    @classmethod
    def check_event_code(cls, v: str) -> str:
        return _validate_event_code_str(v, allow_global=False)

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str) -> str:
        return _strip_required_str(v, "title", 2, 255)

    @field_validator("message")
    @classmethod
    def check_message(cls, v: str) -> str:
        return _strip_required_str(v, "message", 2, 5000)

    @field_validator("entity_type")
    @classmethod
    def check_entity_type(cls, v: Optional[str]) -> Optional[str]:
        return _strip_optional_str(v, "entity_type", 2, 50)

    @field_validator("idempotency_key")
    @classmethod
    def check_idempotency_key(cls, v: Optional[str]) -> Optional[str]:
        return _strip_optional_str(v, "idempotency_key", 3, 191)

    @field_validator("data_payload")
    @classmethod
    def check_data_payload(cls, v: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return _validate_data_payload_dict(v)

    @field_validator("scheduled_at", "expires_at")
    @classmethod
    def normalize_datetimes(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _normalize_utc_naive(v)

    @model_validator(mode="after")
    def validate_cross_fields(self) -> "NotificationCreate":
        if (self.entity_type is None) != (self.entity_id is None):
            raise ValueError("entity_type and entity_id must be provided together")

        now = datetime.utcnow()
        if self.status == NotificationStatus.SCHEDULED and self.scheduled_at is None:
            raise ValueError("scheduled_at is required when status is 'scheduled'")
        if self.scheduled_at is not None and self.scheduled_at <= now:
            raise ValueError("scheduled_at must be in the future")
        if self.expires_at is not None and self.expires_at <= now:
            raise ValueError("expires_at must be in the future")
        if (
            self.scheduled_at is not None
            and self.expires_at is not None
            and self.expires_at <= self.scheduled_at
        ):
            raise ValueError("expires_at must be later than scheduled_at")
        if self.scope == NotificationScope.USER:
            if not self.recipients:
                raise ValueError("recipients must include at least one user when scope is 'user'")
            if any(r.recipient_type != NotificationRecipientType.USER for r in self.recipients):
                raise ValueError("All recipients must have recipient_type 'user' when scope is 'user'")
        elif self.scope == NotificationScope.CUSTOMER:
            if not self.recipients:
                raise ValueError("recipients must include at least one customer when scope is 'customer'")
            if any(r.recipient_type != NotificationRecipientType.CUSTOMER for r in self.recipients):
                raise ValueError("All recipients must have recipient_type 'customer' when scope is 'customer'")
        return self


class NotificationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Optional[NotificationCategory] = None
    priority: Optional[NotificationPriority] = None
    title: Optional[str] = Field(default=None, min_length=2, max_length=255)
    message: Optional[str] = Field(default=None, min_length=2, max_length=5000)
    data_payload: Optional[dict[str, Any]] = None
    entity_type: Optional[str] = Field(default=None, max_length=50)
    entity_id: Optional[StrictInt] = Field(default=None, gt=0)
    status: Optional[NotificationStatus] = None
    scheduled_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    recipients: Optional[list[NotificationRecipientInput]] = Field(default=None, max_length=500)
    target_roles: Optional[list[str]] = Field(default=None, max_length=20)
    channels: Optional[list[NotificationChannel]] = Field(default=None, max_length=5)

    @field_validator("target_roles")
    @classmethod
    def check_target_roles(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return None
        cleaned: list[str] = []
        seen: set[str] = set()
        for r in v:
            role_name = str(r or "").strip().lower()
            if not role_name:
                continue
            if len(role_name) > 50:
                raise ValueError("Role name in target_roles cannot exceed 50 characters")
            if role_name not in seen:
                seen.add(role_name)
                cleaned.append(role_name)
        return cleaned or None

    @field_validator("channels")
    @classmethod
    def check_channels(cls, v: Optional[list[NotificationChannel]]) -> Optional[list[NotificationChannel]]:
        if v is None:
            return None
        deduped: list[NotificationChannel] = []
        for ch in v:
            if ch not in deduped:
                deduped.append(ch)
        return deduped or None

    @field_validator("title")
    @classmethod
    def check_title(cls, v: Optional[str]) -> Optional[str]:
        return _strip_optional_str(v, "title", 2, 255)

    @field_validator("message")
    @classmethod
    def check_message(cls, v: Optional[str]) -> Optional[str]:
        return _strip_optional_str(v, "message", 2, 5000)

    @field_validator("entity_type")
    @classmethod
    def check_entity_type(cls, v: Optional[str]) -> Optional[str]:
        return _strip_optional_str(v, "entity_type", 2, 50)

    @field_validator("data_payload")
    @classmethod
    def check_data_payload(cls, v: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        return _validate_data_payload_dict(v)

    @field_validator("scheduled_at", "expires_at")
    @classmethod
    def normalize_datetimes(cls, v: Optional[datetime]) -> Optional[datetime]:
        return _normalize_utc_naive(v)

    @model_validator(mode="after")
    def validate_partial_fields(self) -> "NotificationUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one updatable field must be provided")
        for field_name in ("category", "priority", "title", "message", "status"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        if (self.entity_type is None) != (self.entity_id is None):
            if "entity_type" in self.model_fields_set or "entity_id" in self.model_fields_set:
                raise ValueError("entity_type and entity_id must be provided together")
        if (
            self.scheduled_at is not None
            and self.expires_at is not None
            and self.expires_at <= self.scheduled_at
        ):
            raise ValueError("expires_at must be later than scheduled_at")
        return self


class NotificationRecipientResponse(BaseModel):
    id: int
    notification_id: int
    tenant_id: Optional[int] = None
    store_id: Optional[int] = None
    recipient_type: str
    recipient_id: int
    is_read: bool
    read_at: Optional[datetime] = None
    is_archived: bool
    archived_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NotificationResponse(BaseModel):
    id: int
    tenant_id: Optional[int] = None
    store_id: Optional[int] = None
    scope: str
    event_code: str
    category: str
    priority: str
    title: str
    message: str
    data_payload: Optional[dict[str, Any]] = None
    entity_type: Optional[str] = None
    entity_id: Optional[int] = None
    sender_type: str
    sender_id: Optional[int] = None
    status: str
    scheduled_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    idempotency_key: Optional[str] = None
    target_roles: Optional[list[str]] = None
    channels: Optional[list[str]] = None
    recipient_count: int = 0
    read_count: int = 0
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NotificationListCounts(BaseModel):
    total: int = 0
    draft: int = 0
    scheduled: int = 0
    dispatched: int = 0
    cancelled: int = 0


NotificationListResponse = ListWithCountsResponse[NotificationResponse, NotificationListCounts]


class NotificationDeleteResponse(BaseModel):
    success: bool = True
    message: str
    deleted_id: int


# ==============================================================================
# USER / CUSTOMER / SUPERADMIN INBOX SCHEMAS
# ==============================================================================


class InboxNotificationItem(BaseModel):
    recipient_id: int
    notification_id: int
    tenant_id: Optional[int] = None
    store_id: Optional[int] = None
    scope: str
    event_code: str
    category: str
    priority: str
    title: str
    message: str
    data_payload: Optional[dict[str, Any]] = None
    entity_type: Optional[str] = None
    entity_id: Optional[int] = None
    sender_type: str
    is_read: bool
    read_at: Optional[datetime] = None
    is_archived: bool
    archived_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class InboxCounts(BaseModel):
    total: int = 0
    unread: int = 0
    archived: int = 0


InboxListResponse = ListWithCountsResponse[InboxNotificationItem, InboxCounts]


class NotificationCountResponse(BaseModel):
    success: bool = True
    total: int = 0
    unread_count: int = 0
    critical_unread_count: int = 0


class InboxStateActionResponse(BaseModel):
    success: bool = True
    message: str
    notification_id: int
    recipient_id: int
    is_read: bool
    read_at: Optional[datetime] = None
    is_archived: bool
    archived_at: Optional[datetime] = None


class MarkAllReadResponse(BaseModel):
    success: bool = True
    message: str
    updated_count: int


# ==============================================================================
# NOTIFICATION PREFERENCES SCHEMAS
# ==============================================================================


class NotificationPreferenceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_code: str = Field(
        default="GLOBAL",
        min_length=3,
        max_length=100,
        description="'GLOBAL' for default preferences or a specific event_code",
    )
    in_app_enabled: StrictBool = True
    email_enabled: StrictBool = True
    sms_enabled: StrictBool = True
    whatsapp_enabled: StrictBool = True
    push_enabled: StrictBool = False
    digest_mode: DigestMode = DigestMode.IMMEDIATE
    quiet_hours_start: Optional[time] = None
    quiet_hours_end: Optional[time] = None

    @field_validator("event_code")
    @classmethod
    def check_event_code(cls, v: str) -> str:
        return _validate_event_code_str(v, allow_global=True)

    @field_validator("quiet_hours_start", mode="before")
    @classmethod
    def check_quiet_start(cls, v: Any) -> Optional[time]:
        return _validate_quiet_time(v, "quiet_hours_start")

    @field_validator("quiet_hours_end", mode="before")
    @classmethod
    def check_quiet_end(cls, v: Any) -> Optional[time]:
        return _validate_quiet_time(v, "quiet_hours_end")

    @model_validator(mode="after")
    def validate_quiet_hours(self) -> "NotificationPreferenceCreate":
        _validate_quiet_window(self.quiet_hours_start, self.quiet_hours_end)
        return self


class NotificationPreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    in_app_enabled: Optional[StrictBool] = None
    email_enabled: Optional[StrictBool] = None
    sms_enabled: Optional[StrictBool] = None
    whatsapp_enabled: Optional[StrictBool] = None
    push_enabled: Optional[StrictBool] = None
    digest_mode: Optional[DigestMode] = None
    quiet_hours_start: Optional[time] = None
    quiet_hours_end: Optional[time] = None

    @field_validator("quiet_hours_start", mode="before")
    @classmethod
    def check_quiet_start(cls, v: Any) -> Optional[time]:
        return _validate_quiet_time(v, "quiet_hours_start")

    @field_validator("quiet_hours_end", mode="before")
    @classmethod
    def check_quiet_end(cls, v: Any) -> Optional[time]:
        return _validate_quiet_time(v, "quiet_hours_end")

    @model_validator(mode="after")
    def validate_patch(self) -> "NotificationPreferenceUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one preference field must be provided")
        for field_name in (
            "in_app_enabled",
            "email_enabled",
            "sms_enabled",
            "whatsapp_enabled",
            "push_enabled",
            "digest_mode",
        ):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


class NotificationPreferenceResponse(BaseModel):
    id: int
    tenant_id: int
    actor_type: str
    actor_id: int
    event_code: str
    in_app_enabled: bool
    email_enabled: bool
    sms_enabled: bool
    whatsapp_enabled: bool
    push_enabled: bool
    digest_mode: str
    quiet_hours_start: Optional[time] = None
    quiet_hours_end: Optional[time] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NotificationPreferenceListResponse(BaseModel):
    success: bool = True
    message: str = "Preferences retrieved successfully"
    items: list[NotificationPreferenceResponse] = Field(default_factory=list)


# ==============================================================================
# NOTIFICATION TEMPLATE SCHEMAS
# ==============================================================================


class NotificationTemplateCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_code: str = Field(..., min_length=3, max_length=100)
    channel: NotificationChannel
    locale: str = Field(default="en", min_length=2, max_length=16)
    subject_template: Optional[str] = Field(default=None, max_length=255)
    body_template: str = Field(..., min_length=2, max_length=5000)
    external_template_name: Optional[str] = Field(default=None, max_length=100)
    is_active: StrictBool = True

    @field_validator("event_code")
    @classmethod
    def check_event_code(cls, v: str) -> str:
        return _validate_event_code_str(v, allow_global=False)

    @field_validator("locale")
    @classmethod
    def check_locale(cls, v: str) -> str:
        return _validate_locale_str(v)

    @field_validator("subject_template")
    @classmethod
    def check_subject(cls, v: Optional[str]) -> Optional[str]:
        cleaned = _strip_optional_str(v, "subject_template", 2, 255)
        if cleaned is not None:
            _validate_template_text(cleaned, "subject_template")
        return cleaned

    @field_validator("body_template")
    @classmethod
    def check_body(cls, v: str) -> str:
        cleaned = _strip_required_str(v, "body_template", 2, 5000)
        return _validate_template_text(cleaned, "body_template")

    @field_validator("external_template_name")
    @classmethod
    def check_external_name(cls, v: Optional[str]) -> Optional[str]:
        return _strip_optional_str(v, "external_template_name", 2, 100)

    @model_validator(mode="after")
    def validate_channel_requirements(self) -> "NotificationTemplateCreate":
        if self.channel == NotificationChannel.EMAIL and not self.subject_template:
            raise ValueError("subject_template is required for email templates")
        return self


class NotificationTemplateUpdate(NotificationTemplateCreate):
    """Full-update schema for PUT /api/v1/notification-templates/{template_id}."""


class NotificationTemplateResponse(BaseModel):
    id: int
    tenant_id: Optional[int] = None
    is_platform_default: bool = False
    event_code: str
    channel: str
    locale: str
    subject_template: Optional[str] = None
    body_template: str
    external_template_name: Optional[str] = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


NotificationTemplateListResponse = ListWithCountsResponse[NotificationTemplateResponse, TotalCountOnly]


class NotificationTemplateDeleteResponse(BaseModel):
    success: bool = True
    message: str
    deleted_id: int


class NotificationTemplatePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context: dict[str, Any] = Field(default_factory=dict)

    @field_validator("context")
    @classmethod
    def check_context(cls, v: dict[str, Any]) -> dict[str, Any]:
        validated = _validate_data_payload_dict(v)
        return validated or {}


class NotificationTemplatePreviewResponse(BaseModel):
    template_id: int
    event_code: str
    channel: str
    locale: str
    rendered_subject: Optional[str] = None
    rendered_body: str


class BulkMarkReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notification_ids: list[StrictInt] = Field(..., min_length=1, max_length=200)


# ==============================================================================
# NOTIFICATION DELIVERY LOG SCHEMAS
# ==============================================================================


class NotificationDeliveryLogResponse(BaseModel):
    id: int
    tenant_id: Optional[int] = None
    notification_id: int
    recipient_id: Optional[int] = None
    channel: str
    destination: Optional[str] = None
    status: str
    provider_name: Optional[str] = None
    provider_message_id: Optional[str] = None
    attempt_count: int
    max_attempts: int
    error_message: Optional[str] = None
    next_retry_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class DeliveryLogCounts(BaseModel):
    total: int = 0
    pending: int = 0
    queued: int = 0
    sent: int = 0
    delivered: int = 0
    failed: int = 0
    skipped: int = 0


NotificationDeliveryLogListResponse = ListWithCountsResponse[
    NotificationDeliveryLogResponse,
    DeliveryLogCounts,
]
