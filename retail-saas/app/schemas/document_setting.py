import re
from datetime import datetime
from typing import Any, Literal, Optional
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from app.utils.validators import (
    validate_email_address,
    validate_gstin_number,
    validate_website_url,
    validate_indian_phone,
)


class DocumentSettingBase(BaseModel):
    business_name: Optional[str] = Field(default=None, max_length=255, description="Legal business or store display name")
    address: Optional[str] = Field(default=None, max_length=500, description="Physical store or registered company address")
    country: Optional[str] = Field(default=None, max_length=100, description="Country name")
    state: Optional[str] = Field(default=None, max_length=100, description="State or province")
    city: Optional[str] = Field(default=None, max_length=100, description="City name")
    pincode: Optional[str] = Field(default=None, max_length=20, description="Postal / PIN / ZIP code")
    phone: Optional[str] = Field(default=None, max_length=25, description="Contact phone (10-digit Indian mobile starting with 6-9 or landline with STD code)")
    email: Optional[EmailStr] = Field(default=None, description="Official business or billing email address")
    website: Optional[str] = Field(default=None, max_length=255, description="Business website URL (e.g. https://www.example.com)")
    gstin: Optional[str] = Field(default=None, min_length=15, max_length=15, pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$", description="Valid 15-character GSTIN number (e.g. 27AAPCA1234A1Z5)")
    pan_number: Optional[str] = Field(default=None, max_length=20, description="Business PAN number (e.g. AAACP1234A)")
    cin_number: Optional[str] = Field(default=None, max_length=30, description="Corporate Identification Number (CIN)")
    fssai_license: Optional[str] = Field(default=None, max_length=30, description="FSSAI food license number")
    currency: Optional[str] = Field(default=None, max_length=10, description="ISO currency code e.g. INR")
    currency_symbol: Optional[str] = Field(default=None, max_length=10, description="Currency symbol e.g. ₹")
    timezone: Optional[str] = Field(default=None, max_length=64, description="IANA timezone e.g. Asia/Kolkata")
    date_format: Optional[str] = Field(default=None, max_length=30, description="Preferred date format e.g. DD/MM/YYYY")
    time_format: Optional[Literal["12h", "24h"]] = Field(default=None, description="Preferred time format: 12h or 24h")
    upi_id: Optional[str] = Field(default=None, max_length=120, description="Store UPI ID (VPA) for QR payments")
    upi_payee_name: Optional[str] = Field(default=None, max_length=150, description="Store UPI payee display name")
    bank_account_details: Optional[str] = Field(default=None, max_length=1000, description="Bank account details shown on B2B invoices")
    footer_text: Optional[str] = Field(default=None, max_length=500, description="Custom thank-you note printed at the bottom of bills/invoices")
    terms_and_conditions: Optional[str] = Field(default=None, max_length=2000, description="Terms and conditions printed on invoices (e.g. return policy)")
    invoice_prefix: Optional[str] = Field(default=None, max_length=10, description="Invoice sequence prefix (2-10 uppercase alphanumeric, e.g. INV)")
    bill_prefix: Optional[str] = Field(default=None, max_length=10, description="Bill sequence prefix (2-10 uppercase alphanumeric, e.g. BILL)")
    padding_length: int = Field(default=6, ge=4, le=10, description="Serial sequence padding digits (4 to 10, default 6)")
    invoice_start_number: Optional[int] = Field(default=None, ge=1, le=9999999, description="Starting invoice sequence number for new periods")
    sequence_reset_frequency: Optional[Literal["daily", "monthly", "yearly", "never"]] = Field(default=None, description="Invoice sequence reset cadence")
    document_template: Optional[Literal["classic", "modern", "thermal_58mm", "thermal_80mm"]] = Field(default=None, description="Invoice/bill visual layout preset")
    primary_color: str | None = Field(default=None, description="Primary brand HEX color code (e.g. #1E3A8A)")
    secondary_color: str | None = Field(default=None, description="Secondary brand HEX color code (e.g. #059669)")
    accent_color: str | None = Field(default=None, description="Storefront accent HEX color code (e.g. #10B981)")
    show_gstin: bool = Field(default=True, description="Whether to display GSTIN on printed documents")
    show_qr: bool = Field(default=True, description="Whether to display UPI payment QR code on printed documents")
    show_signature: bool = Field(default=False, description="Whether to include signature box on invoices")
    show_payment_details: bool = Field(default=True, description="Whether to display payment breakdown table")
    show_footer: bool = Field(default=True, description="Whether to display page footer on printed documents")
    footer_title: Optional[str] = Field(default=None, max_length=255, description="Primary center-aligned footer title")
    footer_message: Optional[str] = Field(default=None, max_length=500, description="Secondary center-aligned footer message")
    signature_label: Optional[str] = Field(default=None, max_length=100, description="Label printed below the signature line")
    signatory_name: Optional[str] = Field(default=None, max_length=150, description="Optional signatory person name")
    show_company_stamp: bool = Field(default=False, description="Whether to display uploaded company stamp on printed documents")
    company_stamp_url: str | None = Field(default=None, max_length=500, description="Relative URL path to uploaded company stamp image")
    show_page_number: bool = Field(default=True, description="Whether to display dynamic Page X of Y in footer")
    show_powered_by: bool = Field(default=True, description="Whether to display Powered by RetailOS in footer")
    show_cashier_name: bool = Field(default=True, description="Whether to display cashier name on retail bills")
    logo_path: str | None = Field(default=None, description="Relative URL path to uploaded logo image")
    signature_image_url: str | None = Field(default=None, max_length=500, description="Relative URL path to authorized signature image")
    signature_url: str | None = Field(default=None, max_length=500, description="Alias for signature_image_url")

    # Storefront & Online Website Configuration (Unified)
    is_online: Optional[bool] = Field(default=None, description="Whether the online store is open/active for customers")
    tagline: Optional[str] = Field(default=None, max_length=500, description="Store tagline or marketing motto")
    banner_url: Optional[str] = Field(default=None, max_length=500, description="Relative URL to online store hero banner image")
    favicon_url: Optional[str] = Field(default=None, max_length=500, description="Relative URL to browser tab favicon")
    theme_name: Optional[str] = Field(default=None, max_length=50, description="Storefront visual theme preset name")
    default_store_url: Optional[str] = Field(default=None, max_length=255, description="Default subdomain URL")
    custom_domain: Optional[str] = Field(default=None, max_length=255, description="Custom domain e.g. shop.mydomain.com")
    url_slug: Optional[str] = Field(default=None, max_length=100, description="URL path slug")
    subdomain: Optional[str] = Field(default=None, max_length=100, description="Public store subdomain")
    meta_title: Optional[str] = Field(default=None, max_length=255, description="SEO meta title for search engines")
    meta_description: Optional[str] = Field(default=None, max_length=1000, description="SEO meta description")
    keywords: Optional[str] = Field(default=None, max_length=500, description="Comma-separated SEO keywords")
    og_image_url: Optional[str] = Field(default=None, max_length=500, description="Open Graph social share image URL")
    canonical_url: Optional[str] = Field(default=None, max_length=255, description="Canonical URL")
    robots_meta: Optional[str] = Field(default=None, max_length=100, description="Robots directive e.g. index,follow")
    sitemap_enabled: Optional[bool] = Field(default=None, description="Enable XML sitemap generation")
    google_analytics_id: Optional[str] = Field(default=None, max_length=100, description="Google Analytics 4 Measurement ID")
    facebook_pixel_id: Optional[str] = Field(default=None, max_length=100, description="Meta / Facebook Pixel ID")
    about_us: Optional[str] = Field(default=None, max_length=10000, description="About Us page text")
    contact_us: Optional[str] = Field(default=None, max_length=10000, description="Contact Us page text")
    privacy_policy: Optional[str] = Field(default=None, max_length=20000, description="Privacy Policy text")
    shipping_policy: Optional[str] = Field(default=None, max_length=20000, description="Shipping policy text")
    return_policy: Optional[str] = Field(default=None, max_length=20000, description="Return and refund policy text")
    faq: Optional[str] = Field(default=None, max_length=20000, description="Store FAQ content")
    alternate_phone: Optional[str] = Field(default=None, max_length=25, description="Alternate phone number")
    whatsapp_number: Optional[str] = Field(default=None, max_length=25, description="WhatsApp contact number")
    google_maps_url: Optional[str] = Field(default=None, max_length=500, description="Google Maps location link")
    business_hours: Optional[str] = Field(default=None, max_length=500, description="Store business hours")
    instagram_url: Optional[str] = Field(default=None, max_length=500, description="Instagram handle or URL")
    facebook_url: Optional[str] = Field(default=None, max_length=500, description="Facebook page or URL")
    twitter_url: Optional[str] = Field(default=None, max_length=500, description="Twitter / X profile URL")
    youtube_url: Optional[str] = Field(default=None, max_length=500, description="YouTube channel URL")
    linkedin_url: Optional[str] = Field(default=None, max_length=500, description="LinkedIn page URL")
    enable_product_reviews: Optional[bool] = Field(default=None, description="Allow customer product reviews")
    show_out_of_stock: Optional[bool] = Field(default=None, description="Show out-of-stock items in catalog")
    guest_checkout: Optional[bool] = Field(default=None, description="Allow order placement without registering")
    wishlist_enabled: Optional[bool] = Field(default=None, description="Enable customer wishlist")
    auto_sync_inventory: Optional[bool] = Field(default=None, description="Auto sync inventory with POS sales")
    enable_coupons: Optional[bool] = Field(default=None, description="Enable promo coupon discounts")
    gst_invoice_enabled: Optional[bool] = Field(default=None, description="Generate GST invoice for online orders")
    is_maintenance_mode: Optional[bool] = Field(default=None, description="Enable maintenance mode page on public storefront")
    maintenance_message: Optional[str] = Field(default=None, max_length=500, description="Public message shown when maintenance mode is enabled")

    @field_validator("email")
    @classmethod
    def validate_branding_email(cls, v: str | None) -> str | None:
        if not v or not v.strip():
            return None
        return validate_email_address(v, field_name="Branding email", required=False)

    @field_validator("phone", mode="before")
    @classmethod
    def validate_branding_phone(cls, v: str | None) -> str | None:
        if v is None or not str(v).strip():
            return None
        v_str = str(v).strip()
        if v_str.lower() in ("string", "null", "none", "undefined"):
            raise ValueError("Branding phone cannot be placeholder")
        clean = re.sub(r"[\s\-\(\)\.]", "", v_str)
        if re.fullmatch(r"^(?:\+91)?[6-9]\d{9}$", clean):
            return clean
        digits = re.sub(r"^(?:\+91|0)", "", clean)
        if digits.isdigit() and (8 <= len(digits) <= 11):
            return clean
        raise ValueError(
            "Branding phone must be a 10-digit Indian mobile number starting with 6-9, or a landline number with STD code"
        )

    @field_validator("gstin")
    @classmethod
    def validate_branding_gstin(cls, v: str | None) -> str | None:
        if not v or not v.strip():
            return None
        return validate_gstin_number(v, field_name="Branding GSTIN", required=False)

    @field_validator("website")
    @classmethod
    def validate_branding_website(cls, v: str | None) -> str | None:
        if not v or not v.strip():
            return None
        return validate_website_url(v, field_name="Branding website", required=False)

    @field_validator("invoice_prefix", "bill_prefix")
    @classmethod
    def validate_prefix(cls, v: str | None) -> str | None:
        if not v or not v.strip():
            return None
        v = v.strip().upper()
        if not re.fullmatch(r"^[A-Z0-9\-_]{2,10}$", v):
            raise ValueError("Prefix must be 2-10 alphanumeric characters, hyphens or underscores")
        return v

    @field_validator("primary_color", "secondary_color", "accent_color")
    @classmethod
    def validate_hex_color(cls, v: str | None) -> str | None:
        if not v or not v.strip():
            return None
        v = v.strip().upper()
        if not re.fullmatch(r"^#([A-F0-9]{6}|[A-F0-9]{3})$", v):
            raise ValueError("Color must be a valid HEX color code e.g. #1E3A8A")
        return v

    @field_validator("pan_number")
    @classmethod
    def validate_pan(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        cleaned = v.strip().upper()
        if not re.fullmatch(r"^[A-Z]{5}[0-9]{4}[A-Z]$", cleaned):
            raise ValueError("PAN number must match format AAAAA9999A")
        return cleaned

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        cleaned = v.strip().upper()
        if not re.fullmatch(r"^[A-Z]{3}$", cleaned):
            raise ValueError("Currency must be a 3-letter ISO code e.g. INR")
        return cleaned

    @field_validator("upi_id")
    @classmethod
    def validate_upi_vpa(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        cleaned = v.strip()
        if not re.fullmatch(r"^[a-zA-Z0-9.\-_]{2,}@[a-zA-Z0-9]{2,}$", cleaned):
            raise ValueError("UPI ID must be a valid VPA handle e.g. storename@upi")
        return cleaned

    @field_validator("alternate_phone", "whatsapp_number", mode="before")
    @classmethod
    def validate_secondary_phones(cls, v: str | None) -> str | None:
        return cls.validate_branding_phone(v)

    @field_validator("footer_title", "footer_message", "signature_label", "signatory_name")
    @classmethod
    def validate_footer_and_sig_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        lower = cleaned.lower()
        if "<script" in lower or "javascript:" in lower:
            raise ValueError("Text cannot contain executable script content")
        return cleaned

    @field_validator("signature_image_url", "signature_url", "company_stamp_url")
    @classmethod
    def validate_document_asset_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        lower = cleaned.lower()
        if "<script" in lower or "javascript:" in lower or ".." in cleaned:
            raise ValueError("Invalid asset URL")
        if not re.match(r"^(?:https?://|/)[^\s]+$", cleaned):
            raise ValueError("Asset URL must start with / or http(s)://")
        return cleaned


class DocumentSettingCreate(DocumentSettingBase):
    model_config = ConfigDict(extra="forbid")


class DocumentSettingUpdate(DocumentSettingBase):
    model_config = ConfigDict(extra="forbid")


class DocumentSettingResponse(DocumentSettingBase):
    id: int
    tenant_id: int
    store_id: int | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @field_validator("phone", "alternate_phone", "whatsapp_number", "email", "gstin", "website", "pan_number", "currency", "upi_id", mode="plain", check_fields=False)
    @classmethod
    def allow_existing_branding_fields(cls, v: Any) -> Any:
        return v

    @field_validator("show_gstin", "show_qr", "show_payment_details", "show_footer", "show_page_number", "show_powered_by", "show_cashier_name", mode="before")
    @classmethod
    def coerce_null_true_bools(cls, v: Any) -> Any:
        return True if v is None else v

    @field_validator("show_signature", "show_company_stamp", mode="before")
    @classmethod
    def coerce_null_false_bools(cls, v: Any) -> Any:
        return False if v is None else v

    @model_validator(mode="after")
    def sync_signature_url_alias(self) -> "DocumentSettingResponse":
        if self.signature_url is None and self.signature_image_url is not None:
            self.signature_url = self.signature_image_url
        elif self.signature_image_url is None and self.signature_url is not None:
            self.signature_image_url = self.signature_url
        return self


class DocumentSettingFetchResponse(BaseModel):
    configured: bool = Field(
        ...,
        description="True when document settings are configured for the requested scope, False otherwise",
    )
    message: str = Field(
        ...,
        min_length=1,
        description="Clear status message explaining whether settings are configured or unavailable",
    )
    store_id: int | None = Field(
        default=None,
        description="Store ID for store-level settings, or null for tenant-level settings",
    )
    data: DocumentSettingResponse | None = Field(
        default=None,
        description="Configured document settings object when available, or null when unavailable",
    )

    @model_validator(mode="after")
    def validate_configured_data_consistency(self) -> "DocumentSettingFetchResponse":
        if not self.message or not self.message.strip():
            raise ValueError("Response message cannot be empty")
        if self.configured and self.data is None:
            raise ValueError("Configured document settings response must include data")
        if not self.configured and self.data is not None:
            raise ValueError("Unconfigured document settings response must have null data")
        return self


class BrandingContext(BaseModel):
    business_name: str = ""
    branch_name: str = ""
    branch_code: str = ""
    address: str = ""
    country: str = ""
    state: str = ""
    city: str = ""
    pincode: str = ""
    phone: str = ""
    email: str = ""
    website: str = ""
    gstin: str = ""
    pan_number: str = ""
    cin_number: str = ""
    fssai_license: str = ""
    currency: str = "INR"
    currency_symbol: str = "₹"
    timezone: str = "Asia/Kolkata"
    date_format: str = "DD/MM/YYYY"
    time_format: str = "12h"
    upi_id: str | None = None
    upi_payee_name: str | None = None
    bank_account_details: str = ""
    footer_text: str = ""
    terms_and_conditions: str = ""
    return_policy: str = ""
    invoice_prefix: str = "INV"
    bill_prefix: str = "BILL"
    padding_length: int = 6
    invoice_start_number: int = 1
    sequence_reset_frequency: str = "yearly"
    document_template: str = "modern"
    primary_color: str = "#1E3A8A"
    secondary_color: str = "#059669"
    show_gstin: bool = True
    show_qr: bool = True
    show_signature: bool = False
    show_payment_details: bool = True
    show_footer: bool = True
    footer_title: str = ""
    footer_message: str = ""
    signature_label: str = "Authorized Signatory"
    signatory_name: str = ""
    show_company_stamp: bool = False
    company_stamp_url: str | None = None
    show_page_number: bool = True
    show_powered_by: bool = True
    show_cashier_name: bool = True
    logo_url: str | None = None
    signature_image_url: str | None = None
    signature_url: str | None = None


# Alias for backward compatibility
DocumentSetting = BrandingContext


class DocumentSettingDeleteResponse(BaseModel):
    message: str = Field(..., description="Status message")


class DocumentLogoUploadResponse(BaseModel):
    message: str = Field(..., description="Status message")
    logo_url: str = Field(..., description="Uploaded logo URL")
    setting: DocumentSettingResponse


class DocumentLogoDeleteResponse(BaseModel):
    message: str = Field(..., description="Status message")
    setting: DocumentSettingResponse
