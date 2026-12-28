
import re
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.schemas._decimal import QuantityDecimal
from app.schemas.payment import validate_transaction_id
from app.utils.validators import validate_decimal_quantity_input

VALID_REFUND_METHODS = ["cash", "upi", "store_credit"]
VALID_PAYMENT_MODES = [
    "cash",
    "upi",
    "card",
    "credit_card",
    "debit_card",
    "wallet",
    "qr",
    "credit",
    "khata",
    "customer_credit",
]

DISALLOWED_REFUND_PLACEHOLDERS = {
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
}


class InvoiceThermalMode(str, Enum):
    preview = "preview"
    view = "view"
    pdf = "pdf"
    escpos = "escpos"
    json = "json"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            for member in cls:
                if member.value.lower() == value.lower():
                    return member
        return None


class RefundThermalMode(str, Enum):
    preview = "preview"
    view = "view"
    download = "download"
    pdf = "pdf"
    html = "html"
    json = "json"
    text = "text"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            for member in cls:
                if member.value.lower() == value.lower():
                    return member
        return None


class CreditNoteThermalMode(str, Enum):
    preview = "preview"
    view = "view"
    download = "download"
    pdf = "pdf"
    html = "html"
    json = "json"
    text = "text"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            for member in cls:
                if member.value.lower() == value.lower():
                    return member
        return None


class RefundReceiptPdfMode(str, Enum):
    download = "download"
    preview = "preview"
    view = "view"

    @classmethod
    def _missing_(cls, value):
        if isinstance(value, str):
            for member in cls:
                if member.value.lower() == value.lower():
                    return member
        return None


class InvoiceThermalResponse(BaseModel):
    success: bool = True
    message: str = "Invoice thermal receipt generated successfully"
    invoice_id: int
    invoice_number: str
    store_name: str
    grand_total: Decimal
    is_reprint: bool = False
    printer_type: str = "generic"
    paper_width_mm: int = 80
    text_payload: str
    html: str
    escpos_base64: Optional[str] = None
    escpos_hex: Optional[str] = None
    raster_escpos_base64: Optional[str] = None


