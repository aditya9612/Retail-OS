from datetime import datetime
from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class PublicStoreCategoryItem(BaseModel):
    id: int
    name: str
    slug: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    parent_id: Optional[int] = None
    parent_name: Optional[str] = None
    product_count: int = 0


class PublicStoreProfileResponse(BaseModel):
    store_id: int
    tenant_id: int
    store_name: str
    store_code: Optional[str] = None
    store_slug: str
    tagline: Optional[str] = None
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    primary_color: str = "#4f46e5"
    accent_color: str = "#10b981"
    theme_name: str = "modern_light"
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    is_online: bool = True
    is_maintenance_mode: bool = False
    maintenance_message: Optional[str] = None
    guest_checkout: bool = True
    show_out_of_stock: bool = True
    enable_coupons: bool = True
    wishlist_enabled: bool = True
    currency: str = "INR"
    upi_configured: bool = False
    upi_id: Optional[str] = None
    upi_payee_name: Optional[str] = None
    catalogue_path: str
    api_catalogue_path: str
    api_products_path: str
    categories: List[PublicStoreCategoryItem] = Field(default_factory=list)


class PublicProductVariantItem(BaseModel):
    id: int
    variant_name: str
    sku: str
    barcode: Optional[str] = None
    size: Optional[str] = None
    color: Optional[str] = None
    price: Decimal
    is_active: bool = True


class PublicProductItem(BaseModel):
    id: int
    name: str
    sku: str
    barcode: Optional[str] = None
    brand: Optional[str] = None
    price: Decimal
    mrp: Decimal
    discount_percent: Decimal = Decimal("0.00")
    gst_rate: Decimal = Decimal("0.00")
    unit: str = "pcs"
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    in_stock: bool = False
    available_stock: Decimal = Decimal("0.0000")
    stock_status: str = "out_of_stock"
    image_url: Optional[str] = None
    images: List[str] = Field(default_factory=list)
    share_path: str
    api_product_path: str


class PublicProductListResponse(BaseModel):
    store_id: int
    store_name: str
    store_slug: str
    items: List[PublicProductItem] = Field(default_factory=list)
    total: int = 0
    in_stock_count: int = 0
    out_of_stock_count: int = 0
    page: int = 1
    page_size: int = 24
    total_pages: int = 0


class PublicProductDetailResponse(PublicProductItem):
    store_id: int
    store_name: str
    store_slug: str
    description: Optional[str] = None
    hsn_code: Optional[str] = None
    variants: List[PublicProductVariantItem] = Field(default_factory=list)


class PublicCartItemAddRequest(BaseModel):
    product_id: int = Field(..., gt=0)
    variant_id: Optional[int] = Field(default=None, gt=0)
    quantity: int = Field(default=1, ge=1, le=999)
    guest_token: Optional[str] = Field(default=None, max_length=120)


class PublicCartItemUpdateRequest(BaseModel):
    quantity: int = Field(..., ge=0, le=999)
    variant_id: Optional[int] = Field(default=None, gt=0)
    guest_token: Optional[str] = Field(default=None, max_length=120)


class PublicCartItemResponse(BaseModel):
    product_id: int
    variant_id: Optional[int] = None
    variant_name: Optional[str] = None
    name: str
    sku: str
    quantity: int
    unit_price: Decimal
    gst_rate: Decimal = Decimal("0.00")
    tax_amount: Decimal = Decimal("0.00")
    line_total: Decimal
    available_stock: Decimal = Decimal("0.0000")
    in_stock: bool = True
    image_url: Optional[str] = None
    share_path: str


class PublicCartResponse(BaseModel):
    guest_token: str
    store_id: int
    store_name: str
    store_slug: str
    items: List[PublicCartItemResponse] = Field(default_factory=list)
    subtotal: Decimal = Decimal("0.00")
    tax_amount: Decimal = Decimal("0.00")
    total_amount: Decimal = Decimal("0.00")
    total_items: int = 0
    all_items_in_stock: bool = True


class PublicCheckoutItemRequest(BaseModel):
    product_id: int = Field(..., gt=0)
    variant_id: Optional[int] = Field(default=None, gt=0)
    quantity: int = Field(..., ge=1, le=999)


class PublicCheckoutRequest(BaseModel):
    customer_name: str = Field(..., min_length=2, max_length=150)
    customer_phone: str = Field(..., min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$")
    customer_email: Optional[EmailStr] = None
    delivery_type: Literal["pickup", "delivery"] = "delivery"
    delivery_address: Optional[str] = Field(default=None, max_length=500)
    pincode: Optional[str] = Field(default=None, min_length=6, max_length=6, pattern=r"^[1-9][0-9]{5}$")
    payment_method: Literal["cod", "upi"] = "cod"
    same_state: bool = True
    coupon_code: Optional[str] = Field(default=None, max_length=50)
    notes: Optional[str] = Field(default=None, max_length=500)
    guest_token: Optional[str] = Field(default=None, max_length=120)
    items: Optional[List[PublicCheckoutItemRequest]] = Field(default=None, max_length=100)
    idempotency_key: Optional[str] = Field(default=None, max_length=100)

    @field_validator("customer_name")
    @classmethod
    def clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Customer name must be at least 2 characters")
        return cleaned


class PublicCheckoutResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: int
    order_number: str
    store_id: int
    store_name: str
    store_slug: str
    customer_id: int
    customer_name: str
    customer_phone: str
    status: str
    payment_method: str
    payment_status: str
    delivery_type: str
    subtotal: Decimal
    discount_amount: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    payment_id: Optional[int] = None
    upi_id: Optional[str] = None
    payee_name: Optional[str] = None
    qr_payload: Optional[str] = None
    qr_code_base64: Optional[str] = None
    qr_url: Optional[str] = None
    message: str
    created_at: datetime
