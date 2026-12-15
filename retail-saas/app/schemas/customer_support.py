from datetime import datetime, timezone
from decimal import Decimal
import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator

from app.schemas._decimal import QuantityDecimal
from app.utils.validators import validate_decimal_quantity_input


_INDIAN_PHONE_RE = re.compile(r"^(?:\+91|91|0)?[6-9]\d{9}$")


def normalize_support_phone(raw: Optional[str], *, allow_empty: bool = False) -> Optional[str]:
    """Strip common formatting from a phone number and validate Indian mobile format."""
    if raw is None:
        return None
    cleaned = re.sub(r"[\s\-()]+", "", raw.strip())
    if not cleaned:
        if allow_empty:
            return None
        raise ValueError("Phone number is required.")
    if not _INDIAN_PHONE_RE.match(cleaned):
        raise ValueError(
            "Enter a valid 10-digit Indian mobile number (optionally prefixed with +91 or 0)."
        )
    return cleaned[-10:]


class SupportStoreItem(BaseModel):
    id: int
    name: str
    code: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    operating_hours: Optional[str] = None
    manager_name: Optional[str] = None
    tenant_id: int
    is_main: bool = False


class SupportStoreListResponse(BaseModel):
    success: bool = True
    items: List[SupportStoreItem]
    total: int
    page: int = 1
    page_size: int = 20


class ReturnItemDetail(BaseModel):
    product_id: Optional[int] = Field(default=None, gt=0, description="Product ID to return")
    order_item_id: Optional[int] = Field(default=None, gt=0, description="OrderItem ID if known")
    product_name: Optional[str] = Field(default=None, min_length=1, max_length=255, description="Product name or keyword")
    quantity: Decimal = Field(default=Decimal("1"), gt=0, le=1000, description="Quantity to return")
    reason: Optional[str] = Field(default=None, max_length=255, description="Item specific return reason")

    @field_validator("quantity", mode="before")
    @classmethod
    def validate_quantity(cls, v: Any) -> Decimal:
        if v is None:
            return Decimal("1")
        return validate_decimal_quantity_input(
            v,
            field_name="Quantity",
            allow_zero=False,
            max_decimal_places=3,
            max_value=Decimal("1000"),
        )


class ReturnItemSummary(BaseModel):
    order_item_id: int
    product_id: int
    product_name: str
    quantity: QuantityDecimal
    unit_price: float
    refund_amount: float


class CustomerReturnInitiateRequest(BaseModel):
    order_number: str = Field(..., min_length=3, max_length=100, description="Order number to return (e.g. ORD-1001)")
    customer_phone: str = Field(..., min_length=10, max_length=25, description="Registered customer phone for ownership verification")
    reason: str = Field(..., min_length=3, max_length=200, description="Reason for return (defective, wrong_item, expired, etc.)")
    remarks: Optional[str] = Field(default=None, max_length=500, description="Additional customer remarks")
    refund_preference: Literal["store_credit", "upi", "cash", "original_payment"] = Field(
        default="store_credit", description="Preferred refund method"
    )
    upi_id: Optional[str] = Field(default=None, max_length=100, description="Optional UPI VPA when refund_preference is 'upi'")
    tenant_id: Optional[int] = Field(default=None, gt=0, description="Tenant organization ID")
    items: Optional[List[ReturnItemDetail]] = Field(
        default=None, description="Specific items to return. If omitted, applies to all remaining returnable items."
    )

    @field_validator("customer_phone", mode="before")
    @classmethod
    def _validate_phone(cls, v: str) -> str:
        return normalize_support_phone(v, allow_empty=False) or ""

    @field_validator("order_number", "reason", mode="before")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        if isinstance(v, str):
            v = v.strip()
        return v


class CustomerReturnResponse(BaseModel):
    return_id: int
    return_number: str
    order_number: str
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    status: str
    total_refund_amount: float
    currency: str = "INR"
    refund_preference: str
    items: List[ReturnItemSummary] = Field(default_factory=list)
    estimated_refund_timeline: Optional[str] = None
    created_at: datetime
    message: str


class CustomerOrderTrackRequest(BaseModel):
    order_number: Optional[str] = Field(default=None, description="Order number (e.g. ORD-1001)")
    customer_phone: Optional[str] = Field(default=None, max_length=25, description="Customer phone number")

    @field_validator("customer_phone", mode="before")
    @classmethod
    def _validate_optional_phone(cls, v: Optional[str]) -> Optional[str]:
        return normalize_support_phone(v, allow_empty=True)


