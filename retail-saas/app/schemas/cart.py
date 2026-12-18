
import re
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

CART_BARCODE_PATTERN = re.compile(r"^[0-9]{8,50}$")

from app.schemas._decimal import QuantityDecimal
from app.utils.validators import validate_decimal_quantity_input


VALID_DISCOUNT_TYPES = {
    "percentage",
    "fixed",
    "coupon",
    "store_wide",
}


class CartItemCreate(BaseModel):
    cart_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional cart identifier to target a specific cart",
    )
    product_id: int = Field(gt=0)
    variant_id: Optional[int] = Field(default=None, gt=0)
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
    )
    supervisor_override_token: Optional[str] = Field(
        default=None,
        min_length=20,
        max_length=512,
        description="Single-use supervisor approval token for price override",
    )
    discount: Decimal = Field(
        default=Decimal("0.00"),
        ge=0,
        max_digits=12,
        decimal_places=2,
    )
    store_id: Optional[int] = Field(default=None, gt=0)
    same_state: bool = Field(
        default=True,
        description="Whether transaction is within the same state",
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

    @field_validator("unit_price")
    @classmethod
    def validate_unit_price(cls, value: Optional[Decimal]) -> Optional[Decimal]:
        if value is not None and value <= 0:
            raise ValueError("Unit price must be greater than zero")
        return value

    @field_validator("discount")
    @classmethod
    def validate_discount(cls, value: Decimal) -> Decimal:
        if value < 0:
            raise ValueError("Discount cannot be negative")
        return value


class CartScanRequest(BaseModel):
    cart_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional cart identifier to target a specific cart",
    )
    barcode: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Numeric barcode of the product or variant",
    )
    sku: Optional[str] = Field(
        default=None,
        max_length=100,
        description="SKU code of the product or variant",
    )
    quantity: Decimal = Field(
        default=Decimal("1.000"),
        gt=0,
        max_digits=12,
        decimal_places=3,
    )
    unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
    )
    supervisor_override_token: Optional[str] = Field(
        default=None,
        min_length=20,
        max_length=512,
        description="Single-use supervisor approval token for price override",
    )
    discount: Decimal = Field(
        default=Decimal("0.00"),
        ge=0,
        max_digits=12,
        decimal_places=2,
    )
    store_id: Optional[int] = Field(default=None, gt=0)
    same_state: Optional[bool] = Field(default=None)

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

    @field_validator("barcode")
    @classmethod
    def validate_barcode(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        if not CART_BARCODE_PATTERN.fullmatch(value):
            raise ValueError(
                "Barcode must contain 8 to 50 digits only; use the 'sku' field for SKU codes"
            )
        return value

    @field_validator("sku")
    @classmethod
    def validate_sku(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip().upper()
        if not value:
            return None
        if len(value) < 2:
            raise ValueError("SKU must be at least 2 characters")
        return value

    @model_validator(mode="after")
    def validate_scan_identifier(self) -> "CartScanRequest":
        if not self.barcode and not self.sku:
            raise ValueError("Either barcode or sku must be provided")
        return self


class CartItemUpdate(BaseModel):
    product_id: int = Field(gt=0)
    variant_id: Optional[int] = Field(default=None, gt=0)
    quantity: Optional[Decimal] = Field(
        default=None,
        ge=0,
        max_digits=12,
        decimal_places=3,
    )
    unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
    )
    supervisor_override_token: Optional[str] = Field(
        default=None,
        min_length=20,
        max_length=512,
        description="Single-use supervisor approval token for price override",
    )
    discount: Optional[Decimal] = Field(
        default=None,
        ge=0,
        max_digits=12,
        decimal_places=2,
    )
    store_id: Optional[int] = Field(default=None, gt=0)
    same_state: Optional[bool] = Field(
        default=None,
        description="Whether transaction is within the same state",
    )

    @field_validator("quantity", mode="before")
    @classmethod
    def validate_quantity(cls, value: Any) -> Optional[Decimal]:
        if value is None:
            return None
        return validate_decimal_quantity_input(
            value,
            field_name="Quantity",
            allow_zero=True,
            max_decimal_places=3,
            max_value=Decimal("100000"),
        )

    @field_validator("unit_price")
    @classmethod
    def validate_unit_price(cls, value: Optional[Decimal]) -> Optional[Decimal]:
        if value is not None and value <= 0:
            raise ValueError("Unit price must be greater than zero")
        return value

    @field_validator("discount")
    @classmethod
    def validate_discount(cls, value: Optional[Decimal]) -> Optional[Decimal]:
        if value is not None and value < 0:
            raise ValueError("Discount cannot be negative")
        return value


class CartItemRemove(BaseModel):
    cart_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Cart identifier to target a specific cart",
    )
    product_id: int = Field(gt=0)