class InvoiceReprintRequest(BaseModel):
    printer_type: str = Field(default="generic", min_length=1, max_length=50)
    mode: Optional[InvoiceThermalMode] = Field(
        default=None,
        description="Optional thermal output mode: preview, view, pdf, escpos, json",
    )
    paper_width: Optional[Literal["80mm", "58mm"]] = Field(
        default=None,
        description="Optional thermal roll width ('80mm' for Epson TM-T82X / TVS, '58mm' for compact printers)",
    )
    open_cash_drawer: bool = Field(
        default=False,
        description="Whether to prepend standard ESC/POS cash drawer kick pulse",
    )


    @field_validator("printer_type", mode="before")
    @classmethod
    def validate_printer_type(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("printer_type must be a string")
        value = value.strip().lower()
        if value not in {"generic", "epson", "tvs"}:
            raise ValueError(
                "printer_type must be one of: generic, epson, tvs"
            )
        return value


class InvoiceVoidRequest(BaseModel):
    reason: Optional[str] = Field(
        default="Customer cancelled at counter",
        min_length=3,
        max_length=500,
        description="Reason for voiding the invoice",
    )


class InvoicePdfStatusResponse(BaseModel):
    invoice_id: int
    invoice_number: str
    status: str
    pdf_url: Optional[str] = None


def _validate_meaningful_billing_text(
    v,
    field_name: str = "Reason",
    min_length: int = 3,
    max_length: int = 500,
    empty_as_none: bool = False,
    strict_whitespace: bool = False,
) -> Optional[str]:
    """Validate optional billing reason/notes text against empty, whitespace, placeholder, symbol spam, and gibberish inputs."""
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError(f"{field_name} must be a string")

    if strict_whitespace:
        if not v.strip():
            raise ValueError(f"{field_name} cannot be empty or whitespace")
        if v != v.strip():
            raise ValueError(f"{field_name} cannot start or end with whitespace")
        if re.search(r"\s{2,}", v) or any(ch in "\t\r\n" for ch in v):
            raise ValueError(f"{field_name} cannot contain consecutive or control whitespace")
    else:
        v = v.strip()
        if not v:
            if empty_as_none:
                return None
            raise ValueError(f"{field_name} cannot be empty or whitespace")

    if len(v) < min_length or len(v) > max_length:
        raise ValueError(f"{field_name} must be between {min_length} and {max_length} characters")

    clean_norm = re.sub(r"[^a-zA-Z]", "", v.lower())
    extra_placeholders = DISALLOWED_REFUND_PLACEHOLDERS | {"notes", "note", "reason", "invalid", "fake"}
    if v.lower() in extra_placeholders or clean_norm in extra_placeholders:
        raise ValueError(f"Please provide a valid {field_name.lower()}")

    if v.isdigit():
        raise ValueError(f"{field_name} cannot contain only numbers")

    alpha_chars = [c.lower() for c in v if c.isalpha()]
    if len(alpha_chars) < 3:
        raise ValueError(f"{field_name} must contain at least 3 alphabetic letters")

    if len(set(alpha_chars)) < 2:
        raise ValueError(f"{field_name} cannot consist of repetitive characters")

    if re.search(r"[-+*/=_./\\|@#$%^&*!~`?;:]{2,}", v):
        raise ValueError(f"{field_name} cannot contain consecutive special characters")

    if not re.fullmatch(r"[A-Za-z0-9\s,./#&'()\-:!?%₹]+", v):
        raise ValueError(f"{field_name} contains invalid special characters")

    for word in v.split():
        if len(word) > 25:
            raise ValueError(f"{field_name} cannot contain excessively long unbroken words or random gibberish")

    for token in re.findall(r"[A-Za-z]+", v):
        tok_low = token.lower()
        if (len(tok_low) >= 6 and not any(ch in "aeiouy" for ch in tok_low)) or re.search(
            r"[bcdfghjklmnpqrstvwxz]{6,}", tok_low
        ):
            raise ValueError(f"{field_name} contains unrecognizable random characters")

    return v


def validate_credit_note_notes(v: Any) -> Optional[str]:
    """Validate optional Credit Note notes: allows English + Marathi/Devanagari Unicode and ordinary punctuation, rejects control/placeholder/numeric/symbol-only inputs."""
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("Notes must be a string")

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
        raise ValueError("Notes cannot contain control characters")

    v = v.strip()
    if not v:
        raise ValueError("Notes cannot be empty or whitespace")

    if len(v) < 3 or len(v) > 500:
        raise ValueError("Notes must be between 3 and 500 characters")

    clean_norm = re.sub(r"[^a-zA-Z]", "", v.lower())
    extra_placeholders = DISALLOWED_REFUND_PLACEHOLDERS | {"notes", "note", "reason", "invalid", "fake"}
    if v.lower() in extra_placeholders or (clean_norm and clean_norm in extra_placeholders):
        raise ValueError("Please provide a valid notes")

    if v.isdigit():
        raise ValueError("Notes cannot contain only numbers")

    if not re.fullmatch(r"[A-Za-z0-9\u0900-\u097F\s,./#&'()\-:!?%₹]+", v):
        raise ValueError("Notes contains invalid special characters")

    if re.search(r"[-+*/=_./\\|@#$%^&*!~`?;:]{2,}", v):
        raise ValueError("Notes cannot contain consecutive special characters")

    meaningful_letters = [
        ch.lower()
        for ch in v
        if ("A" <= ch <= "Z")
        or ("a" <= ch <= "z")
        or ("\u0904" <= ch <= "\u0939")
        or ("\u0958" <= ch <= "\u0961")
        or ("\u0972" <= ch <= "\u097F")
    ]
    if len(meaningful_letters) < 3:
        raise ValueError("Notes must contain at least 3 alphabetic letters")

    if len(set(meaningful_letters)) < 2:
        raise ValueError("Notes cannot consist of repetitive characters")

    for token in re.findall(r"[A-Za-z]+", v):
        tok_low = token.lower()
        if (len(tok_low) >= 6 and not any(ch in "aeiouy" for ch in tok_low)) or re.search(
            r"[bcdfghjklmnpqrstvwxz]{6,}", tok_low
        ):
            raise ValueError("Notes contains unrecognizable random characters")

    return v


class RefundCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_id: int = Field(gt=0, description="Invoice ID must be positive")
    refund_amount: Decimal = Field(
        gt=0,
        le=Decimal("999999.99"),
        description="Refund amount must be greater than 0",
    )
    refund_method: str = Field(description="Must be cash, upi or store_credit")
    reason: Optional[str] = Field(default=None, min_length=3, max_length=500)
    customer_consent: bool = Field(
        default=False,
        description="Customer consent confirmation for Store Credit or alternative refund method",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Optional idempotency key to prevent duplicate refund requests",
    )
    transaction_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional original Payment ID against which this refund is issued",
    )
    shift_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional active POS Shift ID for cash refund drawer attribution",
    )

    @field_validator("refund_method")
    @classmethod
    def validate_refund_method(cls, v: str) -> str:
        if v not in VALID_REFUND_METHODS:
            raise ValueError(
                f"refund_method must be one of {VALID_REFUND_METHODS}"
            )
        return v

    @field_validator("idempotency_key", mode="before")
    @classmethod
    def validate_idempotency_key(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("idempotency_key must be a string")
        cleaned = value.strip()
        if not cleaned or cleaned.lower() in {"string", "null", "none", "undefined"} or any(c.isspace() for c in cleaned):
            raise ValueError("idempotency_key must be a non-empty token without spaces")
        return cleaned

    @field_validator("reason", mode="before")
    @classmethod
    def validate_reason(cls, v):
        return _validate_meaningful_billing_text(
            v,
            field_name="Reason",
            min_length=3,
            max_length=500,
            empty_as_none=True,
        )


class RefundRejectRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500, description="Reason for rejecting the refund request")


class RefundTransferConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refund_reference: str = Field(
        min_length=6,
        max_length=100,
        description="Bank UTR / UPI payout transaction reference confirming settlement",
    )
    gateway_provider: Optional[str] = Field(
        default="manual_utr",
        max_length=50,
        description="Transfer settlement channel or provider (default 'manual_utr')",
    )
    settled_at: Optional[datetime] = Field(
        default=None,
        description="Optional settlement timestamp; defaults to current UTC time",
    )
    notes: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=500,
        description="Optional transfer confirmation notes",
    )

    @field_validator("refund_reference", mode="before")
    @classmethod
    def validate_utr(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("refund_reference must be a string")
        cleaned = value.strip()
        if len(cleaned) < 6 or not re.fullmatch(r"[A-Za-z0-9._:/-]+", cleaned):
            raise ValueError("Invalid UTR / bank refund reference format")
        if cleaned.lower() in DISALLOWED_REFUND_PLACEHOLDERS | {"utr", "sample123", "verified"}:
            raise ValueError("Placeholder refund_reference is not accepted; provide an authentic UTR/RRN")
        return cleaned

    @field_validator("notes", mode="before")
    @classmethod
    def validate_confirm_notes(cls, v):
        return _validate_meaningful_billing_text(
            v,
            field_name="Notes",
            min_length=3,
            max_length=500,
            empty_as_none=True,
        )


class RefundTransferFailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500, description="Reason the UPI/bank refund transfer failed")

    @field_validator("reason", mode="before")
    @classmethod
    def validate_fail_reason(cls, v):
        return _validate_meaningful_billing_text(
            v,
            field_name="Reason",
            min_length=3,
            max_length=500,
            empty_as_none=False,
        )


class RefundRetryTransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    use_gateway: bool = Field(
        default=False,
        description="Whether to re-initiate refund via payment gateway if supported",
    )
    payment_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional original payment ID if initiating gateway refund on retry",
    )


