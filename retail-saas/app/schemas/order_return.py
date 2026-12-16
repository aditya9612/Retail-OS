import re
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.schemas._decimal import QuantityDecimal
from app.utils.validators import validate_decimal_quantity_input


class OrderReturnSlipMode(str, Enum):
    preview = "preview"
    view = "view"
    download = "download"
    pdf = "pdf"
    html = "html"
    json = "json"


VALID_RETURN_STATUSES = [
    "requested",
    "approved",
    "rejected",
    "completed",
]

VALID_RETURN_TYPES = [
    "refund",
    "store_credit",
    "exchange",
]


class OrderReturnItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_item_id: StrictInt = Field(
        ...,
        gt=0,
        description="Order item ID must be a positive integer",
    )
    quantity: Decimal = Field(
        ...,
        gt=0,
        le=100000,
        description="Quantity to return must be greater than zero",
    )

    @field_validator("quantity", mode="before")
    @classmethod
    def validate_quantity(cls, value: Any) -> Decimal:
        return validate_decimal_quantity_input(
            value,
            field_name="Quantity",
            allow_zero=False,
            max_decimal_places=3,
            max_value=Decimal("100000"),
        )
    condition: Optional[str] = Field(
        default="sellable",
        description="Condition of returned item: sellable, damaged, defective",
    )

    @field_validator("condition", mode="before")
    @classmethod
    def validate_condition(cls, value: Optional[str]) -> str:
        if value is None:
            return "sellable"
        if not isinstance(value, str):
            raise ValueError("Condition must be a string")
        val = value.strip().lower()
        if not val:
            raise ValueError("Condition cannot be empty or whitespace")
        if val not in {"sellable", "damaged", "defective"}:
            raise ValueError("Invalid condition. Allowed values: sellable, damaged, defective")
        return val


class OrderReturnItemResponse(BaseModel):
    id: int
    order_return_id: int
    order_item_id: int
    product_id: int
    product_name: Optional[str] = None
    sku: Optional[str] = None
    quantity: QuantityDecimal
    unit_price: Decimal
    total_amount: Decimal
    condition: str

    model_config = {
        "from_attributes": True
    }

DISALLOWED_RETURN_PLACEHOLDERS = {
    "string",
    "null",
    "none",
    "undefined",
    "test",
    "sample",
    "dummy",
    "temp",
    "n/a",
    "na",
    "null value",
    "unknown",
    "placeholder",
    "reason",
    "remarks",
}


def validate_return_text(
    value: Optional[str],
    field_name: str,
    min_length: int = 3,
    max_length: int = 500,
    required: bool = True,
) -> Optional[str]:
    if value is None:
        if required:
            raise ValueError(f"{field_name} is required")
        return None

    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")

    v = value.strip()
    if not v:
        if required:
            raise ValueError(f"{field_name} cannot be empty or whitespace")
        return None

    if len(v) < min_length or len(v) > max_length:
        raise ValueError(
            f"{field_name} must be between {min_length} and {max_length} characters"
        )

    clean_norm = re.sub(r"[^a-zA-Z]", "", v.lower())
    if v.lower() in DISALLOWED_RETURN_PLACEHOLDERS or clean_norm in DISALLOWED_RETURN_PLACEHOLDERS:
        raise ValueError(f"Please provide a valid {field_name.lower()}")

    if v.isdigit():
        raise ValueError(f"{field_name} cannot contain only numbers")

    alpha_chars = [c.lower() for c in v if c.isalpha()]
    if len(alpha_chars) < 3:
        raise ValueError(f"{field_name} must contain at least 3 alphabetic letters")

    if len(set(alpha_chars)) < 2:
        raise ValueError(f"{field_name} cannot consist of repetitive characters")

    if re.search(r"[-+*/=_./\\|@#$%^&*!~`?]{2,}", v):
        raise ValueError(f"{field_name} cannot contain consecutive special characters")

    if re.search(r"(.)\1{3,}", v, re.IGNORECASE):
        raise ValueError(f"{field_name} cannot consist of repetitive character sequences")

    if re.search(r"[bcdfghjklmnpqrstvwxyz]{5,}", v, re.IGNORECASE):
        raise ValueError(f"{field_name} contains invalid gibberish character sequence")

    if not re.fullmatch(r"[A-Za-z0-9\s,./#&'()\-:;!?]+", v):
        raise ValueError(f"{field_name} contains invalid characters")

    return v


