from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict


SMSDeliveryStatus = Literal["PENDING", "SENT", "DELIVERED", "FAILED"]


class SMSMessageResponse(BaseModel):
    id: int
    tenant_id: int
    store_id: Optional[int]
    customer_id: Optional[int]
    invoice_id: Optional[int]
    recipient_phone: str
    message: str
    provider: str
    provider_message_id: Optional[str]
    status: SMSDeliveryStatus
    error_message: Optional[str]
    attempt_count: int
    sent_at: Optional[datetime]
    delivered_at: Optional[datetime]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SMSMessageListResponse(BaseModel):
    items: list[SMSMessageResponse]
    total: int
    page: int
    page_size: int
