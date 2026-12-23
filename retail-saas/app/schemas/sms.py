from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


SMSDeliveryStatus = Literal["PENDING", "SENT", "DELIVERED", "FAILED"]
SMSProviderType = Literal["mock", "twilio", "exotel"]


class SMSMessageResponse(BaseModel):
    id: int
    tenant_id: int
    store_id: Optional[int] = None
    customer_id: Optional[int] = None
    invoice_id: Optional[int] = None
    order_id: Optional[int] = None
    communication_id: Optional[int] = None
    message_type: str = "invoice"
    dlt_template_id: Optional[str] = None
    recipient_phone: str
    message: str
    provider: str
    provider_message_id: Optional[str] = None
    status: SMSDeliveryStatus
    error_message: Optional[str] = None
    attempt_count: int
    sent_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SMSMessageListResponse(BaseModel):
    items: list[SMSMessageResponse]
    total: int
    page: int
    page_size: int
    total_pages: int = 0


class SMSSettingResponse(BaseModel):
    id: Optional[int] = None
    tenant_id: int
    store_id: Optional[int] = None
    provider: str = "mock"
    is_enabled: bool = True
    auto_send_invoice: bool = False
    auto_send_order_confirm: bool = False
    auto_send_payment_confirm: bool = False
    auto_send_khata_reminder: bool = False
    auto_send_delivery: bool = False
    auto_send_return: bool = False
    sender_id: Optional[str] = None
    twilio_account_sid: Optional[str] = None
    twilio_messaging_service_sid: Optional[str] = None
    has_twilio_auth_token: bool = False
    exotel_account_sid: Optional[str] = None
    exotel_base_url: Optional[str] = None
    has_exotel_credentials: bool = False
    dlt_entity_id: Optional[str] = None
    dlt_invoice_template_id: Optional[str] = None
    dlt_otp_template_id: Optional[str] = None
    dlt_general_template_id: Optional[str] = None
    dlt_order_template_id: Optional[str] = None
    dlt_payment_template_id: Optional[str] = None
    dlt_delivery_template_id: Optional[str] = None
    dlt_return_template_id: Optional[str] = None
    dlt_khata_template_id: Optional[str] = None
    khata_min_balance: Decimal = Decimal("100.00")
    source: str = "env_default"
    updated_at: Optional[datetime] = None


class SMSSettingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    store_id: Optional[int] = Field(default=None, gt=0)
    provider: Optional[SMSProviderType] = None
    is_enabled: Optional[bool] = None
    auto_send_invoice: Optional[bool] = None
    auto_send_order_confirm: Optional[bool] = None
    auto_send_payment_confirm: Optional[bool] = None
    auto_send_khata_reminder: Optional[bool] = None
    auto_send_delivery: Optional[bool] = None
    auto_send_return: Optional[bool] = None
    sender_id: Optional[str] = Field(default=None, max_length=50)
    twilio_account_sid: Optional[str] = Field(default=None, max_length=100)
    twilio_auth_token: Optional[str] = Field(default=None, max_length=500)
    twilio_messaging_service_sid: Optional[str] = Field(default=None, max_length=100)
    exotel_api_key: Optional[str] = Field(default=None, max_length=150)
    exotel_api_secret: Optional[str] = Field(default=None, max_length=500)
    exotel_account_sid: Optional[str] = Field(default=None, max_length=100)
    exotel_base_url: Optional[str] = Field(default=None, max_length=255)
    dlt_entity_id: Optional[str] = Field(default=None, max_length=100)
    dlt_invoice_template_id: Optional[str] = Field(default=None, max_length=100)
    dlt_otp_template_id: Optional[str] = Field(default=None, max_length=100)
    dlt_general_template_id: Optional[str] = Field(default=None, max_length=100)
    dlt_order_template_id: Optional[str] = Field(default=None, max_length=100)
    dlt_payment_template_id: Optional[str] = Field(default=None, max_length=100)
    dlt_delivery_template_id: Optional[str] = Field(default=None, max_length=100)
    dlt_return_template_id: Optional[str] = Field(default=None, max_length=100)
    dlt_khata_template_id: Optional[str] = Field(default=None, max_length=100)
    khata_min_balance: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("999999.99"))

    @field_validator("provider", mode="before")
    @classmethod
    def normalize_provider(cls, v):
        if v is None:
            return None
        return str(v).strip().lower()


class SMSSendCustomRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    customer_id: Optional[int] = Field(default=None, gt=0)
    phone: Optional[str] = Field(default=None, min_length=8, max_length=30)
    store_id: Optional[int] = Field(default=None, gt=0)
    message: str = Field(..., min_length=2, max_length=1600)
    message_type: Literal[
        "custom",
        "khata_reminder",
        "order_confirmation",
        "payment_confirmation",
        "delivery_update",
        "return_update",
    ] = "custom"
    dlt_template_id: Optional[str] = Field(default=None, max_length=100)

    @field_validator("message")
    @classmethod
    def validate_message(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("SMS message must contain at least 2 characters")
        return cleaned

    @model_validator(mode="after")
    def validate_target(self) -> "SMSSendCustomRequest":
        if self.customer_id is None and not self.phone:
            raise ValueError("Either customer_id or phone must be provided")
        return self


class SMSKhataReminderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    store_id: Optional[int] = Field(default=None, gt=0)
    custom_message: Optional[str] = Field(default=None, min_length=2, max_length=1600)


class SMSKhataBroadcastRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    store_id: Optional[int] = Field(default=None, gt=0)
    min_balance: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("999999.99"))
    async_mode: bool = False


class SMSKhataBroadcastResponse(BaseModel):
    success: bool = True
    status: str = "completed"
    task_id: Optional[str] = None
    total_eligible: int
    queued_count: int
    skipped_count: int
    failed_count: int
    message: str


class SMSTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    phone: str = Field(..., min_length=8, max_length=30)
    store_id: Optional[int] = Field(default=None, gt=0)
    message: Optional[str] = Field(
        default="Test SMS from Retail-OS: SMS configuration is working.",
        min_length=2,
        max_length=500,
    )


class SMSTestResponse(BaseModel):
    success: bool = True
    provider: str
    sms_message_id: int
    status: SMSDeliveryStatus
    provider_message_id: Optional[str] = None
    message: str
