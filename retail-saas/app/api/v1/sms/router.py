import secrets
from typing import Literal, Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import NotFoundException
from app.core.secrets import decrypt_secret
from app.core.security import (
    is_tenant_wide_authorized,
    require_operational_write,
    require_permission,
    resolve_effective_store_id,
)
from app.models.sms import SMSMessage
from app.models.user import User
from app.schemas.sms import (
    SMSKhataBroadcastRequest,
    SMSKhataBroadcastResponse,
    SMSKhataReminderRequest,
    SMSMessageListResponse,
    SMSMessageResponse,
    SMSSendCustomRequest,
    SMSSettingResponse,
    SMSSettingUpdate,
    SMSTestRequest,
    SMSTestResponse,
)
from app.services.billing_service import BillingService
from app.services.sms_provider import verify_twilio_signature
from app.services.sms_service import SMSService


router = APIRouter(prefix="/sms", tags=["sms"])


@router.get(
    "/settings",
    response_model=SMSSettingResponse,
    summary="Get Effective SMS Settings",
)
def get_sms_settings(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_permission("settings:read", "invoices:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(db, user, store_id)
    return SMSService(db).get_effective_settings(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
    )


@router.put(
    "/settings",
    response_model=SMSSettingResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Update Tenant or Store SMS Settings",
)
def update_sms_settings(
    payload: SMSSettingUpdate,
    user: User = Depends(require_permission("settings:update")),
    db: Session = Depends(get_db),
):
    effective_store_id = (
        None
        if payload.store_id is None and is_tenant_wide_authorized(user, db)
        else resolve_effective_store_id(db, user, payload.store_id)
    )
    return SMSService(db).update_settings(
        tenant_id=user.tenant_id,
        data=payload,
        store_id=effective_store_id,
    )


@router.post(
    "/test-connection",
    response_model=SMSTestResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Send Test SMS Using Active Provider Configuration",
)
def test_sms_connection(
    payload: SMSTestRequest,
    user: User = Depends(require_permission("settings:update", "invoices:create")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(db, user, payload.store_id)
    return SMSService(db).send_test_sms(
        tenant_id=user.tenant_id,
        phone=payload.phone,
        store_id=effective_store_id,
        message_text=payload.message,
        user=user,
    )


@router.post(
    "/invoices/{invoice_id}",
    response_model=SMSMessageResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Send Invoice by SMS",
)
def send_invoice_sms(
    invoice_id: int,
    force: bool = Query(default=False, description="Bypass duplicate send cooldown window"),
    user: User = Depends(require_permission("invoices:create")),
    db: Session = Depends(get_db),
):
    invoice = BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )
    service = SMSService(db)
    if not force:
        service.enforce_invoice_cooldown(user.tenant_id, invoice.id)
    return service.queue_invoice_sms(invoice)


@router.post(
    "/send",
    response_model=SMSMessageResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Send Custom or Promotional SMS",
)
def send_custom_sms(
    payload: SMSSendCustomRequest,
    user: User = Depends(require_permission("customers:update", "invoices:create")),
    db: Session = Depends(get_db),
):
    return SMSService(db).send_custom_sms(
        tenant_id=user.tenant_id,
        payload=payload,
        user=user,
    )


@router.post(
    "/khata-reminders/broadcast",
    response_model=SMSKhataBroadcastResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Broadcast Khata Balance Reminder SMS to Eligible Customers",
)
def broadcast_khata_reminder_sms(
    payload: Optional[SMSKhataBroadcastRequest] = None,
    user: User = Depends(require_permission("customers:update", "invoices:create")),
    db: Session = Depends(get_db),
):
    requested_store_id = payload.store_id if payload else None
    effective_store_id = (
        None
        if requested_store_id is None and is_tenant_wide_authorized(user, db)
        else resolve_effective_store_id(db, user, requested_store_id)
    )
    return SMSService(db).broadcast_khata_reminders(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        min_balance=payload.min_balance if payload else None,
        user=user,
        async_mode=bool(payload and payload.async_mode),
    )


@router.post(
    "/khata-reminders/{customer_id}",
    response_model=SMSMessageResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Send Khata Balance Reminder SMS to Customer",
)
def send_khata_reminder_sms(
    customer_id: int,
    payload: Optional[SMSKhataReminderRequest] = None,
    user: User = Depends(require_permission("customers:update", "invoices:create")),
    db: Session = Depends(get_db),
):
    requested_store_id = payload.store_id if payload else None
    effective_store_id = (
        None
        if requested_store_id is None and is_tenant_wide_authorized(user, db)
        else resolve_effective_store_id(db, user, requested_store_id)
    )
    return SMSService(db).send_khata_reminder(
        tenant_id=user.tenant_id,
        customer_id=customer_id,
        store_id=effective_store_id,
        custom_message=payload.custom_message if payload else None,
        user=user,
    )


@router.get(
    "/history",
    response_model=SMSMessageListResponse,
    summary="List SMS Message History",
)
def list_sms_history(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    store_id: Optional[int] = Query(default=None, gt=0),
    invoice_id: Optional[int] = Query(default=None, gt=0),
    customer_id: Optional[int] = Query(default=None, gt=0),
    message_type: Optional[str] = Query(default=None),
    status: Optional[
        Literal["PENDING", "SENT", "DELIVERED", "FAILED"]
    ] = None,
    user: User = Depends(require_permission("invoices:read", "customers:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(db, user, store_id)
    return SMSService(db).list_messages(
        tenant_id=user.tenant_id,
        page=page,
        page_size=page_size,
        store_id=effective_store_id,
        invoice_id=invoice_id,
        customer_id=customer_id,
        message_type=message_type,
        status=status,
    )


@router.get(
    "/messages/{message_id}",
    response_model=SMSMessageResponse,
    summary="Get SMS Message Details",
)
def get_sms_message(
    message_id: int,
    user: User = Depends(require_permission("invoices:read", "customers:read")),
    db: Session = Depends(get_db),
):
    return SMSService(db).get_message(
        tenant_id=user.tenant_id,
        message_id=message_id,
        user=user,
    )


@router.post(
    "/messages/{message_id}/retry",
    response_model=SMSMessageResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Retry Failed SMS Message",
)
def retry_sms_message(
    message_id: int,
    user: User = Depends(require_permission("invoices:create", "customers:update")),
    db: Session = Depends(get_db),
):
    return SMSService(db).retry_message(
        tenant_id=user.tenant_id,
        message_id=message_id,
        user=user,
    )


@router.post(
    "/twilio/status",
    include_in_schema=False,
)
async def twilio_sms_status(
    request: Request,
    token: str = Query(..., min_length=16),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    expected_token = settings.SMS_STATUS_CALLBACK_TOKEN
    if not expected_token or not secrets.compare_digest(token, expected_token):
        raise HTTPException(status_code=403, detail="Invalid SMS callback token")

    raw_body = (await request.body()).decode("utf-8", errors="replace")
    form = parse_qs(raw_body, keep_blank_values=True)
    raw_params = {key: items[0] for key, items in form.items() if items}
    values = {key.lower(): val for key, val in raw_params.items()}
    provider_status = (
        values.get("messagestatus") or values.get("status", "")
    ).strip()
    if not provider_status:
        raise HTTPException(status_code=422, detail="SMS delivery status is required")

    message_sid = values.get("messagesid")
    signature = request.headers.get("x-twilio-signature")
    auth_token = settings.TWILIO_AUTH_TOKEN
    if auth_token:
        auth_token = decrypt_secret(auth_token) or auth_token

    if message_sid:
        existing_msg = (
            db.query(SMSMessage)
            .filter(SMSMessage.provider_message_id == message_sid)
            .first()
        )
        if existing_msg:
            tenant_setting = SMSService(db)._get_setting_row(
                existing_msg.tenant_id,
                existing_msg.store_id,
            )
            if tenant_setting and tenant_setting.twilio_auth_token:
                decrypted = decrypt_secret(tenant_setting.twilio_auth_token)
                if decrypted:
                    auth_token = decrypted

    if auth_token and (signature is not None or settings.APP_ENV.lower() == "production"):
        candidate_urls: list[str] = [str(request.url)]
        fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        fwd_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
        path_with_query = f"{request.url.path}?{request.url.query}" if request.url.query else request.url.path
        if fwd_proto and fwd_host:
            candidate_urls.append(f"{fwd_proto}://{fwd_host}{path_with_query}")
        for configured_base in (
            getattr(settings, "SMS_PUBLIC_API_URL", ""),
            getattr(settings, "APP_BASE_URL", ""),
        ):
            if configured_base and configured_base.strip():
                candidate_urls.append(f"{configured_base.rstrip('/')}{path_with_query}")

        unique_urls = list(dict.fromkeys(candidate_urls))
        if not signature or not any(
            verify_twilio_signature(candidate_url, raw_params, signature, auth_token)
            for candidate_url in unique_urls
        ):
            raise HTTPException(status_code=403, detail="Invalid Twilio signature")

    service = SMSService(db)
    updated = service.update_delivery_status(
        provider_message_id=message_sid,
        provider_status=provider_status,
        detail=values.get("errormessage") or values.get("errorcode"),
        provider="twilio",
    )
    if not updated:
        raise NotFoundException("SMS message not found")
    return {"success": True}


@router.post(
    "/exotel/status",
    include_in_schema=False,
)
async def exotel_sms_status(
    request: Request,
    token: str = Query(..., min_length=16),
    db: Session = Depends(get_db),
):
    expected_token = get_settings().SMS_STATUS_CALLBACK_TOKEN
    if not expected_token or not secrets.compare_digest(token, expected_token):
        raise HTTPException(status_code=403, detail="Invalid SMS callback token")

    content_type = (request.headers.get("content-type") or "").lower()
    raw_body = (await request.body()).decode("utf-8", errors="replace")
    values: dict[str, str] = {}
    if "application/json" in content_type:
        import json

        try:
            parsed = json.loads(raw_body or "{}")
            if isinstance(parsed, dict):
                values = {str(k).lower(): str(v) for k, v in parsed.items() if v is not None}
        except ValueError:
            values = {}
    if not values:
        form = parse_qs(raw_body, keep_blank_values=True)
        values = {key.lower(): items[0] for key, items in form.items() if items}

    provider_status = (
        values.get("status")
        or values.get("detailedstatus")
        or values.get("messagestatus")
        or ""
    ).strip()
    if not provider_status:
        raise HTTPException(status_code=422, detail="SMS delivery status is required")

    provider_message_id = (
        values.get("sid")
        or values.get("smssid")
        or values.get("messagesid")
    )
    updated = SMSService(db).update_delivery_status(
        provider_message_id=provider_message_id,
        provider_status=provider_status,
        detail=values.get("detailedstatus") or values.get("statusmessage") or values.get("error"),
        provider="exotel",
    )
    if not updated:
        raise NotFoundException("SMS message not found")
    return {"success": True}