class RefundResponse(BaseModel):
    id: int
    tenant_id: int
    invoice_id: int
    transaction_id: Optional[int] = None
    shift_id: Optional[int] = None
    refund_amount: Decimal
    refund_method: str
    status: str
    refund_status: Optional[str] = None
    refund_reference: Optional[str] = None
    idempotency_key: Optional[str] = None
    gateway_provider: Optional[str] = None
    gateway_refund_id: Optional[str] = None
    initiated_at: Optional[datetime] = None
    settled_at: Optional[datetime] = None
    failure_reason: Optional[str] = None
    customer_consent: bool = False
    reason: Optional[str] = None
    approved_by: Optional[int] = None
    created_at: datetime
    invoice_number: Optional[str] = None
    credit_note_id: Optional[int] = None
    credit_note_no: Optional[str] = None
    store_id: Optional[int] = None
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None

    model_config = {"from_attributes": True}

    @field_validator("customer_consent", mode="before")
    @classmethod
    def sanitize_customer_consent(cls, v):
        if v is None:
            return False
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)


class RefundThermalResponse(BaseModel):
    success: bool = True
    message: str = "Refund receipt voucher generated successfully"
    refund_id: int
    invoice_id: int
    invoice_number: str
    credit_note_no: Optional[str] = None
    refund_amount: Decimal
    refund_method: str
    status: str
    refund_status: Optional[str] = None
    refund_reference: Optional[str] = None
    reason: Optional[str] = None
    customer_name: str
    customer_phone: str
    store_name: str
    approved_by_name: str
    created_at: datetime
    thermal_text: str
    html: Optional[str] = None

    model_config = {"from_attributes": True}


RefundReceiptResponse = RefundThermalResponse


class CreditNoteResponse(BaseModel):
    id: int
    tenant_id: int
    credit_note_no: str
    invoice_id: int
    refund_id: int
    refund_amount: Decimal
    balance_amount: Optional[Decimal] = Decimal("0.00")
    status: Optional[str] = "issued"
    document_type: str = "gst_credit_note"
    is_redeemable: bool = False
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    invoice_number: Optional[str] = None
    store_id: Optional[int] = None
    valid_until: Optional[datetime] = None
    is_expired: Optional[bool] = False
    notes: Optional[str] = None
    cgst_amount: Decimal
    sgst_amount: Decimal
    igst_amount: Decimal
    reason: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("document_type", mode="before")
    @classmethod
    def sanitize_document_type(cls, v):
        if v is None:
            return "gst_credit_note"
        s = str(v).strip().lower()
        return s or "gst_credit_note"

    @field_validator("is_redeemable", mode="before")
    @classmethod
    def sanitize_is_redeemable(cls, v):
        if v is None:
            return False
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)


class CreditNoteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_id: int = Field(gt=0, description="Invoice ID must be positive")
    refund_amount: Decimal = Field(
        gt=0,
        le=Decimal("999999.99"),
        description="Refund amount must be greater than 0",
    )
    reason: Optional[str] = Field(default=None, min_length=3, max_length=500)
    refund_method: Optional[str] = Field(
        default=None,
        description="Refund method for GST Credit Note / settlement: cash, upi, or store_credit (defaults to store_credit)",
    )
    customer_consent: bool = Field(
        default=False,
        description="Customer consent confirmation when settling via Store Credit or alternative refund method",
    )
    valid_days: Optional[int] = Field(default=90, ge=1, le=365, description="Validity period in days when issuing Store Credit")
    notes: Optional[str] = Field(default=None, min_length=3, max_length=500)

    @field_validator("refund_method", mode="before")
    @classmethod
    def validate_refund_method(cls, v):
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("refund_method must be a string")
        v_clean = v.strip().lower()
        if not v_clean:
            raise ValueError("refund_method cannot be empty or whitespace")
        if v_clean not in VALID_REFUND_METHODS:
            raise ValueError(f"refund_method must be one of {VALID_REFUND_METHODS}")
        return v_clean

    @field_validator("reason", mode="before")
    @classmethod
    def validate_reason(cls, v):
        return _validate_meaningful_billing_text(
            v,
            field_name="Reason",
            min_length=3,
            max_length=500,
            empty_as_none=False,
            strict_whitespace=True,
        )

    @field_validator("notes", mode="before")
    @classmethod
    def validate_notes(cls, v):
        return validate_credit_note_notes(v)


class CreditNoteValidateRequest(BaseModel):
    credit_note_no: str = Field(min_length=1, max_length=50, description="Credit note number (e.g. CN-2026-000001)")
    bill_amount: Optional[Decimal] = Field(default=None, gt=0, description="Current bill total to compute applicable deduction")


