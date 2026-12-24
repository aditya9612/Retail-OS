from datetime import date, datetime, timezone
from decimal import Decimal
import re
from typing import Any, Literal, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.schemas._decimal import QuantityDecimal
from app.utils.validators import validate_decimal_quantity_input, validate_product_uom


DISALLOWED_PO_PLACEHOLDERS = {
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
    "null value",
    "notes",
    "remarks",
    "invoice",
}

DISALLOWED_INVOICE_PLACEHOLDERS = DISALLOWED_PO_PLACEHOLDERS


def validate_po_hsn_code(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None

    if not isinstance(value, str):
        raise ValueError("HSN code must be a string")

    v = value.strip()
    if not v:
        return None

    if v.lower() in DISALLOWED_PO_PLACEHOLDERS:
        raise ValueError(f"HSN code cannot be placeholder '{value}'")

    if not v.isdigit():
        raise ValueError("HSN code must contain digits only")

    if len(v) not in (4, 6, 8):
        raise ValueError("HSN code must contain exactly 4, 6, or 8 digits")

    if len(set(v)) == 1:
        raise ValueError("HSN code cannot consist of a single repeated digit")

    return v


VALID_PO_GST_RATES = {
    Decimal("0"),
    Decimal("0.00"),
    Decimal("0.25"),
    Decimal("1.5"),
    Decimal("1.50"),
    Decimal("3"),
    Decimal("3.00"),
    Decimal("5"),
    Decimal("5.00"),
    Decimal("12"),
    Decimal("12.00"),
    Decimal("18"),
    Decimal("18.00"),
    Decimal("28"),
    Decimal("28.00"),
}


def validate_po_tax_rate(value: Optional[Any]) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        d = Decimal(str(value))
    except Exception:
        raise ValueError("Tax rate must be a valid numeric value")

    if d < Decimal("0.00"):
        raise ValueError("Tax rate cannot be negative")

    if d not in VALID_PO_GST_RATES:
        raise ValueError(
            "Tax rate must be a valid GST slab: 0, 0.25, 1.5, 3, 5, 12, 18, or 28"
        )
    return d


class PurchaseOrderItemCreate(BaseModel):
    product_id: int = Field(
        gt=0,
        description="Product ID must be positive",
    )

    quantity: Decimal = Field(
        gt=0,
        le=100000,
        description="Quantity must be greater than 0 and at most 100000",
    )

    unit_cost: Optional[Decimal] = Field(
        default=None,
        gt=0,
        le=Decimal("999999.99"),
        description="Unit cost must be greater than zero",
    )

    unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        le=Decimal("999999.99"),
        description="Unit price alias for unit_cost",
    )

    tax_rate: Optional[Decimal] = Field(
        default=Decimal("0.00"),
        ge=Decimal("0.00"),
        le=Decimal("100.00"),
        description="GST tax rate percentage (e.g. 5.0, 12.0, 18.0)",
    )

    hsn_code: Optional[str] = Field(
        default=None,
        max_length=50,
        description="Harmonized System Nomenclature code for Indian GST compliance",
    )

    unit_of_measure: Optional[str] = Field(
        default="pcs",
        max_length=20,
        description="Unit of measure (e.g. pcs, kg, box, litre)",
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

    @field_validator("unit_of_measure", mode="before")
    @classmethod
    def validate_unit_of_measure(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return validate_product_uom(value, allow_unknown=False, field_name="unit_of_measure")

    @model_validator(mode="before")
    @classmethod
    def reconcile_unit_cost(cls, data):
        if isinstance(data, dict):
            if data.get("unit_cost") is None and data.get("unit_price") is not None:
                data["unit_cost"] = data["unit_price"]
            elif data.get("unit_cost") is not None and data.get("unit_price") is None:
                data["unit_price"] = data["unit_cost"]
        return data

    @field_validator("hsn_code")
    @classmethod
    def validate_hsn_code(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_hsn_code(value)

    @field_validator("tax_rate")
    @classmethod
    def validate_tax_rate(cls, value: Optional[Decimal]) -> Optional[Decimal]:
        return validate_po_tax_rate(value)





def validate_po_notes(value: Optional[str], field_name: str = "Notes") -> Optional[str]:
    if value is None:
        return None

    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")

    v = value.strip()
    if not v:
        raise ValueError(f"{field_name} cannot be empty or whitespace")

    if v.lower() in DISALLOWED_PO_PLACEHOLDERS:
        raise ValueError(f"Please provide a valid {field_name.lower()}")

    if len(v) < 2 or len(v) > 500:
        raise ValueError(f"{field_name} must be between 2 and 500 characters")

    if v.isdigit():
        raise ValueError(f"{field_name} cannot contain only numbers")

    if not re.search(r"[A-Za-z]", v):
        raise ValueError(f"{field_name} must contain at least one alphabetic character")

    alpha_chars = [c.lower() for c in v if c.isalpha()]
    if len(set(alpha_chars)) < 2:
        raise ValueError(f"{field_name} cannot consist of repeating characters")

    if not re.fullmatch(r"[A-Za-z0-9\s,./#&'()\-:;!?]+", v):
        raise ValueError(f"{field_name} contains invalid characters")

    return v


def validate_po_invoice(value: Optional[str], field_name: str = "Invoice ID") -> Optional[str]:
    if value is None:
        return None

    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")

    v = value.strip()
    if not v:
        raise ValueError(f"{field_name} cannot be empty or whitespace")

    if v.lower() in DISALLOWED_PO_PLACEHOLDERS:
        raise ValueError(f"Please provide a valid {field_name.lower()}")

    if len(v) < 2 or len(v) > 100:
        raise ValueError(f"{field_name} must be between 2 and 100 characters")

    alnum_chars = [c.lower() for c in v if c.isalnum()]
    if alnum_chars and len(set(alnum_chars)) < 2:
        raise ValueError(f"{field_name} cannot consist of repeating characters")

    if not any(c.isalnum() for c in v):
        raise ValueError(f"{field_name} must contain alphanumeric characters")

    if not re.fullmatch(r"[A-Za-z0-9/_\-\.]+", v):
        raise ValueError(f"{field_name} can contain only letters, numbers, '-', '_', '/', and '.'")

    return v


def validate_po_delivery_date(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    now_date = datetime.now(timezone.utc).date() if value.tzinfo else datetime.now().date()
    if value.date() < now_date:
        raise ValueError("Expected delivery date cannot be in the past")
    return value


def _clean_str_field(val: object) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in DISALLOWED_PO_PLACEHOLDERS:
        return None
    return s


def _reconcile_aliases(
    data: dict,
    primary_key: str,
    alias_key: str,
) -> None:
    has_primary = primary_key in data
    has_alias = alias_key in data

    if not has_primary and not has_alias:
        return

    raw_primary = data.get(primary_key)
    raw_alias = data.get(alias_key)

    clean_primary = _clean_str_field(raw_primary)
    clean_alias = _clean_str_field(raw_alias)

    if clean_primary is not None and clean_alias is not None:
        if clean_primary != clean_alias:
            raise ValueError(
                f"{primary_key} and {alias_key} cannot have conflicting values"
            )
        resolved = clean_primary
    elif clean_primary is not None:
        resolved = clean_primary
    elif clean_alias is not None:
        resolved = clean_alias
    else:
        resolved = None

    data[primary_key] = resolved
    data[alias_key] = resolved


class PurchaseOrderCreate(BaseModel):
    supplier_id: int = Field(
        gt=0,
        description="Supplier ID must be positive",
    )

    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Store ID destination (optional if warehouse_id provided)",
    )

    warehouse_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Warehouse ID destination (optional if store_id provided)",
    )

    invoice_number: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Invoice or Delivery Challan number",
    )

    notes: Optional[str] = Field(
        default=None,
        max_length=1000,
        description="Notes for the purchase order",
    )

    expected_delivery_date: Optional[datetime] = Field(
        default=None,
        description="Expected delivery date",
    )

    discount_amount: Optional[Decimal] = Field(
        default=Decimal("0.00"),
        ge=Decimal("0.00"),
        description="Discount amount applied to purchase order",
    )

    shipping_charges: Optional[Decimal] = Field(
        default=Decimal("0.00"),
        ge=Decimal("0.00"),
        description="Shipping / Freight charges applied to purchase order",
    )

    items: list[PurchaseOrderItemCreate] = Field(..., min_length=1, max_length=500, description="List of purchase order items (1 to 500)")

    @field_validator("invoice_number")
    @classmethod
    def validate_invoice_number(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_invoice(value, "Invoice number")

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_notes(value, "Notes")

    @field_validator("expected_delivery_date")
    @classmethod
    def validate_delivery_date(cls, value: Optional[datetime]) -> Optional[datetime]:
        return validate_po_delivery_date(value)

    @field_validator("items")
    @classmethod
    def validate_items(cls, value):
        if not value:
            raise ValueError(
                "Purchase order must contain at least one item"
            )
        return value

    @model_validator(mode="after")
    def validate_discount_not_exceed_subtotal(self):
        if self.discount_amount is not None and self.discount_amount > Decimal("0.00") and self.items:
            if all((it.unit_cost is not None or it.unit_price is not None) for it in self.items):
                computed_subtotal = sum(
                    Decimal(str(it.quantity)) * (it.unit_cost if it.unit_cost is not None else it.unit_price)
                    for it in self.items
                )
                if self.discount_amount > computed_subtotal:
                    raise ValueError(
                        f"Discount amount ({self.discount_amount}) cannot exceed items subtotal ({computed_subtotal})"
                    )
        return self



class PurchaseOrderUpdate(BaseModel):
    supplier_id: Optional[int] = Field(
        default=None,
        gt=0,
    )

    store_id: Optional[int] = Field(
        default=None,
        gt=0,
    )

    warehouse_id: Optional[int] = Field(
        default=None,
        gt=0,
    )

    invoice_number: Optional[str] = Field(
        default=None,
        max_length=100,
    )

    notes: Optional[str] = Field(
        default=None,
        max_length=1000,
    )

    expected_delivery_date: Optional[datetime] = None

    discount_amount: Optional[Decimal] = Field(
        default=None,
        ge=Decimal("0.00"),
    )

    shipping_charges: Optional[Decimal] = Field(
        default=None,
        ge=Decimal("0.00"),
    )

    items: Optional[list[PurchaseOrderItemCreate]] = Field(
        default=None,
        description="Optional updated list of items (allowed for draft purchase orders)",
    )

    status: Optional[Literal["draft"]] = Field(
        default=None,
        description=(
            "Optional target status ('draft' only, to reopen an unreceived approved PO for editing). "
            "Use PATCH /status, POST /approve, POST /receive, or POST /cancel for workflow transitions."
        ),
    )

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, value: Any) -> str:
        if value is None or not isinstance(value, str):
            raise ValueError("Status must be 'draft'")

        cleaned = value.strip().lower()
        if not cleaned or cleaned in DISALLOWED_PO_PLACEHOLDERS:
            raise ValueError(
                "Status cannot be empty or a placeholder value; only 'draft' is allowed here"
            )

        if cleaned == "approved":
            raise ValueError(
                "Duplicate status transition blocked: use PATCH /purchase-orders/{id}/status or POST /purchase-orders/{id}/approve to approve a purchase order"
            )
        if cleaned in ("partially_received", "received"):
            raise ValueError(
                "Duplicate status transition blocked: use POST /purchase-orders/{id}/receive to receive inventory and update status"
            )
        if cleaned == "cancelled":
            raise ValueError(
                "Duplicate status transition blocked: use PATCH /purchase-orders/{id}/status or POST /purchase-orders/{id}/cancel to cancel a purchase order with a reason"
            )
        if cleaned != "draft":
            raise ValueError(
                "Status must be 'draft'. Use /status, /approve, /receive, or /cancel for other transitions"
            )

        return cleaned

    @field_validator("invoice_number")
    @classmethod
    def validate_invoice_number(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_invoice(value, "Invoice number")

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_notes(value, "Notes")

    @field_validator("expected_delivery_date")
    @classmethod
    def validate_delivery_date(cls, value: Optional[datetime]) -> Optional[datetime]:
        return validate_po_delivery_date(value)



    @model_validator(mode="after")
    def validate_discount_not_exceed_subtotal(self):
        if self.discount_amount is not None and self.discount_amount > Decimal("0.00") and self.items:
            if all((it.unit_cost is not None or it.unit_price is not None) for it in self.items):
                computed_subtotal = sum(
                    Decimal(str(it.quantity)) * (it.unit_cost if it.unit_cost is not None else it.unit_price)
                    for it in self.items
                )
                if self.discount_amount > computed_subtotal:
                    raise ValueError(
                        f"Discount amount ({self.discount_amount}) cannot exceed items subtotal ({computed_subtotal})"
                    )
        return self



def validate_po_receive_batch_number(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None

    if not isinstance(value, str):
        raise ValueError("Batch number must be a string")

    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Batch number cannot be empty or whitespace")

    lower = cleaned.lower()
    forbidden = DISALLOWED_PO_PLACEHOLDERS | {"abc", "temp", "batch", "default"}
    norm = re.sub(r"[-_\s/.]", "", lower)
    if lower in forbidden or norm in forbidden:
        raise ValueError(f"Batch number contains an invalid placeholder value: '{cleaned}'")

    if len(cleaned) < 2 or len(cleaned) > 100:
        raise ValueError("Batch number must be between 2 and 100 characters")

    if cleaned.isdigit():
        raise ValueError(
            "Batch number cannot contain only numbers (use an alphanumeric code like LOT-2026-01 or BATCH-001)"
        )

    if not re.search(r"[A-Za-z]", cleaned):
        raise ValueError("Batch number must contain at least one alphabetic character")

    if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9\-_/.]*$", cleaned):
        raise ValueError("Batch number contains invalid special characters")

    alnum_only = re.sub(r"[^a-zA-Z0-9]", "", cleaned)
    if alnum_only and len(set(alnum_only.lower())) == 1 and len(alnum_only) > 1:
        raise ValueError("Batch number cannot consist of repeating characters")

    if alnum_only in {"123", "1234", "12345", "123456", "1234567", "12345678", "987654321", "012345"}:
        raise ValueError("Batch number cannot be a sequential dummy value")

    return cleaned


def validate_po_receive_expiry_date(value: Optional[date]) -> Optional[date]:
    if value is None:
        return None
    if value <= date.today():
        raise ValueError("Expiry date cannot be in the past or today (must be a future date)")
    return value


class PurchaseOrderReceiveItem(BaseModel):
    product_id: int = Field(gt=0, description="Product ID being received")
    quantity: Decimal = Field(gt=0, le=100000, description="Quantity being received")
    batch_number: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Optional batch number for this received item",
    )
    expiry_date: Optional[date] = Field(
        default=None,
        description="Optional expiry date (YYYY-MM-DD) for this received item",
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

    @field_validator("batch_number")
    @classmethod
    def validate_batch_number(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_receive_batch_number(value)

    @field_validator("expiry_date")
    @classmethod
    def validate_expiry_date(cls, value: Optional[date]) -> Optional[date]:
        return validate_po_receive_expiry_date(value)


class PurchaseOrderReceive(BaseModel):
    invoice_number: Optional[str] = Field(
        default=None,
        max_length=100,
    )
    notes: Optional[str] = Field(
        default=None,
        max_length=500,
    )
    items: Optional[list[PurchaseOrderReceiveItem]] = Field(
        default=None,
        description="Optional item-level receive details (with batch_number and expiry_date per item)",
    )

    @field_validator("invoice_number")
    @classmethod
    def validate_invoice_number(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_invoice(value, "Invoice number")

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, value: Optional[str]) -> Optional[str]:
        return validate_po_notes(value, "Notes")

    @model_validator(mode="after")
    def validate_items_integrity(self):
        if self.items is not None:
            if len(self.items) == 0:
                raise ValueError(
                    "Items list cannot be empty; omit items to receive all remaining quantities"
                )
            seen_ids: set[int] = set()
            for item in self.items:
                if item.product_id in seen_ids:
                    raise ValueError(
                        f"Duplicate product_id {item.product_id} in receive items"
                    )
                seen_ids.add(item.product_id)
        return self


def validate_po_cancellation_reason(value: Optional[str]) -> str:
    if value is None or not isinstance(value, str):
        raise ValueError("Cancellation reason is required when status is 'cancelled'")

    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Cancellation reason cannot be empty or whitespace")

    if len(cleaned) < 3 or len(cleaned) > 500:
        raise ValueError("Cancellation reason must be between 3 and 500 characters")

    if cleaned.lower() in DISALLOWED_PO_PLACEHOLDERS:
        raise ValueError(f"Cancellation reason cannot be placeholder '{cleaned}'")

    return cleaned


class PurchaseOrderStatusUpdate(BaseModel):
    status: Literal["draft", "approved", "cancelled"] = Field(
        ...,
        description=(
            "Target lifecycle status: 'approved' (approve draft), 'cancelled' (cancel draft/approved), "
            "or 'draft' (reopen unreceived approved PO for editing). "
            "Use POST /receive for 'partially_received' or 'received'."
        ),
    )
    notes: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Optional approval notes (used when transitioning status to 'approved')",
    )
    reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Mandatory cancellation reason (required when status is 'cancelled', 3–500 characters)",
    )

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, value: Any) -> str:
        if value is None or not isinstance(value, str):
            raise ValueError("Status must be 'draft', 'approved', or 'cancelled'")

        cleaned = value.strip().lower()
        if not cleaned or cleaned in DISALLOWED_PO_PLACEHOLDERS:
            raise ValueError(
                "Status cannot be empty or a placeholder value; choose 'draft', 'approved', or 'cancelled'"
            )

        if cleaned in ("partially_received", "received"):
            raise ValueError(
                "Duplicate status transition blocked: use POST /purchase-orders/{id}/receive to receive inventory and update status"
            )
        if cleaned not in ("draft", "approved", "cancelled"):
            raise ValueError(
                "Status must be 'draft', 'approved', or 'cancelled'. Use /receive for stock receipt transitions"
            )

        return cleaned

    @model_validator(mode="after")
    def validate_action_fields(self):
        if self.notes is not None:
            cleaned_notes = self.notes.strip()
            self.notes = cleaned_notes if cleaned_notes else None

        if self.status == "cancelled":
            self.reason = validate_po_cancellation_reason(self.reason)
        elif self.reason is not None:
            cleaned_reason = self.reason.strip()
            self.reason = cleaned_reason if cleaned_reason else None

        return self