class OrderItemSummary(BaseModel):
    order_item_id: Optional[int] = None
    product_id: Optional[int] = None
    product_name: str
    quantity: QuantityDecimal
    unit_price: float
    total: float


class OrderTrackingEventSummary(BaseModel):
    status: str
    notes: Optional[str] = None
    timestamp: datetime


class CustomerOrderTrackResponse(BaseModel):
    order_id: int
    order_number: str
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    store_phone: Optional[str] = None
    store_city: Optional[str] = None
    status: str
    payment_status: Optional[str] = None
    payment_method: Optional[str] = None
    currency: str = "INR"
    subtotal: float = 0.0
    discount_amount: float = 0.0
    tax_amount: float = 0.0
    total_amount: float
    order_date: datetime
    items: List[OrderItemSummary]
    delivery_status: Optional[str] = None
    delivery_partner: Optional[str] = None
    tracking_number: Optional[str] = None
    estimated_delivery: Optional[str] = None
    delivered_at: Optional[datetime] = None
    invoice_pdf_url: Optional[str] = None
    is_return_eligible: bool = False
    return_window_days: Optional[int] = None
    active_return_number: Optional[str] = None
    timeline: List[OrderTrackingEventSummary] = Field(default_factory=list)
    status_description: str


class CustomerInvoiceDownloadResponse(BaseModel):
    invoice_id: int
    invoice_number: str
    order_number: str
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    currency: str = "INR"
    subtotal: float = 0.0
    discount_amount: float = 0.0
    tax_amount: float = 0.0
    cgst_amount: float = 0.0
    sgst_amount: float = 0.0
    igst_amount: float = 0.0
    total_amount: float
    date: datetime
    pdf_url: str
    download_link: str
    expires_at: Optional[datetime] = None
    status: str


class CustomerSupportQueryRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000, description="Customer question or support message")
    customer_phone: Optional[str] = Field(default=None, max_length=25, description="Customer phone number for verified lookup & assigned store detection")
    order_number: Optional[str] = Field(default=None, max_length=100, description="Optional active order number")
    session_id: Optional[str] = Field(default=None, max_length=100, description="Web widget session identifier for multi-turn context")
    tenant_id: Optional[int] = Field(default=None, gt=0, description="Tenant organization ID (if multi-tenant widget)")
    store_id: Optional[int] = Field(default=None, gt=0, description="Store location ID")
    language: Literal["mr", "en", "hi"] = Field(
        default="mr",
        description="Language preference: 'mr' (Marathi), 'en' (English), 'hi' (Hindi)",
    )

    @field_validator("customer_phone", mode="before")
    @classmethod
    def _validate_optional_phone(cls, v: Optional[str]) -> Optional[str]:
        return normalize_support_phone(v, allow_empty=True)

    @field_validator("query", mode="before")
    @classmethod
    def _strip_query(cls, v: str) -> str:
        return v.strip() if isinstance(v, str) else v


class CustomerSupportQueryResponse(BaseModel):
    intent: Literal[
        "order_tracking",
        "invoice_download",
        "return_request",
        "return_status",
        "faq_store_info",
        "product_inquiry",
        "account_info",
        "human_handoff",
        "greeting",
        "general",
    ]
    session_id: Optional[str] = None
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    reply: str
    speech_text: Optional[str] = None
    data: Optional[Dict[str, Any]] = None
    suggested_actions: List[str] = Field(default_factory=list)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class FAQItem(BaseModel):
    question: str
    answer: str


class StoreFAQResponse(BaseModel):
    store_id: Optional[int] = None
    tenant_id: Optional[int] = None
    store_name: str
    address: str
    city: str
    state: Optional[str] = None
    pincode: Optional[str] = None
    phone: str
    email: str
    operating_hours: str
    manager_name: Optional[str] = None
    manager_phone: Optional[str] = None
    payment_methods: str
    payment_methods_list: List[str] = Field(default_factory=list)
    delivery_methods_list: List[str] = Field(default_factory=list)
    delivery_zones_list: List[str] = Field(default_factory=list)
    whatsapp_ordering: str
    return_policy: str
    return_window_days: Optional[int] = None
    faqs: List[FAQItem] = Field(default_factory=list)


class WidgetConfigResponse(BaseModel):
    status: str
    title: str
    widget_url: str
    iframe_embed_code: str