class CreditNoteValidateResponse(BaseModel):
    valid: bool
    credit_note_id: int
    credit_note_no: str
    status: str
    total_amount: Decimal
    balance_amount: Decimal
    applicable_amount: Decimal
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    valid_until: Optional[datetime] = None
    is_expired: bool = False
    message: str


class CreditNoteRedeemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credit_note_no: str = Field(min_length=1, max_length=50, description="Credit note number to redeem")
    amount_to_redeem: Decimal = Field(gt=0, le=Decimal("999999.99"), description="Amount to deduct from credit note balance")
    invoice_id: Optional[StrictInt] = Field(default=None, gt=0, description="Invoice ID where credit note is being applied")
    order_id: Optional[StrictInt] = Field(default=None, gt=0, description="Order ID where credit note is being applied")
    notes: Optional[str] = Field(default=None, min_length=3, max_length=255, description="Optional redemption notes")

    @field_validator("credit_note_no", mode="before")
    @classmethod
    def validate_credit_note_no(cls, v):
        if v is None:
            raise ValueError("Credit note number is required")
        if not isinstance(v, str):
            raise ValueError("Credit note number must be a string")
        v_clean = v.strip()
        if not v_clean:
            raise ValueError("Credit note number cannot be empty or whitespace")
        if v_clean.lower() in {"string", "null", "none", "undefined", "test"}:
            raise ValueError(f"Credit note number cannot be placeholder '{v_clean}'")
        return v_clean

    @field_validator("notes", mode="before")
    @classmethod
    def validate_notes(cls, v):
        return _validate_meaningful_billing_text(
            v,
            field_name="Notes",
            min_length=3,
            max_length=255,
            empty_as_none=False,
            strict_whitespace=True,
        )


class CreditNoteRedeemResponse(BaseModel):
    success: bool
    credit_note_id: int
    credit_note_no: str
    amount_redeemed: Decimal
    remaining_balance: Decimal
    status: str
    redemption_id: int
    message: str


class CreditNoteThermalResponse(BaseModel):
    success: bool = True
    message: str = "Credit note thermal receipt generated successfully"
    credit_note_id: int
    credit_note_no: str
    invoice_id: int
    invoice_number: str
    refund_amount: Decimal
    balance_amount: Decimal
    status: str
    customer_name: str
    customer_phone: str
    store_name: str
    valid_until: Optional[str] = None
    created_at: datetime
    thermal_text: str
    html: Optional[str] = None

    model_config = {"from_attributes": True}



class PaymentSplit(BaseModel):
    payment_mode: str = Field(description="Must be a valid payment mode", examples=["cash"])
    amount: Decimal = Field(
        gt=0,
        le=Decimal("999999.99"),
        description="Amount must be greater than 0",
        examples=["500.00"],
    )
    transaction_reference: Optional[str] = Field(
        default=None,
        max_length=255,
        examples=["TXN-20261216-001"],
    )
    amount_tendered: Optional[Decimal] = Field(
        default=None,
        ge=0,
        le=Decimal("999999.99"),
        description="Cash tendered amount by customer (applicable for cash payments)",
        examples=["500.00"],
    )
    change_due: Optional[Decimal] = Field(
        default=None,
        ge=0,
        description="Change due returned to customer",
        examples=["0.00"],
    )

    @field_validator("payment_mode")
    @classmethod
    def validate_payment_mode(cls, v: str) -> str:
        if v not in VALID_PAYMENT_MODES:
            raise ValueError(
                f"payment_mode must be one of {VALID_PAYMENT_MODES}"
            )
        return v

    @field_validator("transaction_reference", mode="before")
    @classmethod
    def validate_transaction_reference(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("transaction_reference must be a string")
        value = value.strip()
        if not value:
            return None
        return validate_transaction_id(value)


class TenderPaymentSplit(BaseModel):
    mode: str = Field(description="Payment mode like upi, card, wallet")
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class TenderChangeRequest(BaseModel):
    payable_amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2, description="Total amount payable")
    tendered_amount: Decimal = Field(ge=0, max_digits=12, decimal_places=2, description="Cash tendered by customer")
    other_payments: Optional[list[TenderPaymentSplit]] = Field(default=None, max_length=10, description="Other non-cash payments like UPI/Card")
    calculate_denominations: Optional[bool] = Field(default=False, description="Whether to calculate currency denomination breakdown")


