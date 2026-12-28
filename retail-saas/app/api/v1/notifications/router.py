import asyncio
from datetime import datetime
import json
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    Path,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
    status,
)
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.constants.permissions import (
    NOTIFICATIONS_CREATE,
    NOTIFICATIONS_DELETE,
    NOTIFICATIONS_LOGS,
    NOTIFICATIONS_MANAGE,
    NOTIFICATIONS_READ,
    NOTIFICATIONS_UPDATE,
)
from app.core.database import get_db
from app.core.exceptions import ForbiddenException, UnauthorizedException
from app.core.security import (
    decode_token,
    get_current_customer,
    get_current_super_admin,
    get_current_user,
    has_permission,
    is_token_blacklisted,
    security_scheme,
)
from app.models.notification import (
    DeliveryStatus,
    NotificationCategory,
    NotificationChannel,
    NotificationPriority,
    NotificationRecipientType,
    NotificationScope,
    NotificationStatus,
)
from app.models.tenant import Tenant
from app.schemas.notification import (
    BulkMarkReadRequest,
    InboxListResponse,
    InboxStateActionResponse,
    MarkAllReadResponse,
    NotificationCountResponse,
    NotificationCreate,
    NotificationDeleteResponse,
    NotificationDeliveryLogListResponse,
    NotificationListResponse,
    NotificationPreferenceCreate,
    NotificationPreferenceListResponse,
    NotificationPreferenceResponse,
    NotificationPreferenceUpdate,
    NotificationResponse,
    NotificationTemplateCreate,
    NotificationTemplateDeleteResponse,
    NotificationTemplateListResponse,
    NotificationTemplatePreviewRequest,
    NotificationTemplatePreviewResponse,
    NotificationTemplateResponse,
    NotificationTemplateUpdate,
    NotificationUpdate,
    _normalize_utc_naive,
)
from app.services.notification_dispatcher import notification_realtime_manager
from app.services.notification_service import NotificationActorContext, NotificationService

notifications_router = APIRouter(prefix="/notifications", tags=["Notifications"])
templates_router = APIRouter(prefix="/notification-templates", tags=["Notification Templates"])


# ==============================================================================
# AUTHENTICATION & RBAC DEPENDENCIES
# ==============================================================================


def _extract_bearer_token(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials],
) -> str:
    token = credentials.credentials if credentials else None
    if not token and request is not None:
        token = request.query_params.get("token")
    if not token:
        raise UnauthorizedException("Authentication token required")
    return token


def _resolve_actor_from_token(
    token: str,
    request: Optional[Request],
    credentials: Optional[HTTPAuthorizationCredentials],
    db: Session,
) -> NotificationActorContext:
    payload = decode_token(token)
    token_type = payload.get("type")

    if token_type == "super_admin_access":
        sa_creds = credentials or HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        sa_obj = get_current_super_admin(credentials=sa_creds, db=db)
        return NotificationActorContext(
            actor_type=NotificationRecipientType.SUPER_ADMIN.value,
            actor_id=sa_obj.id,
            tenant_id=None,
            store_id=None,
            is_super_admin=True,
            super_admin=sa_obj,
        )

    if token_type != "access":
        raise UnauthorizedException("Invalid token type")

    if is_token_blacklisted(token):
        raise UnauthorizedException("Token has been revoked")

    eff_creds = credentials or HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    if str(payload.get("role", "")).strip().lower() == "customer":
        customer = get_current_customer(request=request, credentials=eff_creds, db=db)
        tenant = (
            db.query(Tenant)
            .filter(Tenant.id == customer.tenant_id, Tenant.is_active.is_(True))
            .first()
        )
        if not tenant:
            raise UnauthorizedException("Tenant account is disabled")
        return NotificationActorContext(
            actor_type=NotificationRecipientType.CUSTOMER.value,
            actor_id=customer.id,
            tenant_id=customer.tenant_id,
            store_id=None,
            is_super_admin=False,
            customer=customer,
        )

    user = get_current_user(request=request, credentials=eff_creds, db=db)
    return NotificationActorContext(
        actor_type=NotificationRecipientType.USER.value,
        actor_id=user.id,
        tenant_id=user.tenant_id,
        store_id=user.store_id,
        is_super_admin=False,
        user=user,
    )


def get_any_notification_actor(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: Session = Depends(get_db),
) -> NotificationActorContext:
    """Resolve Staff User, Customer, or SuperAdmin from JWT for self-service inbox endpoints."""
    token = _extract_bearer_token(request, credentials)
    return _resolve_actor_from_token(token, request, credentials, db)


