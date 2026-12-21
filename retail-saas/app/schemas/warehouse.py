from datetime import datetime
from decimal import Decimal
import re
from typing import Any, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from app.schemas._decimal import QuantityDecimal


DISALLOWED_WAREHOUSE_PLACEHOLDERS = {
    "string",
    "test",
    "null",
    "none",
    "undefined",
    "n/a",
    "na",
    "unknown",
    "placeholder",
    "dummy",
    "sample",
    "address",
    "random",
}

FORBIDDEN_WAREHOUSE_NAME_SYMBOLS = set(r"^&@#$%*!~`+={}|[]\\:;\"'<>?/_")


def validate_warehouse_name(value: str | None, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValueError("Warehouse name cannot be null")
        return None

    if not isinstance(value, str):
        raise ValueError("Warehouse name must be a string")

    v = value.strip()
    if not v:
        raise ValueError("Warehouse name cannot be empty")

    if any(c in FORBIDDEN_WAREHOUSE_NAME_SYMBOLS for c in v):
        raise ValueError("Warehouse name contains invalid special characters")

    if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9\s\-.]*$", v):
        raise ValueError("Warehouse name contains invalid special characters")

    if re.search(r"[-.]{2,}", v):
        raise ValueError("Warehouse name cannot contain consecutive symbols")

    if v.lower() in DISALLOWED_WAREHOUSE_PLACEHOLDERS:
        raise ValueError("Please provide a valid warehouse name")

    if len(v) < 2 or len(v) > 100:
        raise ValueError("Warehouse name must be between 2 and 100 characters")

    if v.isdigit():
        raise ValueError("Warehouse name cannot contain only numbers")

    if not re.search(r"[A-Za-z]", v):
        raise ValueError("Warehouse name must contain at least one alphabetic character")

    alpha_chars = [c.lower() for c in v if c.isalpha()]
    if len(set(alpha_chars)) < 2:
        raise ValueError("Warehouse name cannot consist of repeating characters")

    return v


def validate_warehouse_code(value: str | None, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValueError("Warehouse code cannot be null")
        return None

    if not isinstance(value, str):
        raise ValueError("Warehouse code must be a string")

    v = value.strip().upper()
    if not v:
        raise ValueError("Warehouse code cannot be empty")

    if v in ("STRING", "TEST", "NULL", "NONE", "UNDEFINED", "DUMMY", "00000"):
        raise ValueError("Please provide a valid warehouse code")

    if len(v) < 2 or len(v) > 50:
        raise ValueError("Warehouse code must be between 2 and 50 characters")

    if v.isdigit():
        raise ValueError("Warehouse code cannot contain only numbers")

    if not re.fullmatch(r"[A-Z0-9_-]+", v):
        raise ValueError("Warehouse code can contain only letters, numbers, '-' and '_'")

    alnum_chars = [c for c in v if c.isalnum()]
    if len(set(alnum_chars)) < 2:
        raise ValueError("Warehouse code cannot consist of repeating characters")

    return v


def validate_warehouse_address(value: str | None, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ValueError("Warehouse address cannot be null")
        return None

    if not isinstance(value, str):
        raise ValueError("Warehouse address must be a string")

    v = value.strip()
    if not v:
        raise ValueError("Warehouse address cannot be empty")

    if v.lower() in DISALLOWED_WAREHOUSE_PLACEHOLDERS:
        raise ValueError("Please provide a valid warehouse address")

    clean_norm = re.sub(r"[^a-zA-Z0-9]", "", v.lower())
    if v.lower() in DISALLOWED_WAREHOUSE_PLACEHOLDERS or clean_norm in DISALLOWED_WAREHOUSE_PLACEHOLDERS:
        raise ValueError("Please provide a valid warehouse address")

    if len(v) < 3 or len(v) > 500:
        raise ValueError("Warehouse address must be between 3 and 500 characters")

    if v.isdigit():
        raise ValueError("Warehouse address cannot contain only numbers")

    if not re.fullmatch(r"[A-Za-z0-9\s,./#&'()\-]+", v):
        raise ValueError("Warehouse address contains invalid characters")

    alpha_chars = [c.lower() for c in v if c.isalpha()]
    if len(alpha_chars) < 3:
        raise ValueError("Warehouse address must contain meaningful address text with letters")

    if len(set(alpha_chars)) < 2:
        raise ValueError("Warehouse address cannot consist of repeating characters")

    if re.search(r"(.)\1{2,}", v.lower()):
        raise ValueError("Warehouse address cannot contain excessive repeating characters")

    # For single-token input (no spaces or delimiters, e.g. city name)
    if " " not in v and "," not in v and "/" not in v and "-" not in v:
        if not v.isalpha():
            raise ValueError("Please provide a valid complete warehouse address")
        if not any(c in "aeiou" for c in v.lower()):
            raise ValueError("Please provide a valid complete warehouse address")
        if len(v) >= 4 and len(set(alpha_chars)) < 3:
            raise ValueError("Please provide a valid complete warehouse address")

    return v


class WarehouseCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    store_id: StrictInt | None = Field(
        default=None,
        gt=0,
    )

    warehouse_name: str = Field(
        ...,
        title="Warehouse Name",
        description="Warehouse Name (e.g. Central Logistics Warehouse)",
        min_length=2,
        max_length=100,
        validation_alias=AliasChoices("warehouse_name", "name"),
    )

    code: str = Field(
        ...,
        title="Warehouse Code",
        description="Warehouse Code (unique alphanumeric identifier)",
        min_length=2,
        max_length=50,
    )

    address: str | None = Field(
        default=None,
        title="Warehouse Address",
        description="Warehouse Address",
        min_length=6,
        max_length=500,
    )

    @property
    def name(self) -> str:
        return self.warehouse_name

    @field_validator("warehouse_name")
    @classmethod
    def validate_warehouse_name_field(cls, value: str) -> str:
        return validate_warehouse_name(value, required=True)

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: str) -> str:
        return validate_warehouse_code(value, required=True)

    @field_validator("address")
    @classmethod
    def validate_address(cls, value: str | None) -> str | None:
        return validate_warehouse_address(value, required=False)


class WarehouseUpdate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    store_id: StrictInt | None = Field(
        default=None,
        gt=0,
    )

    warehouse_name: str | None = Field(
        default=None,
        title="Warehouse Name",
        description="Warehouse Name",
        min_length=2,
        max_length=100,
        validation_alias=AliasChoices("warehouse_name", "name"),
    )

    @property
    def name(self) -> str | None:
        return self.warehouse_name

    code: str | None = Field(
        default=None,
        min_length=2,
        max_length=50,
    )

    address: str | None = None

    is_active: StrictBool | None = None

    @model_validator(mode="after")
    def validate_update(self):
        if not self.model_fields_set:
            raise ValueError(
                "At least one field must be provided for update"
            )

        return self

    @field_validator("store_id")
    @classmethod
    def validate_store_id(
        cls,
        value: int | None,
    ) -> int | None:
        if value is None:
            raise ValueError("Store ID cannot be null")
        return value

    @field_validator("warehouse_name")
    @classmethod
    def validate_warehouse_name_field(cls, value: str | None) -> str | None:
        return validate_warehouse_name(value, required=True)

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: str | None) -> str | None:
        return validate_warehouse_code(value, required=True)

    @field_validator("address")
    @classmethod
    def validate_address(cls, value: str | None) -> str | None:
        return validate_warehouse_address(value, required=False)

    @field_validator("is_active")
    @classmethod
    def validate_is_active(
        cls,
        value: bool | None,
    ) -> bool | None:
        if value is None:
            raise ValueError("is_active cannot be null")
        return value


class WarehouseStatusUpdateRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )

    is_active: StrictBool = Field(..., description="Active status as boolean (true or false)")

    @field_validator("is_active")
    @classmethod
    def validate_is_active(cls, value: bool | None) -> bool:
        if value is None:
            raise ValueError("is_active cannot be null")
        return value


WarehouseStatusUpdate = WarehouseStatusUpdateRequest


class WarehouseResponse(BaseModel):
    model_config = ConfigDict(
        from_attributes=True,
    )

    id: int = Field(gt=0)
    tenant_id: int = Field(gt=0)
    store_id: int | None
    store_name: Optional[str] = None
    warehouse_name: str = Field(..., title="Warehouse Name", description="Warehouse Name")
    code: str
    address: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    @property
    def name(self) -> str:
        return self.warehouse_name


class WarehouseDashboardResponse(BaseModel):
    total_warehouses: int = Field(ge=0)
    active_warehouses: int = Field(ge=0)
    inactive_warehouses: int = Field(ge=0)
    total_products_stored: int = Field(default=0, ge=0)
    total_stock_units: QuantityDecimal = Field(default=Decimal("0.0000"))
    total_stock_value: Decimal = Field(default=Decimal("0.00"))


class WarehouseDeleteResponse(BaseModel):
    success: bool = True
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class WarehouseStockItem(BaseModel):
    product_id: int
    product_name: str
    sku: str
    category_name: Optional[str] = None
    quantity: QuantityDecimal
    cost_price: Optional[Decimal] = None
    unit_cost: Optional[Decimal] = None
    total_value: Optional[Decimal] = None
    stock_value: Optional[Decimal] = None
    selling_price: Optional[Decimal] = None
    min_stock_level: int = 0
    is_low_stock: bool = False

    @model_validator(mode="after")
    def populate_aliases(self) -> "WarehouseStockItem":
        if self.cost_price is None and self.unit_cost is not None:
            self.cost_price = self.unit_cost
        elif self.unit_cost is None and self.cost_price is not None:
            self.unit_cost = self.cost_price

        if self.total_value is None and self.stock_value is not None:
            self.total_value = self.stock_value
        elif self.stock_value is None and self.total_value is not None:
            self.stock_value = self.total_value

        return self


class WarehouseStockResponse(BaseModel):
    success: bool = True
    warehouse_id: int
    warehouse_name: str
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    total_items: int
    total_quantity: QuantityDecimal
    total_stock_value: Decimal
    data: list[WarehouseStockItem] = Field(default_factory=list)


class WarehouseTransferItem(BaseModel):
    transfer_id: int
    transfer_number: Optional[str] = None
    transfer_type: str
    source_store_id: int
    source_store_name: Optional[str] = None
    destination_store_id: int
    destination_store_name: Optional[str] = None
    status: str
    item_count: int = 0
    created_at: datetime


class WarehouseTransfersResponse(BaseModel):
    success: bool = True
    warehouse_id: int
    warehouse_name: str
    total_transfers: int
    data: list[WarehouseTransferItem] = Field(default_factory=list)