class TenderChangeResponse(BaseModel):
    payable_amount: Decimal
    tendered_amount: Decimal
    other_payments_total: Decimal = Decimal("0.00")
    net_payable_cash: Decimal = Decimal("0.00")
    change_due: Decimal
    is_exact: bool
    denominations: Optional[dict[str, int]] = None
    status: str = "success"


class InvoiceItemCreate(BaseModel):
    product_id: int = Field(gt=0, description="Product ID must be positive")
    variant_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional Product Variant ID",
    )
    quantity: Decimal = Field(gt=0, le=100000, description="Quantity must be positive")
    unit_price: Optional[Decimal] = Field(
        default=None,
        gt=0,
        description="Unit price; fetched from product/variant if omitted",
    )
    discount: Decimal = Field(
        default=Decimal("0.0"),
        ge=0,
        description="Line item discount",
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


class InvoiceCreate(BaseModel):
    store_id: Optional[int] = Field(default=None, gt=0, description="Store ID (auto-resolved from cart or main store for Admin/Owner)")
    customer_id: Optional[int] = Field(default=None, gt=0)
    same_state: bool = True
    discount_amount: Decimal = Field(
        default=Decimal("0.00"),
        ge=0,
        le=Decimal("100"),
        description="Optional overall discount percentage (0 to 100) for direct invoice creation",
    )
    coupon_code: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=50,
        description="Optional coupon code for direct invoice creation",
    )
    items: Optional[list[InvoiceItemCreate]] = Field(
        default=None,
        max_length=500,
        description=(
            "Optional direct line items. If omitted, items from user's "
            "active cart will be used."
        ),
    )
    payments: list["PaymentSplit"] = Field(
        default_factory=list,
        max_length=5,
    )
    shift_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional active POS Shift ID to link invoice and payments",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Optional idempotency key to prevent duplicate checkouts",
    )

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        value = v.strip()
        if not value:
            return None
        if any(character.isspace() for character in value):
            raise ValueError("idempotency_key must not contain whitespace")
        return value

    credit_note_no: Optional[str] = Field(
        default=None,
        max_length=50,
        description="Optional Credit Note number to redeem atomically during checkout",
    )
    credit_note_amount: Optional[Decimal] = Field(
        default=None,
        ge=0,
        description="Optional amount to redeem from Credit Note (defaults to applicable balance)",
    )
    loyalty_points_redeemed: Optional[int] = Field(
        default=None,
        ge=0,
        description="Optional loyalty points to redeem atomically during checkout",
    )
    gst_rate_override: Optional[Decimal] = Field(
        default=None,
        ge=0,
        le=Decimal("100"),
        description="Optional manual GST rate override percentage",
    )


class InvoiceCustomerUpdateRequest(BaseModel):
    customer_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Customer ID to attach to the invoice (set null to detach)",
    )


class InvoicePreviewRequest(BaseModel):
    store_id: int = Field(gt=0, description="Store ID must be positive")
    customer_id: Optional[int] = Field(default=None, gt=0)
    same_state: bool = True
    discount_amount: Decimal = Field(default=Decimal("0.00"), ge=0, le=Decimal("100"))
    coupon_code: Optional[str] = Field(default=None, min_length=3, max_length=50)
    loyalty_points: int = Field(default=0, ge=0, description="Optional loyalty points to preview redemption")
    credit_note_no: Optional[str] = Field(default=None, max_length=50, description="Optional credit note to preview deduction")
    gst_rate_override: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("100"), description="Optional manual GST slab override")
    items: list[InvoiceItemCreate] = Field(min_length=1, max_length=500)