def validate_return_type_value(
    value: Optional[str],
    default_if_none: Optional[str] = None,
) -> Optional[str]:
    if value is None:
        return default_if_none
    if not isinstance(value, str):
        raise ValueError("Return type must be a string")
    val = value.strip().lower()
    if not val:
        raise ValueError("Return type cannot be empty or whitespace")
    if val not in VALID_RETURN_TYPES:
        raise ValueError(f"Invalid return type. Allowed values: {VALID_RETURN_TYPES}")
    return val


def validate_return_items_unique(
    items: list[OrderReturnItemCreate],
) -> list[OrderReturnItemCreate]:
    seen_item_ids: set[int] = set()
    for item in items:
        if item.order_item_id in seen_item_ids:
            raise ValueError(f"Duplicate order_item_id {item.order_item_id} in return items")
        seen_item_ids.add(item.order_item_id)
    return items


class OrderReturnCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: StrictInt = Field(
        ...,
        gt=0,
        description="Order ID must be a positive integer",
    )

    customer_id: StrictInt = Field(
        ...,
        gt=0,
        description="Customer ID must be a positive integer",
    )

    reason: str = Field(
        ...,
        min_length=3,
        max_length=100,
        description="Return reason is required and must be 3-100 characters",
    )

    remarks: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=500,
        description="Return remarks are optional (3-500 characters if provided)",
    )

    return_type: Optional[str] = Field(
        default="refund",
        description="Return type: refund, store_credit, or exchange",
    )

    items: list[OrderReturnItemCreate] = Field(
        default_factory=list,
        max_length=100,
        description="Optional list of items to return (max 100). If empty, all order items are returned.",
    )

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        return validate_return_text(value, "Reason", min_length=3, max_length=100, required=True)

    @field_validator("remarks")
    @classmethod
    def validate_remarks(cls, value: str | None) -> str | None:
        return validate_return_text(value, "Remarks", min_length=3, max_length=500, required=False)

    @field_validator("return_type", mode="before")
    @classmethod
    def validate_return_type(cls, value: Optional[str]) -> str:
        return validate_return_type_value(value, default_if_none="refund")  # type: ignore[return-value]

    @field_validator("items")
    @classmethod
    def validate_items(cls, value: list[OrderReturnItemCreate]) -> list[OrderReturnItemCreate]:
        return validate_return_items_unique(value)


class OrderReturnUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=100,
        description="Return reason must be 3-100 characters",
    )

    remarks: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=500,
        description="Return remarks must be 3-500 characters",
    )

    return_type: Optional[str] = Field(
        default=None,
        description="Return type: refund, store_credit, or exchange",
    )

    items: Optional[list[OrderReturnItemCreate]] = Field(
        default=None,
        min_length=1,
        description="Optional replacement list of items to return (at least 1 item when provided)",
    )

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str | None) -> str | None:
        return validate_return_text(value, "Reason", min_length=3, max_length=100, required=False)

    @field_validator("remarks")
    @classmethod
    def validate_remarks(cls, value: str | None) -> str | None:
        return validate_return_text(value, "Remarks", min_length=3, max_length=500, required=False)

    @field_validator("return_type", mode="before")
    @classmethod
    def validate_return_type(cls, value: Optional[str]) -> Optional[str]:
        return validate_return_type_value(value, default_if_none=None)

    @field_validator("items")
    @classmethod
    def validate_items(
        cls,
        value: Optional[list[OrderReturnItemCreate]],
    ) -> Optional[list[OrderReturnItemCreate]]:
        if value is None:
            return None
        return validate_return_items_unique(value)


