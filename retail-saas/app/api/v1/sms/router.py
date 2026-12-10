import secrets
from typing import Literal, Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import (
    require_operational_write,
    require_permission,
    resolve_effective_store_id,
)
from app.core.exceptions import NotFoundException
from app.models.sms import SMSMessage
from app.models.user import User
from app.schemas.sms import SMSMessageListResponse, SMSMessageResponse
from app.services.billing_service import BillingService
from app.services.sms_service import SMSService


router = APIRouter(prefix="/sms", tags=["sms"])


@router.post(
    "/invoices/{invoice_id}",
    response_model=SMSMessageResponse,
    status_code=202,
    dependencies=[Depends(require_operational_write)],
    summary="Send Invoice by SMS",
)
def send_invoice_sms(
    invoice_id: int,
    user: User = Depends(require_permission("invoices:create")),
    db: Session = Depends(get_db),
):
    invoice = BillingService(db).get_invoice(
        user.tenant_id,
        invoice_id,
        user=user,
    )
    return SMSService(db).queue_invoice_sms(invoice)


@router.get(
    "/history",
    response_model=SMSMessageListResponse,
    summary="List Invoice SMS History",
)
def list_sms_history(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    store_id: Optional[int] = Query(default=None, gt=0),
    invoice_id: Optional[int] = Query(default=None, gt=0),
    status: Optional[
        Literal["PENDING", "SENT", "DELIVERED", "FAILED"]
    ] = None,
    user: User = Depends(require_permission("invoices:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(db, user, store_id)
    return SMSService(db).list_messages(
        tenant_id=user.tenant_id,
        page=page,
        page_size=page_size,
        store_id=effective_store_id,
        invoice_id=invoice_id,
        status=status,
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
    expected_token = get_settings().SMS_STATUS_CALLBACK_TOKEN
    if not expected_token or not secrets.compare_digest(token, expected_token):
        raise HTTPException(status_code=403, detail="Invalid SMS callback token")

    raw_body = (await request.body()).decode("utf-8", errors="replace")
    form = parse_qs(raw_body, keep_blank_values=True)
    values = {key.lower(): items[0] for key, items in form.items() if items}
    provider_status = (
        values.get("messagestatus") or values.get("status", "")
    ).strip()
    if not provider_status:
        raise HTTPException(status_code=422, detail="SMS delivery status is required")

    service = SMSService(db)
    updated = service.update_delivery_status(
        provider_message_id=values.get("messagesid"),
        provider_status=provider_status,
        detail=values.get("errormessage") or values.get("errorcode"),
    )
    if not updated:
        raise NotFoundException("SMS message not found")
    return {"success": True}