class InvoicePreviewItemResponse(BaseModel):
    product_id: int
    variant_id: Optional[int] = None
    variant_name: Optional[str] = None
    product_name: str
    sku: str = ""
    barcode: Optional[str] = None
    hsn_code: Optional[str] = None
    unit: str = "pcs"
    mrp: Decimal = Decimal("0.00")
    quantity: QuantityDecimal
    unit_price: Decimal
    discount_amount: Decimal = Decimal("0.00")
    taxable_amount: Decimal
    gst_rate: Decimal
    gst_amount: Decimal
    cgst_amount: Decimal
    sgst_amount: Decimal
    igst_amount: Decimal
    total_amount: Decimal
    available_stock: QuantityDecimal = Decimal("0.0000")
    is_stock_sufficient: bool = True


class InvoicePreviewResponse(BaseModel):
    store_id: int
    customer_id: Optional[int] = None
    same_state: bool
    coupon_code: Optional[str] = None
    subtotal: Decimal
    discount_amount: Decimal
    gst_amount: Decimal
    cgst_amount: Decimal
    sgst_amount: Decimal
    igst_amount: Decimal
    grand_total: Decimal
    all_items_in_stock: bool
    items: list[InvoicePreviewItemResponse]
    store_name: Optional[str] = None
    store_address: Optional[str] = None
    store_phone: Optional[str] = None
    store_gstin: Optional[str] = None
    store_state: Optional[str] = None
    store_upi_id: Optional[str] = None
    store_upi_payee_name: Optional[str] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_gstin: Optional[str] = None
    customer_address: Optional[str] = None
    place_of_supply: Optional[str] = None
    bill_date: Optional[str] = None
    loyalty_points_applied: int = 0
    loyalty_discount: Decimal = Decimal("0.00")
    credit_note_no: Optional[str] = None
    credit_note_applied: Decimal = Decimal("0.00")
    net_payable: Optional[Decimal] = None
    loyalty_points_to_earn: int = 0


class PendingCartOrderRequest(BaseModel):
    store_id: Optional[int] = Field(default=None, gt=0, description="Selected POS store ID")
    customer_id: Optional[int] = Field(default=None, gt=0)
    same_state: bool = True
    payment_method: str = Field(default="upi", max_length=30)
    discount_amount: Decimal = Field(default=Decimal("0.00"), ge=0, le=Decimal("100"))
    coupon_code: Optional[str] = Field(default=None, min_length=3, max_length=50)
    notes: Optional[str] = Field(default=None, max_length=1000)
    upi_id: Optional[str] = Field(default=None, max_length=120, description="Optional VPA override; defaults to store UPI")
    items: Optional[list[InvoiceItemCreate]] = Field(default=None, max_length=500)
    idempotency_key: Optional[str] = Field(default=None, max_length=100)


class PendingCartOrderResponse(BaseModel):
    order_id: int
    order_number: str
    store_id: int
    customer_id: Optional[int] = None
    status: str
    payment_status: str
    payment_id: int
    payment_method: str
    subtotal: Decimal
    discount_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    upi_id: str
    payee_name: str
    qr_payload: str
    qr_code_base64: str
    qr_url: str


class PendingOrderStatusResponse(BaseModel):
    order_id: int
    order_number: str
    payment_id: Optional[int] = None
    status: Literal["pending", "paid", "failed", "expired"]
    payment_status: str
    order_status: str
    amount_paid: Decimal = Decimal("0.00")
    utr: Optional[str] = None
    transaction_reference: Optional[str] = None
    gateway_name: Optional[str] = None
    verified_at: Optional[datetime] = None
    verified_by_webhook: bool = False
    invoice_id: Optional[int] = None


class PendingOrderCompleteRequest(BaseModel):
    payment_id: Optional[int] = Field(default=None, gt=0)
    payment_method: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("payment_method", "payment_mode"),
        max_length=30,
    )
    transaction_reference: Optional[str] = Field(default=None, max_length=100)
    gateway_response: Optional[str] = Field(default=None, max_length=500)
    same_state: bool = True
    shift_id: Optional[int] = Field(default=None, gt=0)
    amount_tendered: Optional[Decimal] = Field(default=None, ge=0)
    credit_note_no: Optional[str] = Field(default=None, max_length=50)
    credit_note_amount: Optional[Decimal] = Field(default=None, ge=0)
    loyalty_points_redeemed: Optional[int] = Field(default=None, ge=0)
    payments: Optional[list["PaymentSplit"]] = Field(default=None, max_length=5)


