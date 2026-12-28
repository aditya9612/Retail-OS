from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Optional
import json
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


PaymentStatusValue = Literal[
    "pending",
    "completed",
    "success",
    "failed",
    "cancelled",
    "refunded",
]

PaymentMethodValue = Literal[
    "cash",
    "upi",
    "card",
    "wallet",
    "qr",
]

GatewayEnvironment = Literal[
    "TEST",
    "LIVE",
]

GatewayProvider = Literal[
    "razorpay",
    "phonepe",
    "cashfree",
    "paytm",
    "bharatpe",
    "google_pay",
]

GatewayStatus = Literal[
    "ACTIVE",
    "INACTIVE",
]

SettlementStatus = Literal[
    "pending",
    "processing",
    "completed",
    "failed",
]

WebhookStatus = Literal[
    "received",
    "processed",
    "failed",
]


TRANSACTION_ID_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$"
)

GATEWAY_NAME_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9 -]{1,99}$"
)

MERCHANT_ID_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{2,254}$"
)

REFERENCE_NO_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_-]{1,99}$"
)

UPI_ID_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{1,100}@[A-Za-z0-9][A-Za-z0-9.-]{1,100}$"
)


def validate_transaction_id(value: str) -> str:
    value = value.strip()

    if not value:
        raise ValueError("Transaction ID cannot be empty")

    if value.lstrip("0") == "":
        raise ValueError("Transaction ID cannot be zero")

    if value.lower() in {
        "string",
        "test",
        "dummy",
        "sample",
        "null",
        "none",
        "txn",
        "transaction",
        "1234",
        "12345",
        "123456",
        "ordinary",
        "order_id",
    }:
        raise ValueError(f"Transaction ID cannot be placeholder '{value}'")

    if len(value) < 4:
        raise ValueError("Transaction ID must be at least 4 characters")

    if not TRANSACTION_ID_PATTERN.fullmatch(value):
        raise ValueError(
            "Transaction ID may contain only letters, numbers, hyphens and underscores"
        )

    if not any(character.isdigit() for character in value):
        raise ValueError("Transaction ID must contain at least one digit")

    return value


def validate_upi_id(value: str) -> str:
    value = value.strip()

    if not UPI_ID_PATTERN.fullmatch(value):
        raise ValueError("Invalid UPI ID format")

    return value


class PaymentCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    order_id: int = Field(
        ...,
        gt=0,
    )

    payment_method: PaymentMethodValue

    amount: Decimal = Field(
        ...,
        ge=Decimal("1.00"),
        max_digits=12,
        decimal_places=2,
    )

    transaction_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=100,
    )

    @field_validator("payment_method", mode="before")
    @classmethod
    def normalize_payment_method(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().lower()

        if not value:
            raise ValueError("Payment method cannot be empty")

        return value

    @field_validator("transaction_id", mode="before")
    @classmethod
    def normalize_transaction_id(cls, value: Any) -> Any:
        # Treat an empty transaction ID as omitted. Cash payments do not need one;
        # non-cash payments are rejected by validate_transaction_requirement.
        if isinstance(value, str) and not value.strip():
            return None

        return value

    @field_validator("transaction_id")
    @classmethod
    def validate_transaction(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None

        return validate_transaction_id(value)

    @model_validator(mode="after")
    def validate_transaction_requirement(self):
        if self.payment_method == "cash":
            if self.transaction_id is not None:
                raise ValueError(
                    "Transaction ID must not be provided for cash payments"
                )
        else:
            if self.transaction_id is None:
                raise ValueError(
                    "Transaction ID is required for non-cash payments"
                )

            tx_upper = self.transaction_id.strip().upper()
            if self.payment_method == "upi" and tx_upper.startswith("CASH"):
                raise ValueError(
                    "Transaction ID for UPI payment cannot start with 'CASH'"
                )
            if self.payment_method == "card" and tx_upper.startswith("CASH"):
                raise ValueError(
                    "Transaction ID for Card payment cannot start with 'CASH'"
                )

        return self


class PaymentVerify(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    transaction_id: str = Field(
        ...,
        min_length=1,
        max_length=100,
    )

    status: PaymentStatusValue

    gateway_response: str = Field(
        ...,
        min_length=1,
        max_length=1000,
    )

    @field_validator("transaction_id")
    @classmethod
    def validate_transaction(cls, value: str) -> str:
        return validate_transaction_id(value)

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().lower()

        if not value:
            raise ValueError("Payment status cannot be empty")

        return value

    @field_validator("status")
    @classmethod
    def normalize_success_status(
        cls,
        value: PaymentStatusValue,
    ) -> PaymentStatusValue:
        if value == "success":
            return "completed"

        return value

    @field_validator("gateway_response")
    @classmethod
    def validate_gateway_response(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Gateway response cannot be empty")

        return value


class PaymentGatewayCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional store ID to bind payment gateway to a branch",
    )

    gateway_name: str = Field(
        ...,
        min_length=2,
        max_length=100,
    )

    provider: Optional[GatewayProvider] = Field(
        default=None,
        description="Optional payment gateway provider (inferred from gateway_name when omitted)",
    )

    merchant_id: str = Field(
        ...,
        min_length=3,
        max_length=255,
    )

    api_key: str = Field(
        ...,
        min_length=1,
        max_length=2000,
    )

    secret_key: str = Field(
        ...,
        min_length=1,
        max_length=2000,
    )

    webhook_secret: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=2000,
    )

    environment: GatewayEnvironment = "TEST"

    status: GatewayStatus = "ACTIVE"

    @field_validator("gateway_name")
    @classmethod
    def validate_gateway_name(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Gateway name cannot be empty")

        if not GATEWAY_NAME_PATTERN.fullmatch(value):
            raise ValueError(
                "Gateway name may contain only letters, numbers, spaces and hyphens"
            )

        return value

    @field_validator("merchant_id")
    @classmethod
    def validate_merchant_id(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Merchant ID cannot be empty")

        if not MERCHANT_ID_PATTERN.fullmatch(value):
            raise ValueError("Invalid merchant ID format")

        return value

    @field_validator("api_key", "secret_key", "webhook_secret")
    @classmethod
    def validate_credentials(
        cls,
        value: Optional[str],
    ) -> Optional[str]:
        if value is None:
            return None

        value = value.strip()

        if not value:
            raise ValueError("Credential cannot be empty")

        return value

    @field_validator("environment", mode="before")
    @classmethod
    def validate_environment(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().upper()

        if not value:
            raise ValueError("Environment cannot be empty")

        return value

    @field_validator("status", mode="before")
    @classmethod
    def validate_gateway_status(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().upper()

        if not value:
            raise ValueError("Gateway status cannot be empty")

        return value


class PaymentGatewayUpdate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional store ID to assign payment gateway to a branch",
    )

    gateway_name: Optional[str] = Field(
        default=None,
        min_length=2,
        max_length=100,
    )

    provider: Optional[GatewayProvider] = Field(
        default=None,
        description="Optional payment gateway provider",
    )

    merchant_id: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=255,
    )

    api_key: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=2000,
    )

    secret_key: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=2000,
    )

    webhook_secret: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=2000,
    )

    environment: Optional[GatewayEnvironment] = None

    status: Optional[GatewayStatus] = None

    @field_validator("gateway_name")
    @classmethod
    def validate_gateway_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None

        value = value.strip()

        if not GATEWAY_NAME_PATTERN.fullmatch(value):
            raise ValueError(
                "Gateway name may contain only letters, numbers, spaces and hyphens"
            )

        return value

    @field_validator("merchant_id")
    @classmethod
    def validate_merchant_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None

        value = value.strip()

        if not MERCHANT_ID_PATTERN.fullmatch(value):
            raise ValueError("Invalid merchant ID format")

        return value

    @field_validator("api_key", "secret_key", "webhook_secret")
    @classmethod
    def validate_credentials(
        cls,
        value: Optional[str],
    ) -> Optional[str]:
        if value is None:
            return None

        value = value.strip()

        if not value:
            raise ValueError("Credential cannot be empty")

        return value

    @field_validator("environment", mode="before")
    @classmethod
    def validate_environment(cls, value: Any) -> Any:
        if value is None:
            return None

        if not isinstance(value, str):
            return value

        value = value.strip().upper()

        if not value:
            raise ValueError("Environment cannot be empty")

        return value

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, value: Any) -> Any:
        if value is None:
            return None

        if not isinstance(value, str):
            return value

        value = value.strip().upper()

        if not value:
            raise ValueError("Gateway status cannot be empty")

        return value


