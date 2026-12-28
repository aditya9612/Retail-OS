from datetime import date, datetime
from decimal import Decimal
import io
import json
from pathlib import Path
import uuid
from typing import Dict, List, Optional
from PIL import Image, UnidentifiedImageError
from sqlalchemy import func
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.exceptions import AppException, ConflictException, ForbiddenException, NotFoundException
from app.core.logger import logger
from app.core.redis_client import get_redis
from app.models.category import Category
from app.models.customer import Customer
from app.models.inventory import Inventory, StockMovement
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.order_item_batch_allocation import OrderItemBatchAllocation
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.store import Store
from app.models.storefront_setting import StorefrontSetting
from app.models.user import User
from app.utils.constants import StockMovementType
from app.utils.helpers import cache_delete_pattern
from app.utils.gst_engine import calculate_line_tax, resolve_gst_rate
from app.utils.validators import validate_quantity_for_uom
from app.repositories.storefront_repo import StorefrontRepository
from app.schemas.storefront import (
    PublicStorefrontSettingResponse,
    StorefrontAdvancedSettingsResponse,
    StorefrontAdvancedSettingsUpdate,
    StorefrontAssetDeleteResponse,
    StorefrontCartItemResponse,
    StorefrontCartResponse,
    StorefrontCategoryCounts,
    StorefrontCategoryItem,
    StorefrontCategoryListResponse,
    StorefrontCheckoutRequest,
    StorefrontCheckoutResponse,
    StorefrontContactSocialResponse,
    StorefrontContactSocialUpdate,
    StorefrontCustomPageCreate,
    StorefrontCustomPageResponse,
    StorefrontCustomPageUpdate,
    StorefrontCustomerProfileResponse,
    StorefrontCustomerProfileUpdate,
    StorefrontDomainVerifyResponse,
    StorefrontFeedbackRequest,
    StorefrontNotificationItem,
    StorefrontNotificationListResponse,
    StorefrontOrderCancelRequest,
    StorefrontOrderCancelResponse,
    StorefrontOrderDetailResponse,
    StorefrontOrderSummary,
    StorefrontOrderTrackingItem,
    StorefrontPagesResponse,
    StorefrontPagesUpdate,
    StorefrontProductDetailResponse,
    StorefrontProductItem,
    StorefrontProductListResponse,
    StorefrontReferralRequest,
    StorefrontSEODomainResponse,
    StorefrontSEODomainUpdate,
    StorefrontSettingResponse,
    StorefrontSettingUpdate,
    StorefrontUploadResponse,
)

ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".ico", ".webp"}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB
UPLOAD_DIR = Path("uploads/storefront")