def require_notification_permission(*permissions: str):
    """Authorize SuperAdmin or a Staff User holding at least one required permission."""

    def checker(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
        db: Session = Depends(get_db),
    ) -> NotificationActorContext:
        token = _extract_bearer_token(request, credentials)
        payload = decode_token(token)

        if payload.get("type") == "super_admin_access":
            sa_creds = credentials or HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
            sa_obj = get_current_super_admin(credentials=sa_creds, db=db)
            return NotificationActorContext(
                actor_type=NotificationRecipientType.SUPER_ADMIN.value,
                actor_id=sa_obj.id,
                tenant_id=None,
                store_id=None,
                is_super_admin=True,
                super_admin=sa_obj,
            )

        eff_creds = credentials or HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        user = get_current_user(request=request, credentials=eff_creds, db=db)
        perms = user.role.permissions if user.role else []
        role_name_lower = user.role.name.lower() if user.role and user.role.name else ""

        if "*" in perms or role_name_lower in ("admin", "owner", "superadmin"):
            return NotificationActorContext(
                actor_type=NotificationRecipientType.USER.value,
                actor_id=user.id,
                tenant_id=user.tenant_id,
                store_id=user.store_id,
                is_super_admin=False,
                user=user,
            )

        for perm in permissions:
            if has_permission(perms, perm):
                return NotificationActorContext(
                    actor_type=NotificationRecipientType.USER.value,
                    actor_id=user.id,
                    tenant_id=user.tenant_id,
                    store_id=user.store_id,
                    is_super_admin=False,
                    user=user,
                )

        primary_perm = permissions[0] if permissions else "notifications:read"
        raise ForbiddenException(f"Missing permission: {primary_perm}")

    return checker


# ==============================================================================
# 1. USER / CUSTOMER / SUPERADMIN INBOX (STATIC PATHS FIRST)
# ==============================================================================


@notifications_router.get(
    "/me/unread",
    response_model=InboxListResponse,
    operation_id="notifications_me_unread",
    summary="List Unread Notifications",
    description="Retrieves paginated unread, non-archived notifications for the authenticated user, customer, or Super Admin.",
)
def list_my_unread_notifications(
    category: Optional[NotificationCategory] = Query(default=None),
    priority: Optional[NotificationPriority] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).get_my_inbox(
        actor,
        is_read=False,
        is_archived=False,
        category=category.value if category else None,
        priority=priority.value if priority else None,
        page=page,
        page_size=page_size,
    )


@notifications_router.get(
    "/me/count",
    response_model=NotificationCountResponse,
    operation_id="notifications_me_count",
    summary="Get Unread Notification Count",
    description="Returns total, unread, and critical unread notification counts for the authenticated recipient.",
)
def get_my_notification_count(
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).get_my_unread_count(actor)


@notifications_router.patch(
    "/me/read-all",
    response_model=MarkAllReadResponse,
    operation_id="notifications_me_read_all",
    summary="Mark All Notifications as Read",
    description="Marks all unread inbox notifications as read for the authenticated recipient.",
)
def mark_all_my_notifications_read(
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).mark_all_as_read(actor)


@notifications_router.patch(
    "/me/bulk-read",
    response_model=MarkAllReadResponse,
    operation_id="notifications_me_bulk_read",
    summary="Mark Selected Notifications as Read",
    description="Marks selected notification IDs as read for the authenticated recipient.",
)
def mark_selected_my_notifications_read(
    payload: BulkMarkReadRequest,
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).mark_selected_read(actor, payload.notification_ids)