class CartItemResponse(BaseModel):
    cart_item_id: Optional[int] = 0
    cart_id: Optional[int] = None
    product_id: int
    variant_id: Optional[int] = None
    variant_name: Optional[str] = None
    product_name: str
    sku: str = ""
    barcode: Optional[str] = None
    hsn_code: Optional[str] = None
    unit: str = "pcs"
    quantity: QuantityDecimal
    unit_price: Decimal
    discount: Decimal
    gst_rate: Decimal
    gst_amount: Decimal
    cgst_amount: Decimal
    sgst_amount: Decimal
    igst_amount: Decimal
    total_amount: Decimal


class CartDiscountApply(BaseModel):
    cart_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Cart identifier to target a specific cart",
    )
    discount_type: str
    value: Decimal = Field(
        ge=0,
        max_digits=12,
        decimal_places=2,
    )
    coupon_code: Optional[str] = Field(default=None, max_length=100)

    @field_validator("discount_type")
    @classmethod
    def validate_discount_type(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in VALID_DISCOUNT_TYPES:
            raise ValueError(
                "Discount type must be one of: percentage, fixed, coupon, store_wide"
            )
        return value

    @field_validator("value")
    @classmethod
    def validate_discount_value(cls, value: Decimal) -> Decimal:
        if value < 0:
            raise ValueError("Discount value cannot be negative")
        return value

    @field_validator("coupon_code", mode="before")
    @classmethod
    def normalize_coupon_code(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class CartSummaryResponse(BaseModel):
    cart_id: Optional[int] = None
    store_id: int
    customer_id: Optional[int]
    items: list[CartItemResponse]
    subtotal: Decimal
    discount_amount: Decimal
    gst_amount: Decimal
    cgst_amount: Decimal
    sgst_amount: Decimal
    igst_amount: Decimal
    grand_total: Decimal
    same_state: bool
    coupon_code: Optional[str] = None
    # Bill information fields for POS Current Order form
    store_name: Optional[str] = None
    store_address: Optional[str] = None
    store_phone: Optional[str] = None
    store_gstin: Optional[str] = None
    store_state: Optional[str] = None
    store_upi_id: Optional[str] = None
    store_upi_payee_name: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_email: Optional[str] = None
    customer_gstin: Optional[str] = None
    customer_address: Optional[str] = None
    payment_method: str = "cash"
    place_of_supply: Optional[str] = None
    bill_date: Optional[str] = None
    notes: Optional[str] = None
    total_items: int = 0
    total_quantity: Decimal = Decimal("0.000")
    pending_order_id: Optional[int] = None
    pending_order_number: Optional[str] = None
    payment_id: Optional[int] = None


class CartBillInfoUpdate(BaseModel):
    store_id: Optional[int] = Field(default=None, gt=0)
    customer_id: Optional[int] = Field(default=None, gt=0)
    customer_name: Optional[str] = Field(default=None, max_length=150)
    customer_phone: Optional[str] = Field(default=None, max_length=20)
    customer_email: Optional[str] = Field(default=None, max_length=255)
    customer_gstin: Optional[str] = Field(default=None, max_length=20)
    customer_address: Optional[str] = Field(default=None, max_length=500)
    payment_method: Optional[str] = Field(default=None, max_length=30)
    same_state: Optional[bool] = None
    place_of_supply: Optional[str] = Field(default=None, max_length=100)
    bill_date: Optional[str] = Field(default=None, max_length=20)
    notes: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("payment_method", mode="before")
    @classmethod
    def normalize_payment_method(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = str(value).strip().lower()
        if not cleaned:
            return None
        allowed = {"cash", "upi", "card", "credit", "wallet", "qr", "split"}
        if cleaned not in allowed:
            raise ValueError(f"Unsupported payment method '{cleaned}'")
        return cleaned


class CartCustomerSetRequest(BaseModel):
    cart_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Cart identifier to target a specific cart",
    )
    customer_id: Optional[int] = Field(default=None, gt=0)
    phone: Optional[str] = Field(
        default=None,
        min_length=10,
        max_length=15,
        pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$",
    )


class CartCustomerResponse(BaseModel):
    customer_id: Optional[int] = None
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    loyalty_points: Optional[Decimal] = None
    credit_balance: Optional[Decimal] = None
    cart: CartSummaryResponse


class CartStockValidationItem(BaseModel):
    product_id: int
    product_name: str
    sku: str
    requested_quantity: QuantityDecimal
    available_quantity: QuantityDecimal
    is_sufficient: bool


class CartStockValidationResponse(BaseModel):
    cart_id: Optional[int] = None
    store_id: int
    is_valid: bool
    items: list[CartStockValidationItem]
    insufficient_items_count: int


class CartItemListResponse(BaseModel):
    cart_id: int
    store_id: int
    total_items: int
    items: list[CartItemResponse]
