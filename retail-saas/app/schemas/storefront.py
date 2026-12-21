from datetime import datetime
import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from app.schemas.common import ListWithCountsResponse, TotalCountOnly


_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_GA_ID_RE = re.compile(r"^(?:G-[A-Z0-9]{4,20}|UA-\d{4,10}-\d{1,4})$")
_HEX_COLOR_RE = re.compile(r"^#([A-F0-9]{6}|[A-F0-9]{3})$")


def _clean_optional_str(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    stripped = str(v).strip()
    return stripped or None


def _validate_sf_phone(v: Optional[str], field_name: str = "Phone number") -> Optional[str]:
    cleaned_raw = _clean_optional_str(v)
    if cleaned_raw is None:
        return None
    compact = re.sub(r"[\s\-\(\)\.]+", "", cleaned_raw)
    if re.fullmatch(r"^(?:\+91|91|0)?[6-9]\d{9}$", compact):
        return cleaned_raw
    digits = re.sub(r"^(?:\+91|91|0)", "", compact)
    if digits.isdigit() and (8 <= len(digits) <= 11):
        return cleaned_raw
    raise ValueError(
        f"{field_name} must be a 10-digit Indian mobile number starting with 6-9, or a landline number with STD code"
    )


def _validate_sf_domain(v: Optional[str]) -> Optional[str]:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    val = cleaned.lower().rstrip(".")
    if "://" in val or "/" in val or not _HOSTNAME_RE.fullmatch(val):
        raise ValueError("custom_domain must be a valid hostname e.g. shop.example.com")
    return val


def _validate_sf_slug(v: Optional[str]) -> Optional[str]:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    val = cleaned.lower()
    if len(val) < 2 or len(val) > 100 or not _SLUG_RE.fullmatch(val):
        raise ValueError("url_slug/subdomain must be 2-100 lowercase alphanumeric characters or hyphens")
    return val


def _validate_sf_ga_id(v: Optional[str]) -> Optional[str]:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    val = cleaned.upper()
    if not _GA_ID_RE.fullmatch(val):
        raise ValueError("google_analytics_id must match format G-XXXXXXXXXX or UA-XXXXXX-X")
    return val


def _validate_sf_url_or_handle(v: Optional[str], field_name: str = "URL") -> Optional[str]:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    lower = cleaned.lower()
    if any(tok in lower for tok in ("javascript:", "<script", "</script", "onerror=", "onload=")):
        raise ValueError(f"{field_name} contains unsafe script content")
    if " " in cleaned:
        raise ValueError(f"{field_name} cannot contain spaces")
    if cleaned.startswith("@"):
        if not re.fullmatch(r"^@[A-Za-z0-9_.]{2,80}$", cleaned):
            raise ValueError(f"{field_name} handle must be alphanumeric with dots or underscores")
        return cleaned
    if re.match(r"^https?://", lower):
        if len(cleaned) < 10:
            raise ValueError(f"{field_name} must be a valid URL")
        return cleaned
    # Accept domain/path e.g. facebook.com/retailos
    if re.fullmatch(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[^\s]*)?$", cleaned):
        return cleaned
    raise ValueError(f"{field_name} must be a valid http(s) URL, domain/path, or @handle")


def _validate_sf_http_url(v: Optional[str], field_name: str = "URL") -> Optional[str]:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    lower = cleaned.lower()
    if any(tok in lower for tok in ("javascript:", "<script", "</script")):
        raise ValueError(f"{field_name} contains unsafe content")
    if not re.match(r"^(?:https?://|/)[^\s]+$", cleaned):
        raise ValueError(f"{field_name} must start with http://, https://, or /")
    return cleaned


def _validate_sf_hex(v: Optional[str], field_name: str = "Color") -> Optional[str]:
    cleaned = _clean_optional_str(v)
    if cleaned is None:
        return None
    if not _HEX_COLOR_RE.fullmatch(cleaned.upper()):
        raise ValueError(f"{field_name} must be a valid HEX color code e.g. #4F46E5")
    return cleaned


def _validate_page_text(v: Optional[str], field_name: str = "Content", max_len: int = 20000) -> Optional[str]:
    if v is None:
        return None
    stripped = v.strip()
    if not stripped:
        return None
    if len(stripped) > max_len:
        raise ValueError(f"{field_name} exceeds maximum length of {max_len} characters")
    lower = stripped.lower()
    if "<script" in lower or "javascript:" in lower:
        raise ValueError(f"{field_name} cannot contain executable script tags")
    return stripped


# ============================================================
# TAB 1: BRANDING
# ============================================================

class StorefrontBrandingSchema(BaseModel):
    store_name: str = Field(default="RetailOS Shop", description="Name of online storefront")
    tagline: Optional[str] = Field(default="Your trusted neighborhood store — now online", description="Tagline / motto")
    logo_url: Optional[str] = Field(default=None, description="URL/path to store logo")
    banner_url: Optional[str] = Field(default=None, description="URL/path to hero banner")
    favicon_url: Optional[str] = Field(default=None, description="URL/path to favicon")
    primary_color: str = Field(default="#4f46e5", description="Primary brand color (hex)")
    accent_color: str = Field(default="#10b981", description="Accent color (hex)")
    theme_name: str = Field(default="modern_light", description="Theme preset name")


# ============================================================
# TAB 2: SEO & DOMAIN
# ============================================================

class StorefrontSEODomainResponse(BaseModel):
    default_store_url: Optional[str] = Field(default="retailos-shop.mystore.in", description="Default subdomain URL")
    custom_domain: Optional[str] = Field(default=None, description="Custom domain like shop.yourdomain.com")
    url_slug: Optional[str] = Field(default="retailos-shop", description="URL path slug")
    subdomain: Optional[str] = Field(default=None, description="Public store subdomain")
    meta_title: Optional[str] = Field(default="RetailOS Shop | Quality Products Online", description="SEO meta title")
    meta_description: Optional[str] = Field(
        default="Shop the best products from RetailOS. Fast delivery, easy returns, and amazing deals every day.",
        description="SEO meta description",
    )
    keywords: Optional[str] = Field(
        default="retail, online store, groceries, electronics, fashion",
        description="Comma-separated SEO keywords",
    )
    og_image_url: Optional[str] = Field(default=None, description="Open Graph social share image URL")
    og_title: Optional[str] = Field(default=None, description="Open Graph social title")
    og_description: Optional[str] = Field(default=None, description="Open Graph social description")
    canonical_url: Optional[str] = Field(default=None, description="Canonical URL")
    robots_meta: Optional[str] = Field(default="index,follow", description="Robots directive e.g. index,follow")
    sitemap_enabled: bool = Field(default=True, description="Whether XML sitemap is enabled")
    domain_verified: bool = Field(default=False, description="Custom domain verification status")
    domain_verification_token: Optional[str] = Field(default=None, description="TXT record value for domain ownership")
    domain_verified_at: Optional[datetime] = Field(default=None, description="Timestamp when custom domain was verified")
    facebook_pixel_id: Optional[str] = Field(default=None, description="Meta / Facebook Pixel ID")
    google_analytics_id: Optional[str] = Field(default="G-XXXXXXXXXX", description="Google Analytics 4 Measurement ID")

    model_config = ConfigDict(from_attributes=True)


class StorefrontSEODomainUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    custom_domain: Optional[str] = Field(default=None, max_length=255)
    url_slug: Optional[str] = Field(default=None, max_length=100)
    subdomain: Optional[str] = Field(default=None, max_length=100)
    meta_title: Optional[str] = Field(default=None, max_length=255)
    meta_description: Optional[str] = Field(default=None, max_length=1000)
    keywords: Optional[str] = Field(default=None, max_length=500)
    og_image_url: Optional[str] = Field(default=None, max_length=500)
    og_title: Optional[str] = Field(default=None, max_length=255)
    og_description: Optional[str] = Field(default=None, max_length=1000)
    canonical_url: Optional[str] = Field(default=None, max_length=255)
    robots_meta: Optional[str] = Field(default=None, max_length=100)
    sitemap_enabled: Optional[bool] = None
    facebook_pixel_id: Optional[str] = Field(default=None, max_length=100)
    google_analytics_id: Optional[str] = Field(default=None, max_length=100)

    @field_validator("custom_domain")
    @classmethod
    def check_custom_domain(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_domain(v)

    @field_validator("url_slug", "subdomain")
    @classmethod
    def check_slug_fields(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_slug(v)

    @field_validator("google_analytics_id")
    @classmethod
    def check_ga(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_ga_id(v)

    @field_validator("og_image_url", "canonical_url")
    @classmethod
    def check_urls(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_http_url(v, "SEO URL")

    @field_validator("robots_meta")
    @classmethod
    def check_robots(cls, v: Optional[str]) -> Optional[str]:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        val = cleaned.lower().replace(" ", "")
        allowed = {"index,follow", "noindex,follow", "index,nofollow", "noindex,nofollow"}
        if val not in allowed:
            raise ValueError(f"robots_meta must be one of: {', '.join(sorted(allowed))}")
        return val


# ============================================================
# TAB 3: STORE PAGES
# ============================================================

class StorefrontPagesResponse(BaseModel):
    about_us: Optional[str] = Field(
        default="We are a trusted retail store committed to serving our community with quality products at fair prices.",
        description="About Us content",
    )
    contact_us: Optional[str] = Field(
        default="Reach out at our store or drop us a message. We're always happy to help!",
        description="Contact Us page content",
    )
    privacy_policy: Optional[str] = Field(
        default="Your privacy is important to us. We do not sell or share your personal data with third parties.",
        description="Privacy policy text",
    )
    terms_conditions: Optional[str] = Field(
        default="By using our store, you agree to our terms of service and return policy.",
        description="Terms and conditions text",
    )
    terms_and_conditions: Optional[str] = Field(
        default="By using our store, you agree to our terms of service and return policy.",
        description="Terms and conditions text (alias)",
    )
    return_policy: Optional[str] = Field(
        default="Returns are accepted within 7 days of delivery for damaged or incorrect items.",
        description="Return & refund policy text",
    )
    refund_policy: Optional[str] = Field(
        default="Returns are accepted within 7 days of delivery for damaged or incorrect items.",
        description="Return & refund policy text (alias)",
    )
    shipping_policy: Optional[str] = Field(default=None, description="Shipping policy text")
    faq: Optional[str] = Field(default=None, description="Frequently asked questions content")
    pages_publish_status: Optional[Dict[str, bool]] = Field(
        default=None,
        description="Published/draft status per standard page e.g. {'about_us': true, 'shipping_policy': false}",
    )

    model_config = ConfigDict(from_attributes=True)


class StorefrontPagesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    about_us: Optional[str] = None
    contact_us: Optional[str] = None
    privacy_policy: Optional[str] = None
    terms_conditions: Optional[str] = None
    terms_and_conditions: Optional[str] = None
    return_policy: Optional[str] = None
    refund_policy: Optional[str] = None
    shipping_policy: Optional[str] = None
    faq: Optional[str] = None
    pages_publish_status: Optional[Dict[str, bool]] = None

    @field_validator(
        "about_us",
        "contact_us",
        "privacy_policy",
        "terms_conditions",
        "terms_and_conditions",
        "return_policy",
        "refund_policy",
        "shipping_policy",
        "faq",
    )
    @classmethod
    def check_page_contents(cls, v: Optional[str]) -> Optional[str]:
        return _validate_page_text(v, "Page content")


# ============================================================
# TAB 4: CONTACT & SOCIAL
# ============================================================

class StorefrontContactSocialResponse(BaseModel):
    contact_email: Optional[EmailStr] = Field(default="support@retailos-shop.in", description="Support email")
    contact_phone: Optional[str] = Field(default="+91 9876543210", description="Store phone number")
    alternate_phone: Optional[str] = Field(default=None, description="Alternate phone number")
    whatsapp_number: Optional[str] = Field(default="+91 9876543210", description="WhatsApp contact number")
    address: Optional[str] = Field(default="123 MG Road, Bangalore, KA 560001", description="Physical store address")
    country: Optional[str] = Field(default=None, description="Country")
    state: Optional[str] = Field(default=None, description="State")
    city: Optional[str] = Field(default=None, description="City")
    pincode: Optional[str] = Field(default=None, description="PIN / ZIP code")
    google_maps_url: Optional[str] = Field(default=None, description="Google Maps location URL")
    business_hours: Optional[str] = Field(default=None, description="Store business hours")
    instagram_url: Optional[str] = Field(default="@retailos_shop", description="Instagram handle or URL")
    facebook_url: Optional[str] = Field(default="facebook.com/retailos", description="Facebook page or URL")
    twitter_url: Optional[str] = Field(default="@retailos", description="Twitter / X handle or URL")
    youtube_url: Optional[str] = Field(default=None, description="YouTube channel URL")
    linkedin_url: Optional[str] = Field(default=None, description="LinkedIn page URL")
    other_social_links: Optional[Dict[str, str]] = Field(default=None, description="Additional social links")

    model_config = ConfigDict(from_attributes=True)


class StorefrontContactSocialUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_email: Optional[EmailStr] = None
    contact_phone: Optional[str] = Field(default=None, max_length=25)
    alternate_phone: Optional[str] = Field(default=None, max_length=25)
    whatsapp_number: Optional[str] = Field(default=None, max_length=25)
    address: Optional[str] = Field(default=None, max_length=500)
    country: Optional[str] = Field(default=None, max_length=100)
    state: Optional[str] = Field(default=None, max_length=100)
    city: Optional[str] = Field(default=None, max_length=100)
    pincode: Optional[str] = Field(default=None, max_length=20)
    google_maps_url: Optional[str] = Field(default=None, max_length=500)
    business_hours: Optional[str] = Field(default=None, max_length=500)
    instagram_url: Optional[str] = Field(default=None, max_length=500)
    facebook_url: Optional[str] = Field(default=None, max_length=500)
    twitter_url: Optional[str] = Field(default=None, max_length=500)
    youtube_url: Optional[str] = Field(default=None, max_length=500)
    linkedin_url: Optional[str] = Field(default=None, max_length=500)
    other_social_links: Optional[Dict[str, str]] = None

    @field_validator("contact_phone", "alternate_phone", "whatsapp_number")
    @classmethod
    def check_phones(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_phone(v)

    @field_validator("instagram_url", "facebook_url", "twitter_url", "youtube_url", "linkedin_url")
    @classmethod
    def check_social_urls(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_url_or_handle(v, "Social link")

    @field_validator("google_maps_url")
    @classmethod
    def check_maps_url(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_http_url(v, "Google Maps URL")

    @field_validator("pincode")
    @classmethod
    def check_pincode(cls, v: Optional[str]) -> Optional[str]:
        cleaned = _clean_optional_str(v)
        if cleaned is None:
            return None
        if not re.fullmatch(r"^[A-Za-z0-9\-\s]{4,12}$", cleaned):
            raise ValueError("Invalid PIN / ZIP code")
        return cleaned

    @field_validator("other_social_links")
    @classmethod
    def check_other_socials(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if v is None:
            return None
        cleaned: Dict[str, str] = {}
        for k, link in v.items():
            key = (k or "").strip()[:50]
            if not key:
                raise ValueError("Social link platform key cannot be empty")
            validated = _validate_sf_url_or_handle(link, f"other_social_links[{key}]")
            if validated:
                cleaned[key] = validated
        return cleaned


# ============================================================
# TAB 5: ADVANCED SETTINGS (7 Switches)
# ============================================================

class StorefrontAdvancedSettingsResponse(BaseModel):
    enable_product_reviews: bool = Field(default=True, description="Allow customers to leave ratings and reviews")
    show_out_of_stock: bool = Field(default=True, description="Display products with zero stock as Out of Stock")
    guest_checkout: bool = Field(default=False, description="Allow customers to place orders without creating an account")
    wishlist_enabled: bool = Field(default=True, description="Enable customers to save products for later purchase")
    auto_sync_inventory: bool = Field(default=True, description="Automatically update online stock when POS sales occur")
    enable_coupons: bool = Field(default=True, description="Allow discount coupons and promo codes at checkout")
    gst_invoice_enabled: bool = Field(default=True, description="Automatically generate GST invoice for each online order")
    is_maintenance_mode: bool = Field(default=False, description="Put online storefront in maintenance mode")
    maintenance_mode: bool = Field(default=False, description="Alias for is_maintenance_mode")
    maintenance_message: Optional[str] = Field(
        default="We are currently performing maintenance. Please check back soon!",
        description="Public maintenance banner message",
    )
    facebook_pixel_id: Optional[str] = Field(default=None, description="Facebook Pixel ID")
    custom_css: Optional[str] = Field(default=None, description="Custom CSS injected on storefront")
    custom_js: Optional[str] = Field(default=None, description="Custom JS snippet for storefront")

    model_config = ConfigDict(from_attributes=True)


class StorefrontAdvancedSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enable_product_reviews: Optional[bool] = None
    show_out_of_stock: Optional[bool] = None
    guest_checkout: Optional[bool] = None
    wishlist_enabled: Optional[bool] = None
    auto_sync_inventory: Optional[bool] = None
    enable_coupons: Optional[bool] = None
    gst_invoice_enabled: Optional[bool] = None
    is_maintenance_mode: Optional[bool] = None
    maintenance_mode: Optional[bool] = None
    maintenance_message: Optional[str] = Field(default=None, max_length=500)
    facebook_pixel_id: Optional[str] = Field(default=None, max_length=100)
    custom_css: Optional[str] = Field(default=None, max_length=20000)
    custom_js: Optional[str] = Field(default=None, max_length=20000)


# ============================================================
# MASTER SETTINGS & TOGGLE SCHEMAS
# ============================================================

class StorefrontStatusToggleRequest(BaseModel):
    is_online: bool = Field(description="Set online store availability on or off")


class StorefrontSettingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_online: Optional[bool] = None

    # Branding
    store_name: Optional[str] = Field(default=None, max_length=255)
    tagline: Optional[str] = Field(default=None, max_length=500)
    logo_url: Optional[str] = Field(default=None, max_length=500)
    banner_url: Optional[str] = Field(default=None, max_length=500)
    favicon_url: Optional[str] = Field(default=None, max_length=500)
    primary_color: Optional[str] = Field(default=None, max_length=20)
    accent_color: Optional[str] = Field(default=None, max_length=20)
    theme_name: Optional[str] = Field(default=None, max_length=50)

    # SEO & Domain
    default_store_url: Optional[str] = Field(default=None, max_length=255)
    custom_domain: Optional[str] = Field(default=None, max_length=255)
    url_slug: Optional[str] = Field(default=None, max_length=100)
    subdomain: Optional[str] = Field(default=None, max_length=100)
    meta_title: Optional[str] = Field(default=None, max_length=255)
    meta_description: Optional[str] = Field(default=None, max_length=1000)
    meta_keywords: Optional[str] = Field(default=None, max_length=500)
    keywords: Optional[str] = Field(default=None, max_length=500)
    og_image_url: Optional[str] = Field(default=None, max_length=500)
    og_title: Optional[str] = Field(default=None, max_length=255)
    og_description: Optional[str] = Field(default=None, max_length=1000)
    canonical_url: Optional[str] = Field(default=None, max_length=255)
    robots_meta: Optional[str] = Field(default=None, max_length=100)
    sitemap_enabled: Optional[bool] = None
    google_analytics_id: Optional[str] = Field(default=None, max_length=100)

    # Store Pages
    about_us: Optional[str] = None
    contact_us: Optional[str] = None
    privacy_policy: Optional[str] = None
    terms_conditions: Optional[str] = None
    shipping_policy: Optional[str] = None
    return_policy: Optional[str] = None
    faq: Optional[str] = None
    pages_publish_status: Optional[Dict[str, bool]] = None

    # Contact & Social
    contact_email: Optional[EmailStr] = None
    contact_phone: Optional[str] = Field(default=None, max_length=25)
    alternate_phone: Optional[str] = Field(default=None, max_length=25)
    whatsapp_number: Optional[str] = Field(default=None, max_length=25)
    address: Optional[str] = Field(default=None, max_length=500)
    country: Optional[str] = Field(default=None, max_length=100)
    state: Optional[str] = Field(default=None, max_length=100)
    city: Optional[str] = Field(default=None, max_length=100)
    pincode: Optional[str] = Field(default=None, max_length=20)
    google_maps_url: Optional[str] = Field(default=None, max_length=500)
    business_hours: Optional[str] = Field(default=None, max_length=500)
    instagram_url: Optional[str] = Field(default=None, max_length=500)
    facebook_url: Optional[str] = Field(default=None, max_length=500)
    twitter_url: Optional[str] = Field(default=None, max_length=500)
    youtube_url: Optional[str] = Field(default=None, max_length=500)
    linkedin_url: Optional[str] = Field(default=None, max_length=500)
    other_social_links: Optional[Dict[str, str]] = None

    # Advanced Settings (Switches)
    enable_product_reviews: Optional[bool] = None
    show_out_of_stock: Optional[bool] = None
    guest_checkout: Optional[bool] = None
    wishlist_enabled: Optional[bool] = None
    auto_sync_inventory: Optional[bool] = None
    enable_coupons: Optional[bool] = None
    gst_invoice_enabled: Optional[bool] = None

    facebook_pixel_id: Optional[str] = Field(default=None, max_length=100)
    custom_css: Optional[str] = Field(default=None, max_length=20000)
    custom_js: Optional[str] = Field(default=None, max_length=20000)
    is_maintenance_mode: Optional[bool] = None
    maintenance_mode: Optional[bool] = None
    maintenance_message: Optional[str] = Field(default=None, max_length=500)
    terms_and_conditions: Optional[str] = None
    refund_policy: Optional[str] = None

    @field_validator("primary_color", "accent_color")
    @classmethod
    def check_colors(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_hex(v)

    @field_validator("custom_domain")
    @classmethod
    def check_custom_domain(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_domain(v)

    @field_validator("url_slug", "subdomain")
    @classmethod
    def check_slugs(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_slug(v)

    @field_validator("google_analytics_id")
    @classmethod
    def check_ga(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_ga_id(v)

    @field_validator("contact_phone", "alternate_phone", "whatsapp_number")
    @classmethod
    def check_phones(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_phone(v)

    @field_validator("instagram_url", "facebook_url", "twitter_url", "youtube_url", "linkedin_url")
    @classmethod
    def check_socials(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_url_or_handle(v, "Social link")

    @field_validator("og_image_url", "canonical_url", "google_maps_url")
    @classmethod
    def check_urls(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_http_url(v)


class StorefrontSettingResponse(BaseModel):
    id: Optional[int] = None
    tenant_id: int
    store_id: Optional[int] = None
    is_online: bool = True

    # Branding
    store_name: str = "RetailOS Shop"
    tagline: Optional[str] = "Your trusted neighborhood store — now online"
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    favicon_url: Optional[str] = None
    primary_color: str = "#4f46e5"
    accent_color: str = "#10b981"
    theme_name: str = "modern_light"

    # SEO & Domain
    default_store_url: Optional[str] = "retailos-shop.mystore.in"
    custom_domain: Optional[str] = None
    url_slug: Optional[str] = "retailos-shop"
    subdomain: Optional[str] = None
    meta_title: Optional[str] = "RetailOS Shop | Quality Products Online"
    meta_description: Optional[str] = "Shop the best products from RetailOS. Fast delivery, easy returns, and amazing deals every day."
    keywords: Optional[str] = "retail, online store, groceries, electronics, fashion"
    meta_keywords: Optional[str] = "retail, online store, groceries, electronics, fashion"
    og_image_url: Optional[str] = None
    og_title: Optional[str] = None
    og_description: Optional[str] = None
    canonical_url: Optional[str] = None
    robots_meta: Optional[str] = "index,follow"
    sitemap_enabled: bool = True
    domain_verified: bool = False
    domain_verification_token: Optional[str] = None
    domain_verified_at: Optional[datetime] = None
    google_analytics_id: Optional[str] = "G-XXXXXXXXXX"

    # Store Pages
    about_us: Optional[str] = "We are a trusted retail store committed to serving our community with quality products at fair prices."
    contact_us: Optional[str] = "Reach out at our store or drop us a message. We're always happy to help!"
    privacy_policy: Optional[str] = "Your privacy is important to us. We do not sell or share your personal data with third parties."
    terms_conditions: Optional[str] = "By using our store, you agree to our terms of service and return policy."
    shipping_policy: Optional[str] = None
    return_policy: Optional[str] = "Returns are accepted within 7 days of delivery for damaged or incorrect items."
    faq: Optional[str] = None
    pages_publish_status: Optional[Dict[str, bool]] = None

    # Contact & Social
    contact_email: Optional[EmailStr] = "support@retailos-shop.in"
    contact_phone: Optional[str] = "+91 9876543210"
    alternate_phone: Optional[str] = None
    whatsapp_number: Optional[str] = "+91 9876543210"
    address: Optional[str] = "123 MG Road, Bangalore, KA 560001"
    country: Optional[str] = None
    state: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None
    google_maps_url: Optional[str] = None
    business_hours: Optional[str] = None
    instagram_url: Optional[str] = "@retailos_shop"
    facebook_url: Optional[str] = "facebook.com/retailos"
    twitter_url: Optional[str] = "@retailos"
    youtube_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    other_social_links: Optional[Dict[str, str]] = None

    # Advanced Settings (Switches)
    enable_product_reviews: bool = True
    show_out_of_stock: bool = True
    guest_checkout: bool = False
    wishlist_enabled: bool = True
    auto_sync_inventory: bool = True
    enable_coupons: bool = True
    gst_invoice_enabled: bool = True

    facebook_pixel_id: Optional[str] = None
    custom_css: Optional[str] = None
    custom_js: Optional[str] = None
    is_maintenance_mode: bool = False
    maintenance_mode: bool = False
    maintenance_message: Optional[str] = "We are currently performing maintenance. Please check back soon!"
    terms_and_conditions: Optional[str] = None
    refund_policy: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class StorefrontCustomPageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=2, max_length=200)
    slug: Optional[str] = Field(default=None, max_length=120)
    content: Optional[str] = Field(default=None, max_length=20000)
    is_published: bool = True
    display_order: int = Field(default=0, ge=0, le=9999)

    @field_validator("slug")
    @classmethod
    def check_page_slug(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_slug(v)

    @field_validator("content")
    @classmethod
    def check_page_content(cls, v: Optional[str]) -> Optional[str]:
        return _validate_page_text(v, "Custom page content")


class StorefrontCustomPageUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None, min_length=2, max_length=200)
    slug: Optional[str] = Field(default=None, max_length=120)
    content: Optional[str] = Field(default=None, max_length=20000)
    is_published: Optional[bool] = None
    display_order: Optional[int] = Field(default=None, ge=0, le=9999)

    @field_validator("slug")
    @classmethod
    def check_page_slug(cls, v: Optional[str]) -> Optional[str]:
        return _validate_sf_slug(v)

    @field_validator("content")
    @classmethod
    def check_page_content(cls, v: Optional[str]) -> Optional[str]:
        return _validate_page_text(v, "Custom page content")


class StorefrontCustomPageResponse(BaseModel):
    id: int
    tenant_id: int
    store_id: Optional[int] = None
    title: str
    slug: str
    content: Optional[str] = None
    is_published: bool = True
    display_order: int = 0
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PublicStorefrontSettingResponse(BaseModel):
    """Sanitized public storefront payload (excludes tenant_id, custom_js, internal switches)."""

    store_id: Optional[int] = None
    store_code: Optional[str] = None
    is_online: bool = True
    is_maintenance_mode: bool = False
    maintenance_message: Optional[str] = None

    store_name: str = "RetailOS Shop"
    tagline: Optional[str] = None
    logo_url: Optional[str] = None
    banner_url: Optional[str] = None
    favicon_url: Optional[str] = None
    primary_color: str = "#4f46e5"
    accent_color: str = "#10b981"
    theme_name: str = "modern_light"

    default_store_url: Optional[str] = None
    custom_domain: Optional[str] = None
    url_slug: Optional[str] = None
    subdomain: Optional[str] = None
    meta_title: Optional[str] = None
    meta_description: Optional[str] = None
    keywords: Optional[str] = None
    og_image_url: Optional[str] = None
    og_title: Optional[str] = None
    og_description: Optional[str] = None
    canonical_url: Optional[str] = None
    robots_meta: Optional[str] = "index,follow"
    google_analytics_id: Optional[str] = None

    about_us: Optional[str] = None
    contact_us: Optional[str] = None
    privacy_policy: Optional[str] = None
    terms_conditions: Optional[str] = None
    shipping_policy: Optional[str] = None
    return_policy: Optional[str] = None
    faq: Optional[str] = None

    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    alternate_phone: Optional[str] = None
    whatsapp_number: Optional[str] = None
    address: Optional[str] = None
    country: Optional[str] = None
    state: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None
    google_maps_url: Optional[str] = None
    business_hours: Optional[str] = None
    instagram_url: Optional[str] = None
    facebook_url: Optional[str] = None
    twitter_url: Optional[str] = None
    youtube_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    other_social_links: Optional[Dict[str, str]] = None

    enable_product_reviews: bool = True
    show_out_of_stock: bool = True
    guest_checkout: bool = False
    wishlist_enabled: bool = True
    enable_coupons: bool = True
    custom_css: Optional[str] = None

    currency: str = "INR"
    currency_symbol: str = "₹"
    timezone: str = "Asia/Kolkata"
    upi_configured: bool = False
    upi_id: Optional[str] = None
    upi_payee_name: Optional[str] = None
    custom_pages: List[StorefrontCustomPageResponse] = Field(default_factory=list)


class StorefrontUploadResponse(BaseModel):
    asset_type: str = "logo"
    url: str
    message: str = "Asset uploaded successfully"
    logo_url: Optional[str] = None
    setting: Optional[Any] = None


class StorefrontAssetDeleteResponse(BaseModel):
    success: bool = True
    asset_type: str
    message: str
    url: Optional[str] = None


class StorefrontDomainVerifyResponse(BaseModel):
    store_id: Optional[int] = None
    custom_domain: Optional[str] = None
    verification_status: Literal["verified", "pending", "failed"]
    txt_record_name: str
    txt_record_value: str
    verified_at: Optional[datetime] = None
    message: str


class DocumentSequenceItem(BaseModel):
    series_key: str
    period_key: int
    last_number: int


class DocumentSequenceStatusResponse(BaseModel):
    store_id: Optional[int] = None
    invoice_prefix: str = "INV"
    bill_prefix: str = "BILL"
    padding_length: int = 6
    invoice_start_number: int = 1
    sequence_reset_frequency: str = "yearly"
    sequences: List[DocumentSequenceItem] = Field(default_factory=list)


# ============================================================
# CUSTOMER STOREFRONT & SHOPPING SCHEMAS
# ============================================================

from datetime import date, datetime
from decimal import Decimal
from typing import List, Literal
from pydantic import ConfigDict
from app.schemas._decimal import QuantityDecimal
from app.utils.validators import validate_decimal_quantity_input


class StorefrontCategoryItem(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    parent_id: Optional[int] = None
    parent_name: Optional[str] = None
    subcategory_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class StorefrontCategoryCounts(TotalCountOnly):
    categories_count: int = 0
    subcategories_count: int = 0


class StorefrontCategoryListResponse(ListWithCountsResponse[StorefrontCategoryItem, StorefrontCategoryCounts]):
    categories: list[StorefrontCategoryItem] = Field(default_factory=list)
    subcategories: list[StorefrontCategoryItem] = Field(default_factory=list)


class StorefrontProductItem(BaseModel):
    id: int
    name: str
    sku: str
    price: Decimal
    mrp: Decimal
    unit: str = "pcs"
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    in_stock: bool = True
    stock_quantity: QuantityDecimal = Decimal("0")
    image_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class StorefrontProductDetailResponse(BaseModel):
    id: int
    name: str
    sku: str
    barcode: Optional[str] = None
    description: Optional[str] = None
    price: Decimal
    mrp: Decimal
    unit: str = "pcs"
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    in_stock: bool = True
    stock_quantity: QuantityDecimal = Decimal("0")
    image_url: Optional[str] = None
    images: List[str] = []

    model_config = ConfigDict(from_attributes=True)


class StorefrontProductCounts(BaseModel):
    total: int = 0
    in_stock: int = 0
    out_of_stock: int = 0


class StorefrontProductListResponse(BaseModel):
    items: List[StorefrontProductItem]
    total: int
    page: int
    page_size: int
    total_pages: int = 1
    counts: StorefrontProductCounts = Field(default_factory=StorefrontProductCounts)


class StorefrontCartItemRequest(BaseModel):
    product_id: int = Field(..., gt=0, description="Product ID to add")
    quantity: Decimal = Field(default=Decimal("1"), gt=0, le=100, description="Quantity")

    @field_validator("quantity", mode="before")
    @classmethod
    def validate_quantity(cls, value: Any) -> Decimal:
        return validate_decimal_quantity_input(
            value,
            field_name="Quantity",
            allow_zero=False,
            max_decimal_places=3,
            max_value=Decimal("100"),
        )


class StorefrontCartItemUpdate(BaseModel):
    quantity: Decimal = Field(..., ge=0, le=100, description="New quantity (0 removes item)")

    @field_validator("quantity", mode="before")
    @classmethod
    def validate_quantity(cls, value: Any) -> Decimal:
        return validate_decimal_quantity_input(
            value,
            field_name="Quantity",
            allow_zero=True,
            max_decimal_places=3,
            max_value=Decimal("100"),
        )


class StorefrontCartItemResponse(BaseModel):
    product_id: int
    name: str
    unit_price: Decimal
    quantity: QuantityDecimal
    total_price: Decimal
    unit: str = "pcs"
    image_url: Optional[str] = None


class StorefrontCartResponse(BaseModel):
    items: List[StorefrontCartItemResponse] = []
    subtotal: Decimal = Decimal("0.00")
    discount_amount: Decimal = Decimal("0.00")
    tax_amount: Decimal = Decimal("0.00")
    total_amount: Decimal = Decimal("0.00")
    total_items: QuantityDecimal = Decimal("0")


class StorefrontCheckoutRequest(BaseModel):
    store_id: Optional[int] = Field(
        default=None,
        description="Preferred store branch outlet ID for fulfillment (defaults to main store)",
    )
    delivery_type: Literal["delivery", "pickup"] = Field(
        default="delivery",
        description="Delivery type: 'delivery' (Home Delivery) or 'pickup' (Store Pickup)",
    )
    delivery_address: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Delivery address (defaults to customer address if omitted)",
    )
    payment_method: Literal["cod", "upi", "wallet"] = Field(
        default="cod",
        description="Payment mode: 'cod' (Cash on Delivery), 'upi' (UPI payment), 'wallet' (Customer wallet)",
    )
    notes: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Special instructions or notes for the store",
    )


class StorefrontCheckoutResponse(BaseModel):
    order_id: int
    order_number: str
    status: str
    total_amount: Decimal
    delivery_type: str
    payment_method: str
    payment_status: str
    message: str
    created_at: datetime


class StorefrontOrderCounts(BaseModel):
    total: int = 0
    pending: int = 0
    confirmed: int = 0
    processing: int = 0
    packed: int = 0
    dispatched: int = 0
    out_for_delivery: int = 0
    delivered: int = 0
    cancelled: int = 0


class StorefrontOrderSummary(BaseModel):
    id: int
    order_number: str
    status: str
    order_type: str
    total_amount: Decimal
    payment_method: Optional[str] = None
    payment_status: str
    items_count: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class StorefrontOrderTrackingItem(BaseModel):
    id: Optional[int] = None
    status: str
    remarks: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class StorefrontOrderDetailResponse(BaseModel):
    id: int
    order_number: str
    status: str
    subtotal: Decimal
    tax_amount: Decimal
    discount_amount: Decimal = Decimal("0.00")
    total_amount: Decimal
    payment_method: Optional[str] = None
    payment_status: str
    notes: Optional[str] = None
    delivery_address: Optional[str] = None
    created_at: datetime
    items: List[dict] = []
    tracking: List[StorefrontOrderTrackingItem] = []
    invoice_url: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class StorefrontOrderCancelRequest(BaseModel):
    reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Reason for cancellation (e.g. placed by mistake, wrong address, changed mind)",
    )


class StorefrontOrderCancelResponse(BaseModel):
    order_id: int
    order_number: str
    status: str = "cancelled"
    message: str = "Order cancelled successfully"
    refunded_to_wallet: bool = False
    refund_amount: Optional[Decimal] = None
    cancelled_at: datetime


class StorefrontCustomerProfileResponse(BaseModel):
    customer_id: int
    name: str
    phone: str
    email: Optional[str] = None
    address: Optional[str] = None
    birthday: Optional[date] = None
    loyalty_points: int = 0
    wallet_balance: Decimal = Decimal("0.00")
    outstanding_balance: Decimal = Decimal("0.00")
    credit_limit: Decimal = Decimal("0.00")
    status: str = "active"

    model_config = ConfigDict(from_attributes=True)


class StorefrontCustomerProfileUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=255, description="Full Name")
    email: Optional[EmailStr] = Field(None, description="Email Address")
    address: Optional[str] = Field(None, max_length=500, description="Delivery Address")
    birthday: Optional[date] = Field(None, description="Date of birth")

    @field_validator("birthday")
    @classmethod
    def validate_profile_birthday(cls, v: Optional[date]) -> Optional[date]:
        from app.schemas.customer import validate_birthday
        return validate_birthday(v)


class StorefrontFeedbackRequest(BaseModel):
    rating: int = Field(..., ge=1, le=5, description="Rating from 1 to 5 stars")
    feedback: Optional[str] = Field(None, max_length=1000, description="Feedback comment")
    invoice_id: Optional[int] = Field(None, description="Optional invoice ID associated with this feedback")


class StorefrontReferralRequest(BaseModel):
    referred_name: str = Field(..., min_length=2, max_length=100, description="Friend's full name")
    referred_phone: str = Field(..., min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$", description="Friend's 10-digit mobile number")


class StorefrontNotificationItem(BaseModel):
    id: int
    type: str = "ORDER"
    message: str
    status: str = "SENT"
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class StorefrontNotificationListResponse(BaseModel):
    items: List[StorefrontNotificationItem] = []
    total: int = 0