@notifications_router.get(
    "/stream",
    operation_id="notifications_realtime_stream",
    summary="Real-Time Notification Stream (SSE)",
    description="Server-Sent Events stream pushing live role/user/customer notifications and unread counts to the UI.",
)
async def stream_my_notifications(
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    initial_counts = NotificationService(db).get_my_unread_count(actor).model_dump(mode="json")
    queue = notification_realtime_manager.register_sse(actor.actor_type, actor.actor_id)

    async def event_generator():
        try:
            yield f"data: {json.dumps({'type': 'connected', **initial_counts})}\n\n"
            while True:
                try:
                    event_data = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"data: {json.dumps(event_data)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            return
        finally:
            notification_realtime_manager.unregister_sse(actor.actor_type, actor.actor_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@notifications_router.websocket("/ws")
async def notifications_websocket(
    websocket: WebSocket,
    token: str = Query(...),
    db: Session = Depends(get_db),
):
    try:
        actor = _resolve_actor_from_token(token, None, None, db)
    except Exception:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token")

    await notification_realtime_manager.connect_ws(websocket, actor.actor_type, actor.actor_id)
    try:
        counts = NotificationService(db).get_my_unread_count(actor).model_dump(mode="json")
        await websocket.send_json({"type": "connected", **counts})
        while True:
            msg = await websocket.receive_json()
            if isinstance(msg, dict) and msg.get("type") == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        notification_realtime_manager.disconnect_ws(websocket, actor.actor_type, actor.actor_id)
    except Exception:
        notification_realtime_manager.disconnect_ws(websocket, actor.actor_type, actor.actor_id)


@notifications_router.get(
    "/me",
    response_model=InboxListResponse,
    operation_id="notifications_me_list",
    summary="Get My Notifications Inbox",
    description="Retrieves paginated inbox notifications for the authenticated user, customer, or Super Admin.",
)
def list_my_notifications(
    is_read: Optional[bool] = Query(default=None, description="Filter by read status"),
    is_archived: Optional[bool] = Query(default=False, description="Filter by archived status (defaults to false)"),
    category: Optional[NotificationCategory] = Query(default=None),
    priority: Optional[NotificationPriority] = Query(default=None),
    search: Optional[str] = Query(default=None, min_length=1, max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).get_my_inbox(
        actor,
        is_read=is_read,
        is_archived=is_archived,
        category=category.value if category else None,
        priority=priority.value if priority else None,
        search=search,
        page=page,
        page_size=page_size,
    )


@notifications_router.patch(
    "/me/{notification_id}/read",
    response_model=InboxStateActionResponse,
    operation_id="notifications_me_read",
    summary="Mark Notification as Read",
    description="Marks a single notification as read for the authenticated recipient (idempotent).",
)
def mark_my_notification_read(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).mark_as_read(actor, notification_id)


@notifications_router.patch(
    "/me/{notification_id}/unread",
    response_model=InboxStateActionResponse,
    operation_id="notifications_me_unread_mark",
    summary="Mark Notification as Unread",
    description="Marks a single notification as unread for the authenticated recipient (idempotent).",
)
def mark_my_notification_unread(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).mark_as_unread(actor, notification_id)


@notifications_router.patch(
    "/me/{notification_id}/archive",
    response_model=InboxStateActionResponse,
    operation_id="notifications_me_archive",
    summary="Archive Notification",
    description="Archives a single notification in the authenticated recipient's inbox (idempotent).",
)
def archive_my_notification(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).archive_notification(actor, notification_id)


@notifications_router.patch(
    "/me/{notification_id}/unarchive",
    response_model=InboxStateActionResponse,
    operation_id="notifications_me_unarchive",
    summary="Unarchive Notification",
    description="Restores an archived notification back to the authenticated recipient's inbox (idempotent).",
)
def unarchive_my_notification(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).unarchive_notification(actor, notification_id)


@notifications_router.delete(
    "/me/{notification_id}",
    response_model=NotificationDeleteResponse,
    operation_id="notifications_me_delete",
    summary="Delete My Inbox Notification",
    description="Soft-deletes a notification from the authenticated recipient's own inbox.",
)
def delete_my_notification(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).delete_my_notification(actor, notification_id)


# ==============================================================================
# 2. NOTIFICATION PREFERENCES (BEFORE /{notification_id})
# ==============================================================================


@notifications_router.get(
    "/preferences",
    response_model=NotificationPreferenceListResponse,
    operation_id="notifications_preferences_get",
    summary="Get Notification Preferences",
    description="Retrieves global and event-specific notification channel preferences for the authenticated user or customer.",
)
def get_my_notification_preferences(
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).get_preferences(actor)


@notifications_router.put(
    "/preferences",
    response_model=NotificationPreferenceResponse,
    operation_id="notifications_preferences_put",
    summary="Create or Replace Notification Preference",
    description="Full upsert of global ('GLOBAL') or event-specific channel preferences and quiet hours for the authenticated actor.",
)
def upsert_my_notification_preference(
    payload: NotificationPreferenceCreate,
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).upsert_preference(actor, payload)


@notifications_router.patch(
    "/preferences/{event_type}",
    response_model=NotificationPreferenceResponse,
    operation_id="notifications_preferences_patch",
    summary="Partially Update Event Notification Preference",
    description="Updates only supplied preference fields for the specified event_type (or 'GLOBAL') for the authenticated actor.",
)
def patch_my_event_notification_preference(
    payload: NotificationPreferenceUpdate,
    event_type: str = Path(..., min_length=3, max_length=100, description="Event code or 'GLOBAL'"),
    actor: NotificationActorContext = Depends(get_any_notification_actor),
    db: Session = Depends(get_db),
):
    return NotificationService(db).patch_event_preference(actor, event_type, payload)


# ==============================================================================
# 3. NOTIFICATION MANAGEMENT & DELIVERY LOGS
# ==============================================================================


@notifications_router.post(
    "",
    response_model=NotificationResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="notifications_create",
    summary="Create Notification",
    description="Creates a tenant, store, user, customer, or system notification and assigns recipients.",
)
def create_notification(
    payload: NotificationCreate,
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_CREATE)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).create_notification(actor, payload)


@notifications_router.get(
    "",
    response_model=NotificationListResponse,
    operation_id="notifications_list",
    summary="List Notifications",
    description="Retrieves paginated, filterable notifications scoped to the authorized tenant, store, or Super Admin platform scope.",
)
def list_notifications(
    tenant_id: Optional[int] = Query(default=None, gt=0, description="SuperAdmin filter by tenant ID"),
    include_all_tenants: bool = Query(default=False, description="SuperAdmin flag to list notifications across all tenants"),
    store_id: Optional[int] = Query(default=None, gt=0),
    category: Optional[NotificationCategory] = Query(default=None),
    event_type: Optional[str] = Query(default=None, min_length=2, max_length=100),
    priority: Optional[NotificationPriority] = Query(default=None),
    status_filter: Optional[NotificationStatus] = Query(default=None, alias="status"),
    scope: Optional[NotificationScope] = Query(default=None),
    search: Optional[str] = Query(default=None, min_length=1, max_length=100),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_READ)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).list_notifications(
        actor,
        tenant_id=tenant_id,
        include_all_tenants=include_all_tenants,
        store_id=store_id,
        category=category.value if category else None,
        event_code=event_type.strip() if event_type else None,
        priority=priority.value if priority else None,
        status=status_filter.value if status_filter else None,
        scope=scope.value if scope else None,
        search=search,
        date_from=_normalize_utc_naive(date_from),
        date_to=_normalize_utc_naive(date_to),
        page=page,
        page_size=page_size,
    )


@notifications_router.get(
    "/{notification_id}/delivery-logs",
    response_model=NotificationDeliveryLogListResponse,
    operation_id="notifications_delivery_logs_list",
    summary="Get Notification Delivery Logs",
    description="Retrieves paginated delivery logs for a notification, filtered by channel, status, and date.",
)
def list_notification_delivery_logs(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    store_id: Optional[int] = Query(default=None, gt=0),
    channel: Optional[NotificationChannel] = Query(default=None),
    status_filter: Optional[DeliveryStatus] = Query(default=None, alias="status"),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_LOGS)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).get_delivery_logs(
        actor,
        notification_id,
        store_id=store_id,
        channel=channel.value if channel else None,
        status=status_filter.value if status_filter else None,
        date_from=_normalize_utc_naive(date_from),
        date_to=_normalize_utc_naive(date_to),
        page=page,
        page_size=page_size,
    )