class PendingOrderFailRequest(BaseModel):
    payment_id: Optional[int] = Field(default=None, gt=0)
    reason: Optional[str] = Field(default="Payment cancelled or failed", max_length=500)


class PendingOrderFailResponse(BaseModel):
    success: bool = True
    order_id: int
    order_status: str
    payment_status: str
    message: str


class ReturnItemRequest(BaseModel):
    invoice_id: int = Field(gt=0, description="Invoice ID must be positive")
    product_id: int = Field(gt=0, description="Product ID must be positive")
    return_quantity: Decimal = Field(
        gt=0,
        le=Decimal("10000"),
        description="Return quantity must be greater than 0",
    )

    @field_validator("return_quantity", mode="before")
    @classmethod
    def validate_return_quantity(cls, value: Any) -> Decimal:
        return validate_decimal_quantity_input(
            value,
            field_name="Return quantity",
            allow_zero=False,
            max_decimal_places=3,
            max_value=Decimal("10000"),
        )
    reason: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=500,
        validation_alias=AliasChoices("reason", "notes"),
    )
    condition: str = Field(
        default="sellable",
        description="Item condition: sellable, damaged, expired",
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Optional idempotency key",
    )
    issue_credit_note: bool = Field(
        default=False,
        description="Whether to atomically issue credit note",
    )
    refund_method: str = Field(
        default="cash",
        description="Refund method if issuing refund/GST credit note",
    )
    customer_consent: bool = Field(
        default=False,
        description="Customer consent confirmation for Store Credit or alternative refund method",
    )
    shift_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional active POS Shift ID for cash refund drawer attribution",
    )

    @field_validator("condition", mode="before")
    @classmethod
    def validate_condition(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("condition must be one of: sellable, damaged, expired")
        value = value.strip().lower()
        if value not in {"sellable", "damaged", "expired"}:
            raise ValueError("condition must be one of: sellable, damaged, expired")
        return value

    @field_validator("idempotency_key", mode="before")
    @classmethod
    def validate_idempotency_key(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("idempotency_key must be a string")
        value = value.strip()
        if (
            not value
            or value.lower() in {"string", "null", "none", "undefined"}
            or any(character.isspace() for character in value)
        ):
            raise ValueError("idempotency_key must be a non-empty token without spaces")
        return value

    @field_validator("refund_method", mode="before")
    @classmethod
    def validate_return_refund_method(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError(
                f"refund_method must be one of {VALID_REFUND_METHODS}"
            )
        value = value.strip().lower()
        if value not in VALID_REFUND_METHODS:
            raise ValueError(
                f"refund_method must be one of {VALID_REFUND_METHODS}"
            )
        return value


class ThermalPrintResponse(BaseModel):
    printer_type: str
    encoding: str
    payload: str
    byte_payload: str


class PendingOrderSummaryItem(BaseModel):
    order_id: int
    order_number: str
    store_id: int
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    status: str
    payment_status: str
    payment_method: Optional[str] = None
    items_count: int = 0
    total_amount: Decimal
    created_at: datetime


class PendingOrderListResponse(BaseModel):
    success: bool = True
    message: str
    items: list[PendingOrderSummaryItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class InvoicePayRequest(BaseModel):
    payments: list["PaymentSplit"] = Field(
        min_length=1,
        max_length=5,
        description="One or more payment entries to collect against this invoice",
    )
    shift_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional active POS Shift ID to link payment collection",
    )
    notes: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Optional payment collection note",
    )


class InvoiceCounts(BaseModel):
    """Invoice status summary counts for list view display."""

    total: int = 0
    paid: int = 0
    unpaid: int = 0
    partial: int = 0
    cancelled: int = 0
    refunded: int = 0


class CreditNoteCounts(BaseModel):
    """Credit note status summary counts for list view display."""

    total: int = 0
    issued: int = 0
    partially_redeemed: int = 0
    redeemed: int = 0
    expired: int = 0


class RefundCounts(BaseModel):
    """Refund status summary counts for list view display."""

    total: int = 0
    pending: int = 0
    approved: int = 0
    rejected: int = 0