class PaymentGatewayResponse(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
    )

    id: int
    tenant_id: int
    store_id: Optional[int] = None
    gateway_name: str
    provider: Optional[str] = None
    merchant_id: str
    environment: str
    status: str
    created_at: datetime
    updated_at: datetime


class PaymentSplitCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    transaction_id: int = Field(
        ...,
        gt=0,
    )

    payment_method: PaymentMethodValue

    amount: Decimal = Field(
        ...,
        ge=Decimal("1.00"),
        max_digits=12,
        decimal_places=2,
    )

    @field_validator("payment_method", mode="before")
    @classmethod
    def normalize_payment_method(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().lower()

        if not value:
            raise ValueError("Payment method cannot be empty")

        return value


class PaymentSplitResponse(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
    )

    id: int
    transaction_id: int
    payment_method: str
    amount: Decimal
    status: Optional[str] = "completed"
    created_at: Optional[datetime] = None


class SettlementCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional store ID to associate this settlement with a branch",
    )

    gateway_id: int = Field(
        ...,
        gt=0,
    )

    settlement_date: date

    total_amount: Decimal = Field(
        ...,
        ge=Decimal("1.00"),
        max_digits=12,
        decimal_places=2,
    )

    status: SettlementStatus

    reference_no: str = Field(
        ...,
        min_length=2,
        max_length=100,
    )

    @field_validator("settlement_date")
    @classmethod
    def validate_settlement_date(cls, value: date) -> date:
        from datetime import timedelta
        if value > date.today() + timedelta(days=7):
            raise ValueError("Settlement date cannot be more than 7 days in the future")

        return value

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().lower()

        if not value:
            raise ValueError("Settlement status cannot be empty")

        return value

    @field_validator("reference_no")
    @classmethod
    def validate_reference_no(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Reference number cannot be empty")

        if not REFERENCE_NO_PATTERN.fullmatch(value):
            raise ValueError("Invalid reference number format")

        return value


class SettlementResponse(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
    )

    id: int
    tenant_id: int
    store_id: Optional[int] = None
    gateway_id: int
    settlement_date: date
    total_amount: Decimal
    status: str
    reference_no: Optional[str] = None
    settled_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class PaymentWebhookRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    event_type: str = Field(
        ...,
        min_length=1,
        max_length=100,
    )

    transaction_id: str = Field(
        ...,
        min_length=1,
        max_length=100,
    )

    payload: dict[str, Any] = Field(
        ...,
        min_length=1,
    )

    status: WebhookStatus

    @field_validator("event_type")
    @classmethod
    def validate_event_type(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Event type cannot be empty")

        if value not in {
            "payment.completed",
            "payment.failed",
            "payment.refunded",
            "refund.processed",
            "refund.failed",
        }:
            raise ValueError(
                "Unsupported payment event type. Allowed values: "
                "payment.completed, payment.failed, payment.refunded, refund.processed, refund.failed"
            )

        return value

    @field_validator("transaction_id")
    @classmethod
    def validate_transaction(cls, value: str) -> str:
        return validate_transaction_id(value)

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().lower()

        if not value:
            raise ValueError("Webhook status cannot be empty")

        return value


class PaymentWebhookLogCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    event_type: str = Field(
        ...,
        min_length=1,
        max_length=100,
    )

    transaction_id: str = Field(
        ...,
        min_length=1,
        max_length=100,
    )

    payload: str = Field(
        ...,
        min_length=2,
        max_length=100000,
    )

    status: WebhookStatus = "received"

    @field_validator("event_type")
    @classmethod
    def validate_event_type(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Event type cannot be empty")

        return value

    @field_validator("transaction_id")
    @classmethod
    def validate_transaction(cls, value: str) -> str:
        return validate_transaction_id(value)

    @field_validator("payload")
    @classmethod
    def validate_payload(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Webhook payload cannot be empty")

        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = None

        if parsed in (None, {}, [], ""):
            raise ValueError("Webhook payload cannot be empty")

        return value

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value

        value = value.strip().lower()

        if not value:
            raise ValueError("Webhook status cannot be empty")

        return value


class PaymentWebhookLogResponse(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
    )

    id: int
    tenant_id: int
    event_type: str
    transaction_id: str
    payload: str
    status: str
    created_at: datetime
    updated_at: datetime


class PaymentCounts(BaseModel):
    total: int = 0
    completed: int = 0
    pending: int = 0
    failed: int = 0
    refunded: int = 0


class RazorpayOrderCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    order_id: int = Field(
        ...,
        gt=0,
        description="Internal order ID to create Razorpay order for",
    )

    amount: Decimal = Field(
        ...,
        ge=Decimal("1.00"),
        max_digits=12,
        decimal_places=2,
        description="Amount in INR (e.g. 500.00)",
    )

    currency: str = Field(
        default="INR",
        min_length=3,
        max_length=3,
        description="Currency code (default INR)",
    )

    receipt: Optional[str] = Field(
        default=None,
        max_length=40,
        description="Optional custom receipt ID (defaults to internal order number)",
    )

    notes: Optional[dict[str, str]] = Field(
        default=None,
        description="Optional metadata notes (max 15 key-value pairs)",
    )


class RazorpayOrderResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )

    razorpay_order_id: str
    amount: Decimal
    currency: str
    key_id: str
    internal_order_id: int
    receipt: Optional[str] = None


class RazorpayPaymentVerify(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    razorpay_payment_id: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Razorpay payment ID returned by checkout",
    )

    razorpay_order_id: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Razorpay order ID returned by order creation",
    )

    razorpay_signature: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Razorpay payment signature to verify",
    )

    internal_order_id: int = Field(
        ...,
        gt=0,
        description="Internal order ID the payment belongs to",
    )


class RazorpayPaymentVerifyResponse(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )

    success: bool
    message: str
    payment_id: int
    razorpay_payment_id: str
    status: str


class UPIIntentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: int = Field(..., gt=0)
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    provider: Optional[str] = Field(default=None, pattern="^(phonepe|cashfree|razorpay|google_pay|paytm|bharatpe)$")
    store_id: Optional[int] = Field(default=None, gt=0)
    customer_vpa: Optional[str] = Field(default=None, max_length=100, pattern=r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$")


class UPIIntentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    merchant_order_id: str
    amount: float
    payment_id: Optional[int] = None
    razorpay_order_id: Optional[str] = None
    payment_session_id: Optional[str] = None
    payload: Optional[dict] = None
    checksum: Optional[str] = None
    api_endpoint: Optional[str] = None
    redirect_url: Optional[str] = None
    intent_url: Optional[str] = None
    payee_vpa: Optional[str] = None
    key_id: Optional[str] = None
    razorpay_order_endpoint: Optional[str] = None
    app_id: Optional[str] = None


class UPICollectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: int = Field(..., gt=0)
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    customer_vpa: str = Field(..., max_length=100, pattern=r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$")
    provider: Optional[str] = Field(default=None, pattern="^(phonepe|cashfree)$")
    store_id: Optional[int] = Field(default=None, gt=0)


class UPICollectResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    merchant_order_id: str
    amount: float
    payment_id: Optional[int] = None
    status: Optional[str] = None
    payment_session_id: Optional[str] = None
    payload: Optional[dict] = None
    checksum: Optional[str] = None
    api_endpoint: Optional[str] = None
    app_id: Optional[str] = None
    vpa: Optional[str] = None


class UPIStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    raw_state: Optional[str] = None
    transaction_id: Optional[str] = None
    amount: Optional[float] = None
    provider: Optional[str] = None
    error: Optional[str] = None
    payment_id: Optional[int] = None
    gateway_transaction_id: Optional[str] = None
    paid_at: Optional[str] = None


class UPIRefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payment_id: int = Field(..., gt=0)
    refund_id: Optional[int] = Field(default=None, gt=0)
    amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    reason: str = Field(default="Customer request", max_length=200)


class UPIRefundResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    success: bool
    refund_id: Optional[str] = None
    local_refund_id: Optional[int] = None
    status: Optional[str] = None
    error: Optional[str] = None
    refund: Optional[dict] = None


class UPIProviderStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    name: str
    provider: str
    store_id: Optional[int] = None
    config_keys: list[str] = []