class PurchaseOrderApproveRequest(BaseModel):
    notes: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Approval notes or vendor dispatch authorization comments",
    )


class PurchaseOrderCancelRequest(BaseModel):
    reason: str = Field(
        min_length=3,
        max_length=500,
        description="Mandatory reason for cancelling the purchase order",
    )

    @field_validator("reason", mode="before")
    @classmethod
    def validate_reason(cls, value: Any) -> str:
        return validate_po_cancellation_reason(value)


class PurchaseOrderItemBatchResponse(BaseModel):
    batch_number: str
    expiry_date: Optional[date] = None
    quantity: QuantityDecimal


class PurchaseOrderItemResponse(BaseModel):
    id: int
    purchase_order_id: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("purchase_order_id", "po_id"),
        description="Purchase Order ID",
    )
    product_id: int
    product_name: Optional[str] = None
    product_sku: Optional[str] = None
    quantity: QuantityDecimal
    unit_cost: Decimal = Field(
        default=Decimal("0.00"),
        validation_alias=AliasChoices("unit_cost", "unit_price"),
        description="Unit purchase cost",
    )
    total_cost: Decimal = Field(
        default=Decimal("0.00"),
        validation_alias=AliasChoices("total_cost", "total"),
        description="Total line cost",
    )
    tax_rate: Decimal = Decimal("0.00")
    tax_amount: Decimal = Decimal("0.00")
    hsn_code: Optional[str] = None
    unit_of_measure: Optional[str] = "pcs"
    received_quantity: QuantityDecimal = Decimal("0")
    remaining_quantity: QuantityDecimal = Decimal("0")
    batch_number: Optional[str] = None
    expiry_date: Optional[date] = None
    received_batches: list[PurchaseOrderItemBatchResponse] = Field(default_factory=list)

    @model_validator(mode="after")
    def sync_aliases(self):
        if self.quantity is not None and self.received_quantity is not None:
            qty_dec = Decimal(str(self.quantity))
            rec_dec = Decimal(str(self.received_quantity))
            self.remaining_quantity = max(Decimal("0"), qty_dec - rec_dec)
        return self

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PurchaseOrderResponse(BaseModel):
    id: int
    tenant_id: int
    supplier_id: int
    supplier_name: Optional[str] = None
    supplier_email: Optional[str] = None
    supplier_phone: Optional[str] = None
    supplier_gstin: Optional[str] = None
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    warehouse_id: Optional[int] = None
    warehouse_name: Optional[str] = None
    order_number: str
    po_number: Optional[str] = None
    invoice_number: Optional[str] = None
    status: str
    subtotal: Decimal = Decimal("0.00")
    tax_amount: Decimal = Decimal("0.00")
    discount_amount: Decimal = Decimal("0.00")
    shipping_charges: Decimal = Decimal("0.00")
    total_amount: Decimal = Decimal("0.00")
    notes: Optional[str] = None
    expected_delivery_date: Optional[datetime] = None
    created_by_id: Optional[int] = None
    created_by_name: Optional[str] = None
    approved_by_id: Optional[int] = None
    approved_by_name: Optional[str] = None
    approved_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    cancellation_reason: Optional[str] = None
    total_quantity: QuantityDecimal = Decimal("0")
    total_received_quantity: QuantityDecimal = Decimal("0")
    remaining_quantity: QuantityDecimal = Decimal("0")
    created_at: datetime
    updated_at: Optional[datetime] = None

    items: list[PurchaseOrderItemResponse] = []

    @model_validator(mode="after")
    def sync_aliases(self):
        if self.order_number and not self.po_number:
            self.po_number = self.order_number
        if self.invoice_number and self.invoice_number.strip().lower() in DISALLOWED_PO_PLACEHOLDERS:
            self.invoice_number = None
        if self.items:
            self.total_quantity = sum((Decimal(str(it.quantity or 0)) for it in self.items), Decimal("0"))
            self.total_received_quantity = sum((Decimal(str(it.received_quantity or 0)) for it in self.items), Decimal("0"))
            self.remaining_quantity = max(Decimal("0"), self.total_quantity - self.total_received_quantity)
        return self

    model_config = ConfigDict(from_attributes=True)


class PurchaseOrderCounts(BaseModel):
    """Purchase order status summary counts for list view display."""

    total: int = 0
    draft: int = 0
    approved: int = 0
    partially_received: int = 0
    received: int = 0
    cancelled: int = 0


class PurchaseOrderStatsResponse(BaseModel):
    total_orders: int
    draft_orders: int
    approved_orders: int
    partially_received_orders: int
    received_orders: int
    cancelled_orders: int
    total_order_value: Decimal
    total_received_value: Decimal
    expected_deliveries_this_week: int


class PurchaseOrderDeleteData(BaseModel):
    id: int
    order_number: str


class PurchaseOrderDeleteResponse(BaseModel):
    success: bool = True
    message: str = "Purchase order deleted successfully"
    data: PurchaseOrderDeleteData