@notifications_router.get(
    "/{notification_id}",
    response_model=NotificationResponse,
    operation_id="notifications_get",
    summary="Get Notification by ID",
    description="Retrieves a single notification enforcing tenant and store isolation.",
)
def get_notification(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    store_id: Optional[int] = Query(default=None, gt=0),
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_READ)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).get_notification(actor, notification_id, store_id=store_id)


@notifications_router.patch(
    "/{notification_id}",
    response_model=NotificationResponse,
    operation_id="notifications_update",
    summary="Update Notification",
    description="Partially updates a draft or scheduled notification while protecting tenant and sender fields.",
)
def update_notification(
    payload: NotificationUpdate,
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    store_id: Optional[int] = Query(default=None, gt=0),
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_UPDATE)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).update_notification(
        actor,
        notification_id,
        payload,
        store_id=store_id,
    )


@notifications_router.delete(
    "/{notification_id}",
    response_model=NotificationDeleteResponse,
    operation_id="notifications_delete",
    summary="Delete Notification",
    description="Soft-deletes a notification enforcing tenant, store, and RBAC rules.",
)
def delete_notification(
    notification_id: int = Path(..., gt=0, description="Notification ID"),
    store_id: Optional[int] = Query(default=None, gt=0),
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_DELETE)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).delete_notification(actor, notification_id, store_id=store_id)