class OrderReturnStatusUpdate(BaseModel):
    status: str = Field(
        ...,
        min_length=1,
        max_length=30,
        description="Return status",
    )

    remarks: str = Field(
        ...,
        min_length=3,
        max_length=500,
        description="Remarks are required and must be 3-500 characters",
    )

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str) -> str:
        value = value.strip().lower()

        if not value:
            raise ValueError("Status cannot be empty")

        if value not in VALID_RETURN_STATUSES:
            raise ValueError(
                f"Invalid status. Allowed values: {VALID_RETURN_STATUSES}"
            )

        return value

    @field_validator("remarks")
    @classmethod
    def validate_remarks(cls, value: str) -> str:
        return validate_return_text(value, "Remarks", min_length=3, max_length=500, required=True)


class OrderReturnRejectRequest(BaseModel):
    remarks: str = Field(
        ...,
        min_length=3,
        max_length=500,
        description="Rejection reason is required and must be 3-500 characters",
    )

    @field_validator("remarks")
    @classmethod
    def validate_rejection_remarks(cls, value: str) -> str:
        return validate_return_text(value, "Rejection remarks", min_length=3, max_length=500, required=True)


class OrderReturnResponse(BaseModel):
    id: int
    tenant_id: int
    order_id: int
    customer_id: int
    return_number: Optional[str] = None
    return_type: str = "refund"
    total_amount: Decimal = Decimal("0.00")
    refund_amount: Decimal = Decimal("0.00")
    exchange_order_id: Optional[int] = None
    reason: str
    remarks: Optional[str] = None
    status: str
    approved_by_id: Optional[int] = None
    approved_at: Optional[datetime] = None
    rejected_by_id: Optional[int] = None
    rejected_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    completed_by_id: Optional[int] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    items: list[OrderReturnItemResponse] = Field(default_factory=list)

    model_config = {
        "from_attributes": True
    }


class OrderReturnCounts(BaseModel):
    total: int = 0
    requested: int = 0
    approved: int = 0
    completed: int = 0
    rejected: int = 0


class OrderReturnStatsResponse(BaseModel):
    total_returns: int = 0
    requested_count: int = 0
    approved_count: int = 0
    completed_count: int = 0
    rejected_count: int = 0
    total_refund_amount: Decimal = Decimal("0.00")


class OrderReturnExchangeItem(BaseModel):
    product_id: int = Field(..., gt=0, description="Product ID for exchange")
    quantity: Decimal = Field(..., gt=0, le=100000, description="Quantity for exchange")
    variant_id: Optional[int] = Field(default=None, description="Optional product variant ID")
    unit_price: Optional[Decimal] = Field(default=None, description="Optional override unit price")

    @field_validator("quantity", mode="before")
    @classmethod
    def validate_quantity(cls, value: Any) -> Decimal:
        return validate_decimal_quantity_input(
            value,
            field_name="Quantity",
            allow_zero=False,
            max_decimal_places=3,
            max_value=Decimal("100000"),
        )


class OrderReturnExchangeRequest(BaseModel):
    exchange_items: list[OrderReturnExchangeItem] = Field(
        ...,
        min_length=1,
        max_length=100,
        description="At least one exchange item is required (max 100)",
    )
    notes: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Exchange notes or customer instructions",
    )


class OrderReturnSlipItem(BaseModel):
    order_item_id: int
    product_id: int
    product_name: str
    sku: Optional[str] = None
    quantity: QuantityDecimal
    unit_price: Decimal
    total_amount: Decimal
    condition: str


class OrderReturnSlipResponse(BaseModel):
    return_id: int
    return_number: str
    status: str
    return_type: str
    created_at: datetime
    order_id: int
    order_number: Optional[str] = None
    customer_id: int
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    business_name: Optional[str] = None
    store_address: Optional[str] = None
    store_phone: Optional[str] = None
    gstin: Optional[str] = None
    footer_text: Optional[str] = None
    total_amount: Decimal
    refund_amount: Decimal
    reason: str
    remarks: Optional[str] = None
    items: list[OrderReturnSlipItem] = Field(default_factory=list)