def _validate_image_binary(ext: str, content: bytes) -> None:
    """Verify magic bytes and image header integrity to prevent XSS / spoofed binaries."""
    if not content:
        raise AppException("Uploaded file is empty")
    if ext == ".png" and not (
        content.startswith(b"\x89PNG\r\n\x1a\n") and b"IHDR" in content[:32] and b"IEND" in content[-16:]
    ):
        raise AppException("Invalid PNG file header")
    if ext in {".jpg", ".jpeg"} and not content.startswith(b"\xff\xd8\xff"):
        raise AppException("Invalid JPEG file header")
    if ext == ".webp" and not (len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"):
        raise AppException("Invalid WEBP file header")
    if ext == ".ico" and not (
        content.startswith(b"\x00\x00\x01\x00") or content.startswith(b"\x89PNG\r\n\x1a\n")
    ):
        raise AppException("Invalid ICO file header")

    try:
        with Image.open(io.BytesIO(content)) as img:
            _ = img.size
            if img.format is None:
                raise AppException("Uploaded file is corrupted or not a valid image")
    except (UnidentifiedImageError, Exception) as exc:
        if isinstance(exc, AppException):
            raise
        raise AppException("Uploaded file is corrupted or not a valid image") from exc


class StorefrontService:
    _local_cart_store: Dict[str, dict] = {}

    def __init__(self, db: Session):
        self.db = db
        self.repo = StorefrontRepository(db)
        try:
            self.redis = get_redis()
        except Exception:
            self.redis = None

    # --- Master All-in-One Settings ---
    def get_settings(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> StorefrontSettingResponse:
        setting = self.repo.get_settings(tenant_id, store_id)
        res = StorefrontSettingResponse.model_validate(setting)
        if setting.meta_keywords:
            res.keywords = setting.meta_keywords
        return res

    def update_settings(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontSettingUpdate,
    ) -> StorefrontSettingResponse:
        setting = self.repo.update_settings(tenant_id, store_id, data)
        res = StorefrontSettingResponse.model_validate(setting)
        if setting.meta_keywords:
            res.keywords = setting.meta_keywords
        return res

    def toggle_online_status(
        self,
        tenant_id: int,
        store_id: Optional[int],
        is_online: bool,
    ) -> StorefrontSettingResponse:
        setting = self.repo.toggle_online_status(tenant_id, store_id, is_online)
        return StorefrontSettingResponse.model_validate(setting)

    def _serialize_seo_domain(self, setting: StorefrontSetting) -> StorefrontSEODomainResponse:
        return StorefrontSEODomainResponse(
            default_store_url=setting.default_store_url or f"{setting.url_slug or 'retailos-shop'}.mystore.in",
            custom_domain=setting.custom_domain,
            url_slug=setting.url_slug,
            subdomain=setting.subdomain,
            meta_title=setting.meta_title,
            meta_description=setting.meta_description,
            keywords=setting.meta_keywords,
            og_image_url=setting.og_image_url,
            og_title=setting.og_title,
            og_description=setting.og_description,
            canonical_url=setting.canonical_url,
            robots_meta=setting.robots_meta or "index,follow",
            sitemap_enabled=setting.sitemap_enabled if setting.sitemap_enabled is not None else True,
            domain_verified=bool(setting.domain_verified),
            domain_verification_token=setting.domain_verification_token,
            domain_verified_at=setting.domain_verified_at,
            facebook_pixel_id=setting.facebook_pixel_id,
            google_analytics_id=setting.google_analytics_id,
        )

    # --- Tab 2: SEO & Domain ---
    def get_seo_domain(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> StorefrontSEODomainResponse:
        setting = self.repo.get_settings(tenant_id, store_id)
        return self._serialize_seo_domain(setting)

    def update_seo_domain(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontSEODomainUpdate,
    ) -> StorefrontSEODomainResponse:
        raw_updates = data.model_dump(exclude_unset=True)
        if "keywords" in raw_updates:
            raw_updates["meta_keywords"] = raw_updates.pop("keywords")
        update_data = StorefrontSettingUpdate(**raw_updates)
        setting = self.repo.update_settings(tenant_id, store_id, update_data)
        return self._serialize_seo_domain(setting)

    def verify_custom_domain(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        *,
        dns_txt_records: Optional[list[str]] = None,
    ) -> StorefrontDomainVerifyResponse:
        setting = self.repo._get_or_create_exact_store_settings(tenant_id, store_id)
        if not setting.custom_domain:
            raise AppException("Please configure custom_domain before requesting DNS verification")

        if not setting.domain_verification_token:
            setting.domain_verification_token = f"retailos-verify={uuid.uuid4().hex[:20]}"
            self.db.commit()
            self.db.refresh(setting)

        txt_name = f"_retailos-verify.{setting.custom_domain}"
        txt_value = setting.domain_verification_token

        verified = False
        if dns_txt_records is not None:
            verified = any(txt_value == rec.strip() for rec in dns_txt_records)
        else:
            try:
                import dns.resolver  # type: ignore
                answers = dns.resolver.resolve(txt_name, "TXT", lifetime=2.0)
                resolved_texts = ["".join(s.decode() if isinstance(s, bytes) else s for s in r.strings) for r in answers]
                verified = any(txt_value == rec.strip() for rec in resolved_texts)
            except Exception:
                verified = False

        if verified:
            setting.domain_verified = True
            setting.domain_verified_at = datetime.utcnow()
            status_val = "verified"
            msg = f"Custom domain '{setting.custom_domain}' ownership verified."
        else:
            setting.domain_verified = False
            setting.domain_verified_at = None
            status_val = "pending"
            msg = (
                f"Add TXT record '{txt_name}' with value '{txt_value}' at your DNS provider, "
                "then retry verification."
            )
        self.db.commit()
        self.db.refresh(setting)
        return StorefrontDomainVerifyResponse(
            store_id=setting.store_id,
            custom_domain=setting.custom_domain,
            verification_status=status_val,
            txt_record_name=txt_name,
            txt_record_value=txt_value,
            verified_at=setting.domain_verified_at,
            message=msg,
        )

    # --- Tab 3: Store Pages ---
    def get_pages(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> StorefrontPagesResponse:
        setting = self.repo.get_settings(tenant_id, store_id)
        return StorefrontPagesResponse.model_validate(setting)

    def update_pages(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontPagesUpdate,
    ) -> StorefrontPagesResponse:
        raw_updates = data.model_dump(exclude_unset=True)
        if "terms_and_conditions" in raw_updates and "terms_conditions" not in raw_updates:
            raw_updates["terms_conditions"] = raw_updates.pop("terms_and_conditions")
        else:
            raw_updates.pop("terms_and_conditions", None)
        if "refund_policy" in raw_updates and "return_policy" not in raw_updates:
            raw_updates["return_policy"] = raw_updates.pop("refund_policy")
        else:
            raw_updates.pop("refund_policy", None)

        update_data = StorefrontSettingUpdate(**raw_updates)
        setting = self.repo.update_settings(tenant_id, store_id, update_data)
        return StorefrontPagesResponse.model_validate(setting)

    # --- Custom Pages CRUD ---
    def list_custom_pages(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        *,
        published_only: bool = False,
    ) -> List[StorefrontCustomPageResponse]:
        pages = self.repo.list_custom_pages(tenant_id, store_id, published_only=published_only)
        return [StorefrontCustomPageResponse.model_validate(p) for p in pages]

    def create_custom_page(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontCustomPageCreate,
    ) -> StorefrontCustomPageResponse:
        page = self.repo.create_custom_page(
            tenant_id=tenant_id,
            store_id=store_id,
            title=data.title,
            slug=data.slug,
            content=data.content,
            is_published=data.is_published,
            display_order=data.display_order,
        )
        return StorefrontCustomPageResponse.model_validate(page)

    def update_custom_page(
        self,
        tenant_id: int,
        store_id: Optional[int],
        page_id: int,
        data: StorefrontCustomPageUpdate,
    ) -> StorefrontCustomPageResponse:
        updates = data.model_dump(exclude_unset=True)
        page = self.repo.update_custom_page(tenant_id, store_id, page_id, updates)
        return StorefrontCustomPageResponse.model_validate(page)

    def delete_custom_page(
        self,
        tenant_id: int,
        store_id: Optional[int],
        page_id: int,
    ) -> None:
        self.repo.delete_custom_page(tenant_id, store_id, page_id)

    # --- Tab 4: Contact & Social ---
    def get_contact_social(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> StorefrontContactSocialResponse:
        setting = self.repo.get_settings(tenant_id, store_id)
        return StorefrontContactSocialResponse.model_validate(setting)

    def update_contact_social(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontContactSocialUpdate,
    ) -> StorefrontContactSocialResponse:
        raw_updates = data.model_dump(exclude_unset=True)
        update_data = StorefrontSettingUpdate(**raw_updates)
        setting = self.repo.update_settings(tenant_id, store_id, update_data)
        return StorefrontContactSocialResponse.model_validate(setting)

    # --- Tab 5: Advanced Settings ---
    def get_advanced_settings(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> StorefrontAdvancedSettingsResponse:
        setting = self.repo.get_settings(tenant_id, store_id)
        return StorefrontAdvancedSettingsResponse.model_validate(setting)

    def update_advanced_settings(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontAdvancedSettingsUpdate,
    ) -> StorefrontAdvancedSettingsResponse:
        raw_updates = data.model_dump(exclude_unset=True)
        if "maintenance_mode" in raw_updates and "is_maintenance_mode" not in raw_updates:
            raw_updates["is_maintenance_mode"] = raw_updates.pop("maintenance_mode")
        else:
            raw_updates.pop("maintenance_mode", None)
        update_data = StorefrontSettingUpdate(**raw_updates)
        setting = self.repo.update_settings(tenant_id, store_id, update_data)
        return StorefrontAdvancedSettingsResponse.model_validate(setting)

    # --- Asset Upload & Delete ---
    def upload_asset(
        self,
        tenant_id: int,
        store_id: Optional[int],
        asset_type: str,
        filename: str,
        content: bytes,
    ) -> StorefrontUploadResponse:
        clean_type = asset_type.strip().lower()
        if clean_type not in {"logo", "banner", "favicon", "og_image"}:
            raise AppException("Invalid asset_type. Allowed: logo, banner, favicon, og_image")

        if not filename:
            raise AppException("Filename cannot be empty")

        ext = Path(filename).suffix.lower()
        if ext == ".svg":
            raise AppException("SVG uploads are disabled for security. Allowed formats: PNG, JPG, JPEG, WEBP, ICO")
        if ext not in ALLOWED_EXTENSIONS:
            raise AppException(f"Unsupported file format '{ext}'. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}")

        if len(content) > MAX_FILE_SIZE:
            raise AppException("File size exceeds 5MB limit")

        _validate_image_binary(ext, content)

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        scope_prefix = f"store_{store_id}" if store_id is not None else "tenant"
        safe_filename = f"{clean_type}_{tenant_id}_{scope_prefix}_{uuid.uuid4().hex[:8]}{ext}"
        target_path = (UPLOAD_DIR / safe_filename).resolve()
        uploads_root = Path("uploads").resolve()
        if target_path != uploads_root and uploads_root not in target_path.parents:
            raise AppException("Invalid destination path")

        with open(target_path, "wb") as f:
            f.write(content)

        file_url = f"/uploads/storefront/{safe_filename}"
        self.repo.update_asset(tenant_id, store_id, clean_type, file_url)

        return StorefrontUploadResponse(
            asset_type=clean_type,
            url=file_url,
            message=f"{clean_type.capitalize()} uploaded and updated successfully",
        )

    def delete_asset(
        self,
        tenant_id: int,
        store_id: Optional[int],
        asset_type: str,
    ) -> StorefrontAssetDeleteResponse:
        clean_type = asset_type.strip().lower()
        if clean_type not in {"logo", "banner", "favicon", "og_image"}:
            raise AppException("Invalid asset_type. Allowed: logo, banner, favicon, og_image")
        self.repo.delete_asset(tenant_id, store_id, clean_type)
        return StorefrontAssetDeleteResponse(
            success=True,
            asset_type=clean_type,
            message=f"{clean_type.capitalize()} deleted successfully",
            url=None,
        )

    # --- Public Storefront Profile ---
    def get_public_storefront(
        self,
        tenant_id: Optional[int] = None,
        subdomain: Optional[str] = None,
        store_id: Optional[int] = None,
        custom_domain: Optional[str] = None,
    ) -> PublicStorefrontSettingResponse:
        resolved = self.repo.get_public_storefront(
            tenant_id=tenant_id,
            subdomain=subdomain,
            store_id=store_id,
            custom_domain=custom_domain,
        )
        if not resolved:
            raise NotFoundException("Online store not found or inactive")

        setting, store_obj = resolved
        if setting.is_online is False:
            raise ForbiddenException("This online store is currently offline")

        from app.services.document_settings_service import DocumentSettingsService
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=setting.tenant_id,
            store_id=setting.store_id or (store_obj.id if store_obj else None),
        )
        custom_pages = self.repo.list_custom_pages(
            setting.tenant_id,
            setting.store_id,
            published_only=True,
        )
        return PublicStorefrontSettingResponse(
            store_id=setting.store_id or (store_obj.id if store_obj else None),
            store_code=store_obj.code if store_obj else None,
            is_online=bool(setting.is_online),
            is_maintenance_mode=bool(setting.is_maintenance_mode),
            maintenance_message=setting.maintenance_message,
            store_name=setting.store_name,
            tagline=setting.tagline,
            logo_url=setting.logo_url or branding.logo_url,
            banner_url=setting.banner_url,
            favicon_url=setting.favicon_url,
            primary_color=setting.primary_color,
            accent_color=setting.accent_color,
            theme_name=setting.theme_name,
            default_store_url=setting.default_store_url,
            custom_domain=setting.custom_domain,
            url_slug=setting.url_slug,
            subdomain=setting.subdomain,
            meta_title=setting.meta_title,
            meta_description=setting.meta_description,
            keywords=setting.meta_keywords,
            og_image_url=setting.og_image_url,
            og_title=setting.og_title,
            og_description=setting.og_description,
            canonical_url=setting.canonical_url,
            robots_meta=setting.robots_meta or "index,follow",
            google_analytics_id=setting.google_analytics_id,
            about_us=setting.about_us,
            contact_us=setting.contact_us,
            privacy_policy=setting.privacy_policy,
            terms_conditions=setting.terms_conditions,
            shipping_policy=setting.shipping_policy,
            return_policy=setting.return_policy,
            faq=setting.faq,
            contact_email=setting.contact_email,
            contact_phone=setting.contact_phone,
            alternate_phone=setting.alternate_phone,
            whatsapp_number=setting.whatsapp_number,
            address=setting.address or (store_obj.address if store_obj else None),
            country=setting.country,
            state=setting.state or (store_obj.state if store_obj else None),
            city=setting.city or (store_obj.city if store_obj else None),
            pincode=setting.pincode or (store_obj.pincode if store_obj else None),
            google_maps_url=setting.google_maps_url,
            business_hours=setting.business_hours,
            instagram_url=setting.instagram_url,
            facebook_url=setting.facebook_url,
            twitter_url=setting.twitter_url,
            youtube_url=setting.youtube_url,
            linkedin_url=setting.linkedin_url,
            other_social_links=setting.other_social_links,
            enable_product_reviews=bool(setting.enable_product_reviews),
            show_out_of_stock=bool(setting.show_out_of_stock),
            guest_checkout=bool(setting.guest_checkout),
            wishlist_enabled=bool(setting.wishlist_enabled),
            enable_coupons=bool(setting.enable_coupons),
            custom_css=setting.custom_css,
            currency=branding.currency,
            currency_symbol=branding.currency_symbol,
            timezone=branding.timezone,
            upi_configured=bool(branding.upi_id),
            upi_id=branding.upi_id,
            upi_payee_name=branding.upi_payee_name,
            custom_pages=[StorefrontCustomPageResponse.model_validate(p) for p in custom_pages],
        )

    def _cart_key(self, tenant_id: int, customer_id: int) -> str:
        return f"storefront:cart:{tenant_id}:{customer_id}"

    def _load_cart_data(self, tenant_id: int, customer_id: int) -> dict:
        key = self._cart_key(tenant_id, customer_id)
        if self.redis:
            try:
                raw = self.redis.get(key)
                if raw:
                    return json.loads(raw)
            except Exception:
                pass
        return StorefrontService._local_cart_store.get(key, {"items": {}})

    def _save_cart_data(self, tenant_id: int, customer_id: int, cart: dict) -> None:
        key = self._cart_key(tenant_id, customer_id)
        if self.redis:
            try:
                self.redis.setex(key, 86400 * 7, json.dumps(cart))
            except Exception:
                pass
        StorefrontService._local_cart_store[key] = cart

    # --------------------------------------------------------------------------
    # 1. Catalog & Categories
    # --------------------------------------------------------------------------

    def get_categories(self, tenant_id: int) -> List[StorefrontCategoryItem]:
        categories = (
            self.db.query(Category)
            .filter(Category.tenant_id == tenant_id, Category.is_active.is_(True))
            .order_by(Category.name.asc())
            .all()
        )
        name_by_id = {c.id: c.name for c in categories}
        missing_parent_ids = {
            c.parent_id
            for c in categories
            if c.parent_id is not None and c.parent_id not in name_by_id
        }
        if missing_parent_ids:
            for pid, pname in (
                self.db.query(Category.id, Category.name)
                .filter(Category.tenant_id == tenant_id, Category.id.in_(missing_parent_ids))
                .all()
            ):
                name_by_id[pid] = pname

        sub_counts: Dict[int, int] = {}
        for c in categories:
            if c.parent_id is not None:
                sub_counts[c.parent_id] = sub_counts.get(c.parent_id, 0) + 1

        return [
            StorefrontCategoryItem(
                id=c.id,
                name=c.name,
                description=c.description,
                parent_id=c.parent_id,
                parent_name=name_by_id.get(c.parent_id) if c.parent_id is not None else None,
                subcategory_count=sub_counts.get(c.id, 0),
            )
            for c in categories
        ]

    def get_categories_with_counts(self, tenant_id: int) -> dict:
        items = self.get_categories(tenant_id)
        root_categories = [item for item in items if item.parent_id is None]
        subcategories = [item for item in items if item.parent_id is not None]
        total = len(items)
        return {
            "success": True,
            "message": "Categories retrieved successfully" if items else "No categories found",
            "items": items,
            "categories": root_categories,
            "subcategories": subcategories,
            "total": total,
            "page": 1,
            "page_size": total,
            "total_pages": 1 if total > 0 else 0,
            "counts": {
                "total": total,
                "categories_count": len(root_categories),
                "subcategories_count": len(subcategories),
            },
        }

    def _resolve_active_storefront_setting(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> Optional[StorefrontSetting]:
        if store_id is not None:
            setting = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == tenant_id,
                    StorefrontSetting.store_id == store_id,
                )
                .order_by(StorefrontSetting.id.asc())
                .first()
            )
            if setting:
                return setting
        return (
            self.db.query(StorefrontSetting)
            .filter(
                StorefrontSetting.tenant_id == tenant_id,
                StorefrontSetting.store_id.is_(None),
            )
            .order_by(StorefrontSetting.id.asc())
            .first()
        )

    def get_products(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        category_id: Optional[int] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> StorefrontProductListResponse:
        if store_id is not None:
            valid_store = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id, Store.is_active.is_(True))
                .first()
            )
            if not valid_store:
                raise NotFoundException(f"Store #{store_id} not found or inactive")

        setting = self._resolve_active_storefront_setting(tenant_id, store_id)
        hide_out_of_stock = bool(store_id and setting is not None and setting.show_out_of_stock is False)

        query = self.db.query(Product).filter(
            Product.tenant_id == tenant_id,
            Product.is_active.is_(True),
        )

        if category_id:
            query = query.filter(Product.category_id == category_id)

        if search:
            search_clean = search.strip()
            query = query.filter(
                (Product.name.ilike(f"%{search_clean}%"))
                | (Product.barcode == search_clean)
                | (Product.sku.ilike(f"%{search_clean}%"))
            )

        base_query = query
        if hide_out_of_stock:
            inv_sub = (
                self.db.query(
                    Inventory.product_id.label("pid"),
                    func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000")).label("qty"),
                )
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store_id,
                )
                .group_by(Inventory.product_id)
                .subquery()
            )
            query = query.join(inv_sub, inv_sub.c.pid == Product.id).filter(inv_sub.c.qty > 0)

        total = query.count()
        products = (
            query.order_by(Product.name.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        # Map inventory stock if store_id provided
        stock_map = {}
        if store_id:
            p_ids = [p.id for p in products]
            if p_ids:
                inv_records = (
                    self.db.query(
                        Inventory.product_id,
                        func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000")),
                    )
                    .filter(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == store_id,
                        Inventory.product_id.in_(p_ids),
                        Inventory.batch_id.is_(None),
                    )
                    .group_by(Inventory.product_id)
                    .all()
                )
                for pid, qty in inv_records:
                    stock_map[pid] = Decimal(str(qty or 0))

        items = []
        for p in products:
            curr_stock = stock_map.get(p.id, Decimal("0.0000")) if store_id else 999
            selling_price = getattr(p, "selling_price", getattr(p, "price", Decimal("0.00")))
            mrp_val = getattr(p, "mrp", selling_price) or selling_price
            items.append(
                StorefrontProductItem(
                    id=p.id,
                    name=p.name,
                    sku=p.sku,
                    price=Decimal(str(selling_price)),
                    mrp=Decimal(str(mrp_val)),
                    unit=getattr(p, "unit", "pcs"),
                    category_id=p.category_id,
                    category_name=p.category.name if p.category else None,
                    in_stock=(Decimal(str(curr_stock)) > Decimal("0")),
                    stock_quantity=max(Decimal("0"), Decimal(str(curr_stock))),
                    image_url=p.image_url,
                )
            )

        from app.utils.pagination import compute_total_pages
        from app.schemas.storefront import StorefrontProductCounts

        if store_id:
            all_ids = [r[0] for r in query.with_entities(Product.id).all()]
            if all_ids:
                in_stock_count = (
                    self.db.query(func.count(func.distinct(Inventory.product_id)))
                    .filter(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == store_id,
                        Inventory.product_id.in_(all_ids),
                        Inventory.batch_id.is_(None),
                        Inventory.quantity > 0,
                    )
                    .scalar()
                    or 0
                )
            else:
                in_stock_count = 0
            out_of_stock_count = max(0, total - int(in_stock_count))
        else:
            in_stock_count = total
            out_of_stock_count = 0

        return StorefrontProductListResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=compute_total_pages(total, page_size),
            counts=StorefrontProductCounts(
                total=total,
                in_stock=int(in_stock_count),
                out_of_stock=int(out_of_stock_count),
            ),
        )

    def get_product_detail(
        self,
        tenant_id: int,
        product_id: int,
        store_id: Optional[int] = None,
    ) -> StorefrontProductDetailResponse:
        if store_id is not None:
            valid_store = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id, Store.is_active.is_(True))
                .first()
            )
            if not valid_store:
                raise NotFoundException(f"Store #{store_id} not found or inactive")

        product = (
            self.db.query(Product)
            .filter(
                Product.id == product_id,
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
            )
            .first()
        )
        if not product:
            raise NotFoundException(f"Product #{product_id} not found or inactive")

        curr_stock = 999
        if store_id:
            inv = (
                self.db.query(Inventory)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store_id,
                    Inventory.product_id == product.id,
                    Inventory.batch_id.is_(None),
                )
                .first()
            )
            curr_stock = inv.quantity if inv is not None else Decimal("0.0000")

        selling_price = getattr(product, "selling_price", getattr(product, "price", Decimal("0.00")))
        mrp_val = getattr(product, "mrp", selling_price) or selling_price

        image_urls = []
        if hasattr(product, "images") and product.images:
            image_urls = [img.image_url for img in product.images if getattr(img, "image_url", None)]
        if not image_urls and product.image_url:
            image_urls = [product.image_url]

        return StorefrontProductDetailResponse(
            id=product.id,
            name=product.name,
            sku=product.sku,
            barcode=getattr(product, "barcode", None),
            description=getattr(product, "description", None),
            price=Decimal(str(selling_price)),
            mrp=Decimal(str(mrp_val)),
            unit=getattr(product, "unit", "pcs"),
            category_id=product.category_id,
            category_name=product.category.name if product.category else None,
            in_stock=(Decimal(str(curr_stock)) > Decimal("0")),
            stock_quantity=max(Decimal("0"), Decimal(str(curr_stock))),
            image_url=product.image_url,
            images=image_urls,
        )

    # --------------------------------------------------------------------------
    # 2. Shopping Cart
    # --------------------------------------------------------------------------

    def get_cart(self, tenant_id: int, customer_id: int) -> StorefrontCartResponse:
        cart_data = self._load_cart_data(tenant_id, customer_id)
        raw_items = cart_data.get("items", {})

        cart_items: List[StorefrontCartItemResponse] = []
        subtotal = Decimal("0.00")
        tax_amount = Decimal("0.00")
        total_items = Decimal("0")

        if raw_items:
            product_ids = [int(pid) for pid in raw_items.keys()]
            products = (
                self.db.query(Product)
                .filter(Product.tenant_id == tenant_id, Product.id.in_(product_ids))
                .all()
            )
            prod_dict = {p.id: p for p in products}

            for pid_str, item_info in raw_items.items():
                pid = int(pid_str)
                product = prod_dict.get(pid)
                if not product or not product.is_active:
                    continue

                qty = Decimal(str(item_info.get("quantity", 1)))
                price = Decimal(str(product.selling_price))
                item_total = (price * qty).quantize(Decimal("0.01"))
                gst_rate = resolve_gst_rate(self.db, tenant_id, product)
                tax_info = calculate_line_tax(
                    quantity=qty,
                    unit_price=price,
                    discount=Decimal("0.00"),
                    gst_rate=gst_rate,
                    same_state=True,
                )

                cart_items.append(
                    StorefrontCartItemResponse(
                        product_id=product.id,
                        name=product.name,
                        unit_price=price,
                        quantity=qty,
                        total_price=item_total,
                        unit=getattr(product, "unit", "pcs"),
                        image_url=product.image_url,
                    )
                )
                subtotal += item_total
                tax_amount += tax_info["gst_amount"]
                total_items += qty

        total_amount = subtotal + tax_amount

        return StorefrontCartResponse(
            items=cart_items,
            subtotal=subtotal,
            discount_amount=Decimal("0.00"),
            tax_amount=tax_amount,
            total_amount=total_amount,
            total_items=total_items,
        )

    def add_to_cart(
        self,
        tenant_id: int,
        customer_id: int,
        product_id: int,
        quantity: Decimal | int = Decimal("1"),
    ) -> StorefrontCartResponse:
        product = (
            self.db.query(Product)
            .filter(
                Product.id == product_id,
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
            )
            .first()
        )
        if not product:
            raise NotFoundException(f"Product {product_id} not found or inactive")

        prod_unit = getattr(product, "unit", "pcs")
        try:
            qty_dec = validate_quantity_for_uom(
                quantity,
                unit=prod_unit,
                field_name="Quantity",
                allow_zero=False,
                max_decimal_places=3,
                max_value=Decimal("100"),
            )
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc

        cart_data = self._load_cart_data(tenant_id, customer_id)
        items = cart_data.setdefault("items", {})

        pid_str = str(product_id)
        current_qty = Decimal(str(items.get(pid_str, {}).get("quantity", 0)))
        new_qty = current_qty + qty_dec
        try:
            new_qty = validate_quantity_for_uom(
                new_qty,
                unit=prod_unit,
                field_name="Quantity",
                allow_zero=False,
                max_decimal_places=3,
                max_value=Decimal("100"),
            )
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc
        items[pid_str] = {"quantity": str(new_qty)}

        self._save_cart_data(tenant_id, customer_id, cart_data)
        return self.get_cart(tenant_id, customer_id)

    def update_cart_item(
        self,
        tenant_id: int,
        customer_id: int,
        product_id: int,
        quantity: Decimal | int,
    ) -> StorefrontCartResponse:
        cart_data = self._load_cart_data(tenant_id, customer_id)
        items = cart_data.setdefault("items", {})

        pid_str = str(product_id)
        qty_raw = Decimal(str(quantity))
        if qty_raw <= Decimal("0"):
            items.pop(pid_str, None)
        else:
            product = (
                self.db.query(Product)
                .filter(
                    Product.id == product_id,
                    Product.tenant_id == tenant_id,
                    Product.is_active.is_(True),
                )
                .first()
            )
            if not product:
                raise NotFoundException(f"Product {product_id} not found or inactive")
            try:
                qty_dec = validate_quantity_for_uom(
                    qty_raw,
                    unit=getattr(product, "unit", "pcs"),
                    field_name="Quantity",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("100"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc
            items[pid_str] = {"quantity": str(qty_dec)}

        self._save_cart_data(tenant_id, customer_id, cart_data)
        return self.get_cart(tenant_id, customer_id)

    def remove_from_cart(
        self,
        tenant_id: int,
        customer_id: int,
        product_id: int,
    ) -> StorefrontCartResponse:
        return self.update_cart_item(tenant_id, customer_id, product_id, quantity=0)

    def clear_cart(self, tenant_id: int, customer_id: int) -> None:
        key = self._cart_key(tenant_id, customer_id)
        if self.redis:
            try:
                self.redis.delete(key)
            except Exception:
                pass
        StorefrontService._local_cart_store.pop(key, None)

    # --------------------------------------------------------------------------
    # 3. Checkout & Order Placement
    # --------------------------------------------------------------------------

    def checkout(
        self,
        tenant_id: int,
        customer: Customer,
        payload: StorefrontCheckoutRequest,
    ) -> StorefrontCheckoutResponse:
        cart = self.get_cart(tenant_id, customer.id)
        if not cart.items:
            raise AppException("Your cart is empty. Please add items before checkout.")

        # Find store for this tenant (reject invalid explicit store_id instead of silent main-store fallback)
        store = None
        if getattr(payload, "store_id", None) is not None:
            store = (
                self.db.query(Store)
                .filter(Store.id == payload.store_id, Store.tenant_id == tenant_id, Store.is_active.is_(True))
                .first()
            )
            if not store:
                raise NotFoundException(f"Store outlet #{payload.store_id} not found or inactive")
        else:
            store = (
                self.db.query(Store)
                .filter(Store.tenant_id == tenant_id, Store.is_active.is_(True))
                .order_by(Store.is_main.desc(), Store.id.asc())
                .first()
            )
        if not store:
            raise NotFoundException("Store outlet not available for checkout")

        sf_setting = self._resolve_active_storefront_setting(tenant_id, store.id)
        if sf_setting is not None:
            if sf_setting.is_online is False:
                raise ForbiddenException("This online store is currently offline")
            if sf_setting.is_maintenance_mode:
                raise ForbiddenException(
                    sf_setting.maintenance_message or "Storefront is currently under maintenance"
                )
        gst_enabled = True if (sf_setting is None or sf_setting.gst_invoice_enabled) else False
        auto_sync_inv = True if (sf_setting is None or sf_setting.auto_sync_inventory) else False

        from app.services.batch_allocation_service import (
            BatchAllocationService,
            InsufficientStockException,
        )
        from app.services.inventory_service import InventoryService

        # Compute deterministic product list and requested totals
        requested_qty_by_product: dict[int, Decimal] = {}
        item_name_by_product: dict[int, str] = {}
        for item in cart.items:
            pid = int(item.product_id)
            requested_qty_by_product[pid] = requested_qty_by_product.get(pid, Decimal("0")) + Decimal(str(item.quantity))
            item_name_by_product.setdefault(pid, item.name)
        sorted_product_ids = sorted(requested_qty_by_product.keys())

        # Resolve delivery address and generate unique order number outside DB lock hold
        final_address = payload.delivery_address or customer.address or "Store Pickup Counter"
        order_uid = uuid.uuid4().hex[:6].upper()
        timestamp_str = datetime.utcnow().strftime("%y%m%d%H%M")
        order_number = f"ORD-ONL-{timestamp_str}-{order_uid}"

        inv_service = InventoryService(self.db)
        alloc_service = BatchAllocationService(self.db, user=None)

        try:
            # 1. Lock Product rows sorted deterministically by Product.id ASC
            product_rows = (
                self.db.query(Product)
                .filter(
                    Product.tenant_id == tenant_id,
                    Product.id.in_(sorted_product_ids),
                )
                .order_by(Product.id.asc())
                .with_for_update()
                .all()
            )
            today = date.today()
            prod_map = {p.id: p for p in product_rows}
            for pid in sorted_product_ids:
                prod = prod_map.get(pid)
                if not prod or not prod.is_active:
                    raise NotFoundException(
                        f"Product '{item_name_by_product.get(pid, pid)}' is no longer available"
                    )
                if (
                    bool(getattr(prod, "track_expiry", False))
                    and not bool(getattr(prod, "track_batch", False))
                ):
                    prod_exp = inv_service._coerce_date(getattr(prod, "expiry_date", None))
                    if prod_exp is not None and prod_exp < today:
                        raise AppException(
                            f"Product '{item_name_by_product.get(pid, pid)}' has expired"
                        )

            # Validate every cart item quantity against locked Product.unit before any stock/order/wallet mutations
            for item in cart.items:
                prod = prod_map.get(int(item.product_id))
                try:
                    validate_quantity_for_uom(
                        item.quantity,
                        unit=(getattr(prod, "unit", None) or "pcs") if prod else "pcs",
                        field_name=f"Quantity for '{item.name}'",
                        allow_zero=False,
                        max_decimal_places=3,
                        max_value=Decimal("100000"),
                    )
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

            # 2. Lock canonical Inventory rows (batch_id IS NULL) sorted consistently by (store_id, product_id, id)
            canonical_invs = (
                self.db.query(Inventory)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store.id,
                    Inventory.product_id.in_(sorted_product_ids),
                    Inventory.batch_id.is_(None),
                )
                .order_by(Inventory.store_id.asc(), Inventory.product_id.asc(), Inventory.id.asc())
                .with_for_update()
                .all()
            )
            inv_map: dict[int, Inventory] = {}
            for inv_row in canonical_invs:
                inv_map.setdefault(inv_row.product_id, inv_row)

            # 3. Lock eligible ProductBatch rows (for track_batch=True) in established service order
            #    and revalidate all stock availability & expiry while holding locks before creating the Order.
            tracked_product_ids = set()
            for pid in sorted_product_ids:
                inv = inv_map.get(pid)
                prod = prod_map.get(pid)
                req_qty = requested_qty_by_product[pid]
                item_name = item_name_by_product.get(pid, str(pid))
                is_batch = bool(prod is not None and getattr(prod, "track_batch", False))
                is_expiry = bool(prod is not None and getattr(prod, "track_expiry", False))

                if is_batch:
                    if inv is not None and Decimal(str(inv.quantity)) < req_qty:
                        raise InsufficientStockException(
                            f"Product '{item_name}' has insufficient stock in {store.name} "
                            f"(Available: {inv.quantity}, Requested: {req_qty:g})"
                        )
                    strategy = alloc_service._determine_strategy(prod, "AUTO")
                    batch_stmt = alloc_service._get_eligible_batches_query(
                        tenant_id=tenant_id,
                        store_id=store.id,
                        product_id=pid,
                        variant_id=None,
                        strategy=strategy,
                        for_update=True,
                    )
                    eligible_batches = self.db.execute(batch_stmt).scalars().all()
                    total_batch_avail = sum(
                        (Decimal(str(b.remaining_quantity)) for b in eligible_batches),
                        Decimal("0"),
                    )
                    if total_batch_avail < req_qty:
                        raise InsufficientStockException(
                            f"Product '{item_name}' has insufficient available batch stock in {store.name} "
                            f"(Available: {total_batch_avail}, Requested: {req_qty:g})"
                        )
                    tracked_product_ids.add(pid)
                else:
                    if inv is None:
                        raise InsufficientStockException(
                            f"Product '{item_name}' is out of stock in {store.name} "
                            f"(Available: 0, Requested: {req_qty:g})"
                        )
                    if is_expiry:
                        inv_exp = inv_service._coerce_date(getattr(inv, "expiry_date", None))
                        if inv_exp is not None and inv_exp < today:
                            raise AppException(
                                f"Product '{item_name}' stock in {store.name} has expired"
                            )
                    if Decimal(str(inv.quantity)) < req_qty:
                        raise AppException(
                            f"Product '{item_name}' has insufficient stock in {store.name} "
                            f"(Available: {inv.quantity}, Requested: {req_qty:g})"
                        )
                    tracked_product_ids.add(pid)

            # Resolve per-product intra-state GST taxes using locked Product records
            line_tax_map = {}
            order_cgst = Decimal("0.00")
            order_sgst = Decimal("0.00")
            order_igst = Decimal("0.00")
            order_tax = Decimal("0.00")
            for item in cart.items:
                prod = prod_map.get(item.product_id)
                gst_rate = resolve_gst_rate(self.db, tenant_id, prod) if (prod and gst_enabled) else Decimal("0.00")
                t_info = calculate_line_tax(
                    quantity=Decimal(item.quantity),
                    unit_price=item.unit_price,
                    discount=Decimal("0.00"),
                    gst_rate=gst_rate,
                    same_state=True,
                )
                line_tax_map[item.product_id] = t_info
                order_cgst += t_info["cgst_amount"]
                order_sgst += t_info["sgst_amount"]
                order_igst += t_info["igst_amount"]
                order_tax += t_info["gst_amount"]

            order_total = (cart.subtotal - cart.discount_amount + order_tax).quantize(Decimal("0.01"))

            # 4. Create Order and OrderItems
            order = Order(
                tenant_id=tenant_id,
                store_id=store.id,
                customer_id=customer.id,
                order_number=order_number,
                order_type="online",
                status="pending",
                subtotal=cart.subtotal,
                discount_amount=cart.discount_amount,
                cgst_amount=order_cgst,
                sgst_amount=order_sgst,
                igst_amount=order_igst,
                tax_amount=order_tax,
                round_off=Decimal("0.00"),
                total_amount=order_total,
                payment_method=payload.payment_method.upper(),
                payment_status="paid" if payload.payment_method == "wallet" else "pending",
                delivery_address=final_address,
                notes=f"Mode: {payload.delivery_type.capitalize()} | Address: {final_address} | {payload.notes or ''}".strip(),
            )
            self.db.add(order)
            self.db.flush()

            created_order_items = []
            for item in cart.items:
                t_info = line_tax_map[item.product_id]
                order_item = OrderItem(
                    order_id=order.id,
                    product_id=item.product_id,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    discount_amount=Decimal("0.00"),
                    cgst_amount=t_info["cgst_amount"],
                    sgst_amount=t_info["sgst_amount"],
                    igst_amount=t_info["igst_amount"],
                    tax_amount=t_info["gst_amount"],
                    total_amount=t_info["total_amount"],
                    notes=f"Online item: {item.name}",
                )
                self.db.add(order_item)
                created_order_items.append((order_item, item))
            self.db.flush()

            # Create Delivery and Tracking records
            try:
                from app.models.delivery import Delivery
                from app.models.order import OrderTracking
                delivery = Delivery(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    status="pending",
                )
                self.db.add(delivery)

                tracking = OrderTracking(
                    order_id=order.id,
                    status="pending",
                    remarks=f"Online order placed via Storefront ({payload.delivery_type.capitalize()})",
                )
                self.db.add(tracking)
            except OperationalError:
                raise
            except Exception as e:
                logger.warning(f"Delivery/Tracking record creation skipped: {e}")

            # 5. Deduct inventory stock in deterministic (store_id, product_id, order_item_id) order
            if tracked_product_ids and auto_sync_inv:
                from app.schemas.inventory import StockOutRequest

                sorted_pairs = sorted(
                    (
                        (oi, ci)
                        for oi, ci in created_order_items
                        if ci.product_id in tracked_product_ids
                    ),
                    key=lambda pair: (store.id, pair[1].product_id, pair[0].id or 0),
                )
                for order_item, item in sorted_pairs:
                    prod = prod_map.get(item.product_id)
                    if prod is not None and bool(getattr(prod, "track_batch", False)):
                        alloc_result = alloc_service.allocate(
                            tenant_id=tenant_id,
                            store_id=store.id,
                            product_id=item.product_id,
                            requested_quantity=Decimal(str(item.quantity)),
                            variant_id=getattr(order_item, "variant_id", None),
                            strategy="AUTO",
                            reference_id=order.id,
                            reference_type="ORDER",
                            notes=f"Online Storefront Checkout #{order.order_number}",
                            commit=False,
                        )
                        for alloc in alloc_result.allocations:
                            self.db.add(
                                OrderItemBatchAllocation(
                                    order_item_id=order_item.id,
                                    batch_id=alloc.batch_id,
                                    quantity=alloc.allocated_quantity,
                                    unit_cost=alloc.unit_cost,
                                )
                            )
                    else:
                        inv_service.stock_out(
                            tenant_id=tenant_id,
                            data=StockOutRequest(
                                store_id=store.id,
                                product_id=item.product_id,
                                quantity=item.quantity,
                                notes="Online Storefront Checkout",
                            ),
                            commit=False,
                        )

            # 6. Acquire CustomerWallet lock ONLY AFTER all stock, batch, and allocation locks
            if payload.payment_method == "wallet":
                from app.models.customer import CustomerWallet
                wallet_obj = (
                    self.db.query(CustomerWallet)
                    .filter(CustomerWallet.customer_id == customer.id)
                    .with_for_update()
                    .first()
                )
                wallet_bal = Decimal(str(getattr(wallet_obj, "current_balance", getattr(wallet_obj, "balance", 0)) or 0))
                if wallet_bal < cart.total_amount:
                    raise AppException(f"Insufficient wallet balance (Available: Rs.{wallet_bal}, Required: Rs.{cart.total_amount})")
                new_bal = wallet_bal - cart.total_amount
                if hasattr(wallet_obj, "current_balance"):
                    wallet_obj.current_balance = new_bal
                if hasattr(wallet_obj, "balance"):
                    wallet_obj.balance = new_bal

                if wallet_obj:
                    try:
                        from app.models.customer import WalletTransaction
                        wallet_tx = WalletTransaction(
                            wallet_id=wallet_obj.id,
                            transaction_type="DEBIT",
                            amount=order_total,
                            reference_no=order_number,
                            remarks=f"Payment for online order #{order_number}",
                        )
                        self.db.add(wallet_tx)
                    except OperationalError:
                        raise
                    except Exception as e:
                        logger.warning(f"Wallet transaction logging failed: {e}")

            self.db.commit()
            self.db.refresh(order)
        except OperationalError as exc:
            self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

        cache_delete_pattern(f"inventory:{tenant_id}:*")
        # Clear cart only after commit succeeds
        self.clear_cart(tenant_id, customer.id)

        try:
            from app.services.notification_events import emit_order_event
            emit_order_event(self.db, order=order, event_type="online_placed")
        except Exception:
            pass

        # Asynchronously send WhatsApp confirmation if configured
        try:
            from app.tasks.whatsapp_tasks import send_order_confirmation_task
            send_order_confirmation_task.delay(
                phone=customer.phone,
                order_number=order.order_number,
                total=str(order.total_amount),
                tenant_id=tenant_id,
                store_id=store.id,
                store_name=store.name,
            )
        except Exception as exc:
            logger.info("WhatsApp order confirmation queued/skipped: %s", exc)

        # Asynchronously send SMS order confirmation if enabled in SMS settings
        if customer.phone:
            try:
                from app.services.sms_service import SMSService

                if SMSService(self.db).is_automation_enabled(
                    tenant_id,
                    "auto_send_order_confirm",
                    store_id=store.id,
                ):
                    from app.tasks.sms_tasks import send_order_confirmation_sms_task

                    send_order_confirmation_sms_task.delay(
                        tenant_id=tenant_id,
                        store_id=store.id,
                        customer_id=customer.id,
                        order_id=order.id,
                        order_number=order.order_number,
                        total=str(order.total_amount),
                        phone=customer.phone,
                        store_name=store.name,
                    )
            except Exception as exc:
                logger.info("SMS order confirmation queued/skipped: %s", exc)

        return StorefrontCheckoutResponse(
            order_id=order.id,
            order_number=order.order_number,
            status=order.status,
            total_amount=order.total_amount,
            delivery_type=payload.delivery_type,
            payment_method=payload.payment_method,
            payment_status=order.payment_status,
            message="Order placed successfully! The store has received your order.",
            created_at=order.created_at or datetime.utcnow(),
        )

    # --------------------------------------------------------------------------
    # 4. Customer Orders & Self-Service
    # --------------------------------------------------------------------------

    def get_my_orders(
        self,
        tenant_id: int,
        customer_id: int,
    ) -> List[StorefrontOrderSummary]:
        orders = (
            self.db.query(Order)
            .filter(
                Order.tenant_id == tenant_id,
                Order.customer_id == customer_id,
            )
            .order_by(Order.id.desc())
            .all()
        )
        return [
            StorefrontOrderSummary(
                id=o.id,
                order_number=o.order_number,
                status=o.status,
                order_type=o.order_type,
                total_amount=o.total_amount,
                payment_method=o.payment_method,
                payment_status=o.payment_status,
                items_count=len(o.items) if o.items else 0,
                created_at=o.created_at or datetime.utcnow(),
            )
            for o in orders
        ]

    def get_my_orders_with_counts(
        self,
        tenant_id: int,
        customer_id: int,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        all_orders = self.get_my_orders(tenant_id, customer_id)
        total = len(all_orders)
        counts_map: dict[str, int] = {}
        for o in all_orders:
            st = str(o.status or "").lower()
            counts_map[st] = counts_map.get(st, 0) + 1

        offset = (page - 1) * page_size
        paged_items = all_orders[offset : offset + page_size]
        return {
            "success": True,
            "message": "Orders retrieved successfully" if paged_items else "No orders found",
            "items": paged_items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": {
                "total": total,
                "pending": counts_map.get("pending", 0),
                "confirmed": counts_map.get("confirmed", 0),
                "processing": counts_map.get("processing", 0),
                "packed": counts_map.get("packed", 0),
                "dispatched": counts_map.get("dispatched", 0),
                "out_for_delivery": counts_map.get("out_for_delivery", 0),
                "delivered": counts_map.get("delivered", 0),
                "cancelled": counts_map.get("cancelled", 0),
            },
        }

    def get_order_details(
        self,
        tenant_id: int,
        customer_id: int,
        order_id: int,
    ) -> StorefrontOrderDetailResponse:
        order = (
            self.db.query(Order)
            .filter(
                Order.id == order_id,
                Order.tenant_id == tenant_id,
                Order.customer_id == customer_id,
            )
            .first()
        )
        if not order:
            raise NotFoundException(f"Order #{order_id} not found")

        items_list = []
        for it in order.items:
            items_list.append(
                {
                    "product_id": it.product_id,
                    "product_name": it.product.name if it.product else f"Product #{it.product_id}",
                    "quantity": it.quantity,
                    "unit_price": float(it.unit_price),
                    "total_amount": float(it.total_amount),
                    "image_url": it.product.image_url if (it.product and hasattr(it.product, "image_url")) else None,
                }
            )

        invoice_url = None
        if order.invoice:
            invoice_url = f"/api/v1/storefront/my-orders/{order.id}/pdf"

        # Tracking timeline milestones
        tracking_items = []
        if hasattr(order, "tracking") and order.tracking:
            for t in order.tracking:
                tracking_items.append(
                    StorefrontOrderTrackingItem(
                        id=t.id,
                        status=t.status,
                        remarks=getattr(t, "notes", None) or getattr(t, "remarks", None),
                        created_at=t.created_at or order.created_at or datetime.utcnow(),
                    )
                )
        if not tracking_items:
            tracking_items.append(
                StorefrontOrderTrackingItem(
                    id=None,
                    status=order.status,
                    remarks=f"Order placed via Storefront ({order.payment_method or 'COD'})",
                    created_at=order.created_at or datetime.utcnow(),
                )
            )

        return StorefrontOrderDetailResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            subtotal=order.subtotal,
            tax_amount=order.tax_amount,
            discount_amount=order.discount_amount,
            total_amount=order.total_amount,
            payment_method=order.payment_method,
            payment_status=order.payment_status,
            notes=order.notes,
            delivery_address=order.delivery_address or (order.notes if (order.notes and "Address:" in order.notes) else None),
            created_at=order.created_at or datetime.utcnow(),
            items=items_list,
            tracking=tracking_items,
            invoice_url=invoice_url,
        )

    def cancel_order(
        self,
        tenant_id: int,
        customer_id: int,
        order_id: int,
        payload: Optional[StorefrontOrderCancelRequest] = None,
        user: Optional[User] = None,
        user_id: Optional[int] = None,
    ) -> StorefrontOrderCancelResponse:
        non_cancellable = [
            "confirmed",
            "processing",
            "packed",
            "dispatched",
            "out_for_delivery",
            "delivered",
            "completed",
        ]
        actor_id = user_id if user_id is not None else (getattr(user, "id", None) if user else None)

        try:
            # 1. Row-lock the order before checking status & restoring inventory
            order = (
                self.db.query(Order)
                .filter(
                    Order.id == order_id,
                    Order.tenant_id == tenant_id,
                    Order.customer_id == customer_id,
                )
                .with_for_update()
                .first()
            )
            if not order:
                raise NotFoundException(f"Order #{order_id} not found")

            current_status = (order.status or "").strip().lower()
            if current_status in ("cancelled", "canceled"):
                return StorefrontOrderCancelResponse(
                    order_id=order.id,
                    order_number=order.order_number,
                    status="cancelled",
                    message=f"Order #{order.order_number} is already cancelled.",
                    refunded_to_wallet=False,
                    refund_amount=None,
                    cancelled_at=order.updated_at or datetime.utcnow(),
                )

            if current_status in non_cancellable:
                raise AppException(
                    f"Cannot cancel order #{order.order_number} in '{order.status}' status. "
                    "The store has already started processing or dispatching your order. Please contact store support."
                )

            # 2. Conditional atomic status transition to prevent duplicate cancellation/restoration
            claimed = (
                self.db.query(Order)
                .filter(
                    Order.id == order_id,
                    Order.tenant_id == tenant_id,
                    Order.customer_id == customer_id,
                    func.lower(Order.status).notin_(["cancelled", "canceled", *non_cancellable]),
                )
                .update({Order.status: "cancelled"}, synchronize_session=False)
            )
            if claimed == 0:
                self.db.rollback()
                refreshed = (
                    self.db.query(Order)
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == tenant_id,
                        Order.customer_id == customer_id,
                    )
                    .first()
                )
                if not refreshed:
                    raise NotFoundException(f"Order #{order_id} not found")
                refreshed_status = (refreshed.status or "").strip().lower()
                if refreshed_status in ("cancelled", "canceled"):
                    return StorefrontOrderCancelResponse(
                        order_id=refreshed.id,
                        order_number=refreshed.order_number,
                        status="cancelled",
                        message=f"Order #{refreshed.order_number} is already cancelled.",
                        refunded_to_wallet=False,
                        refund_amount=None,
                        cancelled_at=refreshed.updated_at or datetime.utcnow(),
                    )
                raise AppException(
                    f"Cannot cancel order #{refreshed.order_number} in '{refreshed.status}' status. "
                    "The store has already started processing or dispatching your order. Please contact store support."
                )

            order.status = "cancelled"

            # 3. Restore inventory stock in deterministic (store_id, product_id, order_item_id) order
            from app.services.batch_allocation_service import BatchAllocationService
            from app.services.inventory_service import InventoryService

            alloc_svc = BatchAllocationService(self.db, user=user)
            sorted_items = sorted(
                order.items,
                key=lambda it: (order.store_id or 0, it.product_id, it.id),
            )
            sorted_cancel_pids = sorted({int(it.product_id) for it in sorted_items})
            if sorted_cancel_pids:
                # Lock Product -> Canonical Inventory BEFORE locking OrderItemBatchAllocation
                # so MySQL gap/next-key locks on order_item_batch_allocations never invert Product locks.
                (
                    self.db.query(Product)
                    .filter(
                        Product.tenant_id == tenant_id,
                        Product.id.in_(sorted_cancel_pids),
                    )
                    .order_by(Product.id.asc())
                    .with_for_update()
                    .all()
                )
                if order.store_id is not None:
                    (
                        self.db.query(Inventory)
                        .filter(
                            Inventory.tenant_id == tenant_id,
                            Inventory.store_id == order.store_id,
                            Inventory.product_id.in_(sorted_cancel_pids),
                            Inventory.batch_id.is_(None),
                        )
                        .order_by(Inventory.store_id.asc(), Inventory.product_id.asc(), Inventory.id.asc())
                        .with_for_update()
                        .all()
                    )
            for it in sorted_items:
                allocations = (
                    self.db.query(OrderItemBatchAllocation)
                    .filter(OrderItemBatchAllocation.order_item_id == it.id)
                    .order_by(OrderItemBatchAllocation.id.asc())
                    .with_for_update()
                    .all()
                )
                if allocations:
                    unreturned = sum(
                        (
                            max(
                                Decimal("0"),
                                a.quantity - (getattr(a, "returned_quantity", None) or Decimal("0")),
                            )
                            for a in allocations
                        ),
                        Decimal("0"),
                    )
                    if unreturned > Decimal("0"):
                        alloc_svc.restore_batch_allocation(
                            tenant_id=tenant_id,
                            store_id=order.store_id,
                            order_item_id=it.id,
                            quantity_to_restore=unreturned,
                            condition="sellable",
                            reference_id=order.id,
                            reference_type="STOREFRONT_CANCEL",
                            notes=f"Storefront order #{order.order_number} cancelled (batch stock restored)",
                            commit=False,
                            created_by=actor_id,
                        )
                else:
                    # Lock Product before canonical Inventory (batch_id IS NULL) to keep lock order consistent
                    prod = (
                        self.db.query(Product)
                        .filter(Product.id == it.product_id, Product.tenant_id == tenant_id)
                        .with_for_update()
                        .first()
                    )
                    if prod and bool(getattr(prod, "track_batch", False)):
                        raise ConflictException(
                            f"Cannot safely restore stock for batch-tracked product #{it.product_id} "
                            f"on storefront order #{order.order_number} without batch allocation records."
                        )
                    inv = (
                        self.db.query(Inventory)
                        .filter(
                            Inventory.tenant_id == tenant_id,
                            Inventory.store_id == order.store_id,
                            Inventory.product_id == it.product_id,
                            Inventory.batch_id.is_(None),
                        )
                        .order_by(Inventory.id.asc())
                        .with_for_update()
                        .first()
                    )
                    if prod is not None:
                        InventoryService(self.db)._assert_no_residual_active_batches(tenant_id, order.store_id, prod)
                    if inv:
                        qty_dec = Decimal(str(it.quantity))
                        prev_stock = inv.quantity
                        inv.quantity = prev_stock + qty_dec
                        new_stock = inv.quantity
                        is_batch_tracked = bool(getattr(prod, "track_batch", False)) if prod else False
                        self.db.add(
                            StockMovement(
                                tenant_id=tenant_id,
                                store_id=order.store_id,
                                product_id=it.product_id,
                                batch_id=None,
                                movement_type=StockMovementType.RETURN.value,
                                quantity=qty_dec,
                                previous_stock=prev_stock,
                                new_stock=new_stock,
                                reference_id=order.id,
                                reference_type="STOREFRONT_CANCEL",
                                notes=(
                                    f"Storefront order #{order.order_number} cancelled (stock restored)"
                                    + (" [historical unbatched]" if is_batch_tracked else "")
                                ),
                                created_by=actor_id,
                            )
                        )

            # 4. Refund wallet if paid with wallet
            refunded_to_wallet = False
            refund_amount = None
            if str(order.payment_method).upper() == "WALLET" and (order.payment_status or "").lower() == "paid":
                from app.models.customer import CustomerWallet, WalletTransaction
                wallet = (
                    self.db.query(CustomerWallet)
                    .filter(CustomerWallet.customer_id == customer_id)
                    .with_for_update()
                    .first()
                )
                if not wallet:
                    wallet = CustomerWallet(customer_id=customer_id, current_balance=Decimal("0.00"))
                    self.db.add(wallet)
                    self.db.flush()

                cur_bal = Decimal(str(getattr(wallet, "current_balance", getattr(wallet, "balance", 0)) or 0))
                new_bal = cur_bal + order.total_amount
                if hasattr(wallet, "current_balance"):
                    wallet.current_balance = new_bal
                if hasattr(wallet, "balance"):
                    wallet.balance = new_bal

                tx = WalletTransaction(
                    wallet_id=wallet.id,
                    transaction_type="CREDIT",
                    amount=order.total_amount,
                    reference_no=f"REFUND-{order.order_number}",
                    remarks=f"Refund for cancelled order #{order.order_number}",
                )
                self.db.add(tx)

                refunded_to_wallet = True
                refund_amount = order.total_amount
                order.payment_status = "refunded"
            else:
                order.payment_status = "cancelled"

            # 5. Add tracking entry
            reason_text = payload.reason.strip() if payload and payload.reason else "Customer cancelled via Storefront"
            from app.models.order import OrderTracking
            tracking = OrderTracking(
                order_id=order.id,
                status="cancelled",
                remarks=f"Cancelled by customer: {reason_text}",
                notes=f"Cancelled by customer: {reason_text}",
            )
            self.db.add(tracking)

            # 6. Lock & cancel delivery record if present (Order -> Delivery lock order)
            from app.models.delivery import Delivery
            locked_delivery = (
                self.db.query(Delivery)
                .filter(
                    Delivery.order_id == order.id,
                    Delivery.tenant_id == tenant_id,
                )
                .with_for_update()
                .first()
            )
            if locked_delivery:
                locked_delivery.status = "cancelled"

            self.db.commit()
            self.db.refresh(order)
        except OperationalError as exc:
            self.db.rollback()
            from app.services.inventory_service import InventoryService
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

        cache_delete_pattern(f"inventory:{tenant_id}:*")

        try:
            from app.services.notification_events import emit_order_event
            emit_order_event(self.db, order=order, event_type="cancelled")
        except Exception:
            pass

        msg = f"Order #{order.order_number} has been cancelled successfully."
        if refunded_to_wallet and refund_amount:
            msg += f" Rs.{refund_amount} has been refunded to your wallet."

        return StorefrontOrderCancelResponse(
            order_id=order.id,
            order_number=order.order_number,
            status="cancelled",
            message=msg,
            refunded_to_wallet=refunded_to_wallet,
            refund_amount=refund_amount,
            cancelled_at=datetime.utcnow(),
        )

    def get_customer_profile(
        self,
        tenant_id: int,
        customer_id: int,
    ) -> StorefrontCustomerProfileResponse:
        customer = (
            self.db.query(Customer)
            .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
            .first()
        )
        if not customer:
            raise NotFoundException(f"Customer #{customer_id} not found")

        from app.models.customer import CustomerWallet
        wallet = self.db.query(CustomerWallet).filter(CustomerWallet.customer_id == customer.id).first()
        wallet_balance = getattr(wallet, "current_balance", Decimal("0.00")) if wallet else Decimal("0.00")

        return StorefrontCustomerProfileResponse(
            customer_id=customer.id,
            name=customer.name,
            phone=customer.phone,
            email=customer.email,
            address=customer.address,
            birthday=customer.birthday,
            loyalty_points=customer.loyalty_points or 0,
            wallet_balance=wallet_balance,
            outstanding_balance=customer.outstanding_balance or Decimal("0.00"),
            credit_limit=customer.credit_limit or Decimal("0.00"),
            status=customer.status,
        )

    def update_customer_profile(
        self,
        tenant_id: int,
        customer_id: int,
        data: StorefrontCustomerProfileUpdate,
    ) -> StorefrontCustomerProfileResponse:
        customer = (
            self.db.query(Customer)
            .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
            .first()
        )
        if not customer:
            raise NotFoundException(f"Customer #{customer_id} not found")

        if data.name is not None and data.name.strip():
            customer.name = data.name.strip()
        if data.email is not None:
            customer.email = data.email.strip() if data.email.strip() else None
        if data.address is not None:
            customer.address = data.address.strip() if data.address.strip() else None
        if data.birthday is not None:
            customer.birthday = data.birthday

        self.db.commit()
        self.db.refresh(customer)
        return self.get_customer_profile(tenant_id, customer_id)

    def get_wallet(self, tenant_id: int, customer_id: int):
        from app.services.customer_service import CustomerService
        return CustomerService(self.db).get_wallet(tenant_id, customer_id)

    def get_wallet_transactions(
        self,
        tenant_id: int,
        customer_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ):
        from app.services.customer_service import CustomerService
        return CustomerService(self.db).get_wallet_transactions(
            tenant_id, customer_id, page=page, page_size=page_size
        )

    def get_loyalty_history(
        self,
        tenant_id: int,
        customer_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ):
        from app.services.customer_service import CustomerService
        return CustomerService(self.db).get_loyalty_history(
            tenant_id, customer_id, page=page, page_size=page_size
        )

    def get_customer_ledger(
        self,
        tenant_id: int,
        customer_id: int,
        from_date=None,
        to_date=None,
    ):
        from app.services.customer_service import CustomerService
        return CustomerService(self.db).get_customer_ledger(
            tenant_id, customer_id, from_date=from_date, to_date=to_date
        )

    def export_ledger_pdf(
        self,
        tenant_id: int,
        customer_id: int,
        from_date=None,
        to_date=None,
    ):
        from app.services.customer_service import CustomerService
        cust = (
            self.db.query(Customer)
            .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
            .first()
        )
        store_id = getattr(cust, "store_id", None) if cust else None
        return CustomerService(self.db).export_ledger_pdf(
            tenant_id,
            customer_id,
            from_date=from_date,
            to_date=to_date,
            store_id=store_id,
        )

    def create_feedback(
        self,
        tenant_id: int,
        customer_id: int,
        data: StorefrontFeedbackRequest,
    ):
        from app.schemas.customer import CustomerFeedbackCreate
        from app.services.customer_service import CustomerService

        feedback_create = CustomerFeedbackCreate(
            customer_id=customer_id,
            invoice_id=data.invoice_id,
            rating=data.rating,
            comments=data.feedback,
            feedback=data.feedback,
        )
        return CustomerService(self.db).create_feedback(tenant_id, feedback_create)

    def create_referral(
        self,
        tenant_id: int,
        customer_id: int,
        data: StorefrontReferralRequest,
    ):
        from app.schemas.customer import ReferralCreate
        from app.services.customer_service import CustomerService

        ref_code = f"REF-{customer_id}-{uuid.uuid4().hex[:6].upper()}"
        ref_create = ReferralCreate(
            customer_id=customer_id,
            referral_code=ref_code,
        )
        return CustomerService(self.db).create_referral(tenant_id, ref_create)

    def get_my_referrals(
        self,
        tenant_id: int,
        customer_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ):
        from app.models.customer import CustomerReferral
        query = (
            self.db.query(CustomerReferral)
            .filter(CustomerReferral.customer_id == customer_id)
            .order_by(CustomerReferral.created_at.desc())
        )
        if page is not None and page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        elif page_size is not None:
            query = query.limit(page_size)
        referrals = query.all()
        return {
            "success": True,
            "message": "Referrals retrieved successfully" if referrals else "No referrals found",
            "data": referrals,
            "page": page or 1,
            "page_size": page_size or len(referrals),
            "total": len(referrals),
        }

    def get_my_notifications(
        self,
        tenant_id: int,
        customer_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ):
        from sqlalchemy import or_
        from app.models.customer import CustomerCommunication
        from app.models.notification import (
            Notification,
            NotificationRecipient,
            NotificationRecipientType,
            NotificationStatus,
        )

        now = datetime.utcnow()
        unified_rows = (
            self.db.query(NotificationRecipient, Notification)
            .join(Notification, Notification.id == NotificationRecipient.notification_id)
            .filter(
                NotificationRecipient.tenant_id == tenant_id,
                NotificationRecipient.recipient_type == NotificationRecipientType.CUSTOMER.value,
                NotificationRecipient.recipient_id == customer_id,
                NotificationRecipient.is_deleted.is_(False),
                Notification.is_deleted.is_(False),
                Notification.status == NotificationStatus.DISPATCHED.value,
                or_(Notification.expires_at.is_(None), Notification.expires_at > now),
            )
            .order_by(NotificationRecipient.created_at.desc())
            .all()
        )
        comms = (
            self.db.query(CustomerCommunication)
            .filter(CustomerCommunication.customer_id == customer_id)
            .order_by(CustomerCommunication.sent_at.desc())
            .all()
        )

        combined: list[StorefrontNotificationItem] = [
            StorefrontNotificationItem(
                id=notif.id,
                type=str(notif.category),
                message=f"{notif.title}: {notif.message}",
                status="read" if rec.is_read else "unread",
                created_at=rec.created_at or notif.created_at or now,
            )
            for rec, notif in unified_rows
        ] + [
            StorefrontNotificationItem(
                id=c.id,
                type=str(c.communication_type),
                message=c.message,
                status=str(c.delivery_status),
                created_at=c.sent_at or now,
            )
            for c in comms
        ]
        combined.sort(key=lambda item: item.created_at, reverse=True)
        total = len(combined)
        if page is not None and page_size is not None:
            start = (page - 1) * page_size
            combined = combined[start : start + page_size]
        elif page_size is not None:
            combined = combined[:page_size]

        return StorefrontNotificationListResponse(items=combined, total=total)

    # --------------------------------------------------------------------------
    # 12. Customer Wishlist (Feature-Flag Controlled)
    # --------------------------------------------------------------------------

    def _wishlist_key(self, tenant_id: int, customer_id: int) -> str:
        return f"storefront:wishlist:{tenant_id}:{customer_id}"

    def _ensure_wishlist_enabled(self, tenant_id: int, store_id: Optional[int] = None) -> None:
        setting = self._resolve_active_storefront_setting(tenant_id, store_id)
        if setting is not None and setting.wishlist_enabled is False:
            raise ForbiddenException("Wishlist is disabled for this store")

    def _load_wishlist_ids(self, tenant_id: int, customer_id: int) -> List[int]:
        key = self._wishlist_key(tenant_id, customer_id)
        if self.redis:
            try:
                raw = self.redis.get(key)
                if raw:
                    return [int(x) for x in json.loads(raw)]
            except Exception:
                pass
        return list(StorefrontService._local_cart_store.get(key, []))

    def _save_wishlist_ids(self, tenant_id: int, customer_id: int, ids: List[int]) -> None:
        key = self._wishlist_key(tenant_id, customer_id)
        if self.redis:
            try:
                self.redis.setex(key, 86400 * 30, json.dumps(ids))
            except Exception:
                pass
        StorefrontService._local_cart_store[key] = ids

    def get_wishlist(
        self,
        tenant_id: int,
        customer_id: int,
        store_id: Optional[int] = None,
    ) -> List[StorefrontProductItem]:
        self._ensure_wishlist_enabled(tenant_id, store_id)
        p_ids = self._load_wishlist_ids(tenant_id, customer_id)
        if not p_ids:
            return []
        products = (
            self.db.query(Product)
            .filter(Product.tenant_id == tenant_id, Product.id.in_(p_ids), Product.is_active.is_(True))
            .all()
        )
        return [
            StorefrontProductItem(
                id=p.id,
                name=p.name,
                sku=p.sku,
                price=Decimal(str(getattr(p, "selling_price", getattr(p, "price", Decimal("0.00"))))),
                mrp=Decimal(str(getattr(p, "mrp", getattr(p, "selling_price", 0)) or 0)),
                unit=getattr(p, "unit", "pcs"),
                category_id=p.category_id,
                category_name=p.category.name if p.category else None,
                in_stock=True,
                stock_quantity=0,
                image_url=p.image_url,
            )
            for p in products
        ]

    def add_to_wishlist(
        self,
        tenant_id: int,
        customer_id: int,
        product_id: int,
        store_id: Optional[int] = None,
    ) -> List[StorefrontProductItem]:
        self._ensure_wishlist_enabled(tenant_id, store_id)
        prod = (
            self.db.query(Product)
            .filter(Product.id == product_id, Product.tenant_id == tenant_id, Product.is_active.is_(True))
            .first()
        )
        if not prod:
            raise NotFoundException(f"Product {product_id} not found or inactive")
        ids = self._load_wishlist_ids(tenant_id, customer_id)
        if product_id not in ids:
            ids.append(product_id)
            self._save_wishlist_ids(tenant_id, customer_id, ids)
        return self.get_wishlist(tenant_id, customer_id, store_id=store_id)

    def remove_from_wishlist(
        self,
        tenant_id: int,
        customer_id: int,
        product_id: int,
        store_id: Optional[int] = None,
    ) -> List[StorefrontProductItem]:
        self._ensure_wishlist_enabled(tenant_id, store_id)
        ids = [pid for pid in self._load_wishlist_ids(tenant_id, customer_id) if pid != product_id]
        self._save_wishlist_ids(tenant_id, customer_id, ids)
        return self.get_wishlist(tenant_id, customer_id, store_id=store_id)