# ==============================================================================
# 4. NOTIFICATION TEMPLATES
# ==============================================================================


@templates_router.post(
    "",
    response_model=NotificationTemplateResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="notification_templates_create",
    summary="Create Notification Template",
    description="Creates a tenant-specific template (or platform default template when invoked by a Super Admin).",
)
def create_notification_template(
    payload: NotificationTemplateCreate,
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_MANAGE)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).create_template(actor, payload)


@templates_router.get(
    "",
    response_model=NotificationTemplateListResponse,
    operation_id="notification_templates_list",
    summary="List Notification Templates",
    description="Lists notification templates visible to the tenant (including platform defaults) or Super Admin.",
)
def list_notification_templates(
    include_platform_defaults: bool = Query(default=True),
    event_type: Optional[str] = Query(default=None, min_length=2, max_length=100),
    channel: Optional[NotificationChannel] = Query(default=None),
    locale: Optional[str] = Query(default=None, min_length=2, max_length=16),
    is_active: Optional[bool] = Query(default=None),
    search: Optional[str] = Query(default=None, min_length=1, max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    actor: NotificationActorContext = Depends(
        require_notification_permission(NOTIFICATIONS_READ, NOTIFICATIONS_MANAGE)
    ),
    db: Session = Depends(get_db),
):
    return NotificationService(db).list_templates(
        actor,
        include_platform_defaults=include_platform_defaults,
        event_code=event_type.strip() if event_type else None,
        channel=channel.value if channel else None,
        locale=locale.strip() if locale else None,
        is_active=is_active,
        search=search,
        page=page,
        page_size=page_size,
    )


@templates_router.get(
    "/{template_id}",
    response_model=NotificationTemplateResponse,
    operation_id="notification_templates_get",
    summary="Get Notification Template by ID",
    description="Retrieves a tenant-owned or platform-default notification template.",
)
def get_notification_template(
    template_id: int = Path(..., gt=0, description="Template ID"),
    actor: NotificationActorContext = Depends(
        require_notification_permission(NOTIFICATIONS_READ, NOTIFICATIONS_MANAGE)
    ),
    db: Session = Depends(get_db),
):
    return NotificationService(db).get_template(actor, template_id)


@templates_router.put(
    "/{template_id}",
    response_model=NotificationTemplateResponse,
    operation_id="notification_templates_update",
    summary="Update Notification Template",
    description="Full update of a tenant-owned template (or platform default by Super Admin). Tenants cannot modify platform defaults.",
)
def update_notification_template(
    payload: NotificationTemplateUpdate,
    template_id: int = Path(..., gt=0, description="Template ID"),
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_MANAGE)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).update_template(actor, template_id, payload)


@templates_router.delete(
    "/{template_id}",
    response_model=NotificationTemplateDeleteResponse,
    operation_id="notification_templates_delete",
    summary="Delete Notification Template",
    description="Deletes a tenant-owned template (or platform default by Super Admin). Tenants cannot delete platform defaults.",
)
def delete_notification_template(
    template_id: int = Path(..., gt=0, description="Template ID"),
    actor: NotificationActorContext = Depends(require_notification_permission(NOTIFICATIONS_MANAGE)),
    db: Session = Depends(get_db),
):
    return NotificationService(db).delete_template(actor, template_id)


@templates_router.post(
    "/{template_id}/preview",
    response_model=NotificationTemplatePreviewResponse,
    operation_id="notification_templates_preview",
    summary="Preview Rendered Notification Template",
    description="Renders a notification template with sample context variables.",
)
def preview_notification_template(
    payload: NotificationTemplatePreviewRequest,
    template_id: int = Path(..., gt=0, description="Template ID"),
    actor: NotificationActorContext = Depends(
        require_notification_permission(NOTIFICATIONS_READ, NOTIFICATIONS_MANAGE)
    ),
    db: Session = Depends(get_db),
):
    return NotificationService(db).preview_template(actor, template_id, payload.context)


# Unified router exported to app/main.py
router = APIRouter()
router.include_router(notifications_router)
router.include_router(templates_router)
