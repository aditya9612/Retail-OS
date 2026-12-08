import os
from pathlib import Path
import re
from typing import Optional
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictException, NotFoundException
from app.models.document_setting import DocumentSetting
from app.models.store import Store
from app.models.storefront_custom_page import StorefrontCustomPage
from app.models.storefront_setting import StorefrontSetting
from app.models.tenant import Tenant
from app.schemas.storefront import (
    StorefrontAdvancedSettingsUpdate,
    StorefrontContactSocialUpdate,
    StorefrontPagesUpdate,
    StorefrontSEODomainUpdate,
    StorefrontSettingUpdate,
)

NON_NULLABLE_STOREFRONT_FIELDS = {
    "is_online",
    "store_name",
    "primary_color",
    "accent_color",
    "theme_name",
    "sitemap_enabled",
    "domain_verified",
    "enable_product_reviews",
    "show_out_of_stock",
    "guest_checkout",
    "wishlist_enabled",
    "auto_sync_inventory",
    "enable_coupons",
    "gst_invoice_enabled",
    "is_maintenance_mode",
}


def _slugify_store_name(name: str, fallback: str = "store") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return slug or fallback


def _safe_unlink_upload(rel_url: Optional[str]) -> None:
    if not rel_url:
        return
    raw = str(rel_url).lstrip("/")
    uploads_root = Path("uploads").resolve()
    try:
        target = Path(raw).resolve()
        if target.is_file() and (target == uploads_root or uploads_root in target.parents):
            target.unlink()
    except OSError:
        pass


class StorefrontRepository:
    def __init__(self, db: Session):
        self.db = db

    def _validate_store(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> Optional[Store]:
        if store_id is None:
            return None

        store = (
            self.db.query(Store)
            .filter(
                Store.id == store_id,
                Store.tenant_id == tenant_id,
            )
            .first()
        )
        if not store:
            raise NotFoundException("Store not found")
        return store

    def get_settings(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> StorefrontSetting:
        self._validate_store(tenant_id, store_id)

        setting = (
            self.db.query(StorefrontSetting)
            .filter(
                StorefrontSetting.tenant_id == tenant_id,
                StorefrontSetting.store_id == store_id
                if store_id is not None
                else StorefrontSetting.store_id.is_(None),
            )
            .order_by(StorefrontSetting.id.asc())
            .first()
        )

        if not setting and store_id is not None:
            setting = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == tenant_id,
                    StorefrontSetting.store_id.is_(None),
                )
                .order_by(StorefrontSetting.id.asc())
                .first()
            )

        if not setting:
            default_name = "RetailOS Shop"
            default_slug = f"tenant-{tenant_id}"
            if store_id is not None:
                store = self.db.query(Store).filter(Store.id == store_id).first()
                if store and store.name:
                    default_name = store.name
                    default_slug = f"{_slugify_store_name(store.name)}-{store.id}"
                else:
                    default_slug = f"store-{store_id}"
            else:
                tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
                if tenant and tenant.name:
                    default_name = tenant.name
                    raw_slug = tenant.slug if hasattr(tenant, "slug") else tenant.name
                    default_slug = _slugify_store_name(raw_slug, f"tenant-{tenant_id}")

            setting = StorefrontSetting(
                tenant_id=tenant_id,
                store_id=store_id,
                is_online=True,
                store_name=default_name,
                url_slug=default_slug,
                default_store_url=f"{default_slug}.mystore.in",
                tagline="Your trusted neighborhood store — now online",
                primary_color="#4f46e5",
                accent_color="#10b981",
                theme_name="modern_light",
            )
            self.db.add(setting)
            try:
                self.db.commit()
                self.db.refresh(setting)
            except IntegrityError:
                self.db.rollback()
                setting = (
                    self.db.query(StorefrontSetting)
                    .filter(
                        StorefrontSetting.tenant_id == tenant_id,
                        StorefrontSetting.store_id == store_id
                        if store_id is not None
                        else StorefrontSetting.store_id.is_(None),
                    )
                    .order_by(StorefrontSetting.id.asc())
                    .first()
                )

        # Fallback to DocumentSetting if logo or business details are not set in storefront
        doc_setting = (
            self.db.query(DocumentSetting)
            .filter(
                DocumentSetting.tenant_id == tenant_id,
                DocumentSetting.store_id == store_id,
            )
            .first()
        )
        if not doc_setting and store_id is not None:
            doc_setting = (
                self.db.query(DocumentSetting)
                .filter(
                    DocumentSetting.tenant_id == tenant_id,
                    DocumentSetting.store_id.is_(None),
                )
                .first()
            )

        if doc_setting and setting.store_id == store_id:
            needs_save = False
            if not setting.logo_url and doc_setting.logo_path:
                setting.logo_url = doc_setting.logo_path
                needs_save = True
            if setting.store_name in (None, '', 'RetailOS Shop') and doc_setting.business_name:
                setting.store_name = doc_setting.business_name
                needs_save = True
            if not setting.address and doc_setting.address:
                setting.address = doc_setting.address
                needs_save = True
            if not setting.contact_phone and doc_setting.phone:
                setting.contact_phone = doc_setting.phone
                needs_save = True
            if not setting.contact_email and doc_setting.email:
                setting.contact_email = doc_setting.email
                needs_save = True
            if needs_save:
                self.db.commit()
                self.db.refresh(setting)

        return setting

    def _get_or_create_exact_store_settings(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> StorefrontSetting:
        """
        Return the exact (tenant_id, store_id) row for write mutations.
        When store_id is specified and no store-specific row exists yet, creates
        a new store-scoped row instead of mutating the shared tenant-wide (store_id=None) row.
        """
        self._validate_store(tenant_id, store_id)

        query = self.db.query(StorefrontSetting).filter(StorefrontSetting.tenant_id == tenant_id)
        if store_id is not None:
            setting = query.filter(StorefrontSetting.store_id == store_id).order_by(StorefrontSetting.id.asc()).first()
        else:
            setting = query.filter(StorefrontSetting.store_id.is_(None)).order_by(StorefrontSetting.id.asc()).first()

        if setting:
            return setting

        if store_id is not None:
            template = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == tenant_id,
                    StorefrontSetting.store_id.is_(None),
                )
                .order_by(StorefrontSetting.id.asc())
                .first()
            )
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            default_name = (store.name if store and store.name else None) or (template.store_name if template else "RetailOS Shop")
            default_slug = (
                f"{_slugify_store_name(store.name)}-{store_id}"
                if store and store.name
                else f"store-{store_id}"
            )
            setting = StorefrontSetting(
                tenant_id=tenant_id,
                store_id=store_id,
                is_online=template.is_online if template else True,
                store_name=default_name,
                url_slug=default_slug,
                default_store_url=f"{default_slug}.mystore.in",
                tagline=template.tagline if template else "Your trusted neighborhood store — now online",
                primary_color=template.primary_color if template else "#4f46e5",
                accent_color=template.accent_color if template else "#10b981",
                theme_name=template.theme_name if template else "modern_light",
                logo_url=template.logo_url if template else None,
                banner_url=template.banner_url if template else None,
                favicon_url=template.favicon_url if template else None,
                address=(store.address if store and store.address else (template.address if template else None)),
                country=template.country if template else None,
                state=(store.state if store and getattr(store, "state", None) else (template.state if template else None)),
                city=(store.city if store and getattr(store, "city", None) else (template.city if template else None)),
                pincode=(store.pincode if store and getattr(store, "pincode", None) else (template.pincode if template else None)),
                contact_phone=(store.phone if store and store.phone else (template.contact_phone if template else None)),
                alternate_phone=template.alternate_phone if template else None,
                contact_email=(store.email if store and store.email else (template.contact_email if template else None)),
                meta_title=template.meta_title if template else None,
                meta_description=template.meta_description if template else None,
                meta_keywords=template.meta_keywords if template else None,
                og_image_url=template.og_image_url if template else None,
                og_title=template.og_title if template else None,
                og_description=template.og_description if template else None,
                canonical_url=template.canonical_url if template else None,
                robots_meta=template.robots_meta if template else "index,follow",
                sitemap_enabled=template.sitemap_enabled if template else True,
                google_analytics_id=template.google_analytics_id if template else None,
                about_us=template.about_us if template else None,
                contact_us=template.contact_us if template else None,
                privacy_policy=template.privacy_policy if template else None,
                terms_conditions=template.terms_conditions if template else None,
                shipping_policy=template.shipping_policy if template else None,
                return_policy=template.return_policy if template else None,
                faq=template.faq if template else None,
                whatsapp_number=template.whatsapp_number if template else None,
                instagram_url=template.instagram_url if template else None,
                facebook_url=template.facebook_url if template else None,
                twitter_url=template.twitter_url if template else None,
                youtube_url=template.youtube_url if template else None,
                linkedin_url=template.linkedin_url if template else None,
                google_maps_url=template.google_maps_url if template else None,
                business_hours=template.business_hours if template else None,
                other_social_links=template.other_social_links if template else None,
                enable_product_reviews=template.enable_product_reviews if template else True,
                show_out_of_stock=template.show_out_of_stock if template else True,
                guest_checkout=template.guest_checkout if template else False,
                wishlist_enabled=template.wishlist_enabled if template else True,
                auto_sync_inventory=template.auto_sync_inventory if template else True,
                enable_coupons=template.enable_coupons if template else True,
                gst_invoice_enabled=template.gst_invoice_enabled if template else True,
                is_maintenance_mode=template.is_maintenance_mode if template else False,
                maintenance_message=template.maintenance_message if template else None,
            )
            self.db.add(setting)
            try:
                self.db.commit()
                self.db.refresh(setting)
            except IntegrityError:
                self.db.rollback()
                setting = (
                    self.db.query(StorefrontSetting)
                    .filter(
                        StorefrontSetting.tenant_id == tenant_id,
                        StorefrontSetting.store_id == store_id,
                    )
                    .order_by(StorefrontSetting.id.asc())
                    .first()
                )
            return setting

        return self.get_settings(tenant_id, store_id)

    def _ensure_unique_domain_and_slugs(
        self,
        setting: StorefrontSetting,
        update_dict: dict,
    ) -> None:
        for field, label in [
            ("url_slug", "URL slug"),
            ("subdomain", "Subdomain"),
            ("custom_domain", "Custom domain"),
        ]:
            val = update_dict.get(field)
            if not val:
                continue
            conflict = (
                self.db.query(StorefrontSetting)
                .filter(
                    getattr(StorefrontSetting, field) == val,
                    StorefrontSetting.id != setting.id,
                )
                .first()
            )
            if conflict:
                raise ConflictException(f"{label} '{val}' is already in use by another store")

    def update_settings(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontSettingUpdate,
    ) -> StorefrontSetting:
        setting = self._get_or_create_exact_store_settings(tenant_id, store_id)

        update_dict = data.model_dump(exclude_unset=True)
        # Handle aliases cleanly
        if "keywords" in update_dict and "meta_keywords" not in update_dict:
            update_dict["meta_keywords"] = update_dict["keywords"]
        if "maintenance_mode" in update_dict and "is_maintenance_mode" not in update_dict:
            update_dict["is_maintenance_mode"] = update_dict["maintenance_mode"]
        if "terms_and_conditions" in update_dict and "terms_conditions" not in update_dict:
            update_dict["terms_conditions"] = update_dict["terms_and_conditions"]
        if "refund_policy" in update_dict and "return_policy" not in update_dict:
            update_dict["return_policy"] = update_dict["refund_policy"]

        self._ensure_unique_domain_and_slugs(setting, update_dict)

        # Reset verification state if custom_domain changed or cleared
        if "custom_domain" in update_dict and update_dict["custom_domain"] != setting.custom_domain:
            setting.domain_verified = False
            setting.domain_verified_at = None
            if update_dict["custom_domain"] is None:
                setting.domain_verification_token = None

        for key, val in update_dict.items():
            if not hasattr(setting, key):
                continue
            if val is None and key in NON_NULLABLE_STOREFRONT_FIELDS:
                continue
            setattr(setting, key, val)

        # Keep default_store_url aligned when url_slug or subdomain updates
        if "url_slug" in update_dict and update_dict["url_slug"]:
            setting.default_store_url = f"{update_dict['url_slug']}.mystore.in"
        elif "subdomain" in update_dict and update_dict["subdomain"] and not setting.url_slug:
            setting.default_store_url = f"{update_dict['subdomain']}.mystore.in"

        # Auto-sync business name, contact info, logo and terms to DocumentSetting
        sync_updates = {}
        sync_map = {
            "store_name": "business_name",
            "address": "address",
            "country": "country",
            "state": "state",
            "city": "city",
            "pincode": "pincode",
            "contact_phone": "phone",
            "contact_email": "email",
            "logo_url": "logo_path",
            "terms_conditions": "terms_and_conditions",
        }
        for sf_key, doc_key in sync_map.items():
            if sf_key in update_dict:
                val = update_dict[sf_key]
                if sf_key == "store_name" and val is None:
                    continue
                sync_updates[doc_key] = val

        if sync_updates:
            doc_q = self.db.query(DocumentSetting).filter(DocumentSetting.tenant_id == tenant_id)
            if store_id is not None:
                doc_setting = doc_q.filter(DocumentSetting.store_id == store_id).order_by(DocumentSetting.id.asc()).first()
            else:
                doc_setting = doc_q.filter(DocumentSetting.store_id.is_(None)).order_by(DocumentSetting.id.asc()).first()
            if not doc_setting:
                doc_setting = DocumentSetting(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    **{k: v for k, v in sync_updates.items() if v is not None},
                )
                self.db.add(doc_setting)
            else:
                for k, v in sync_updates.items():
                    setattr(doc_setting, k, v)

        # Auto-sync to Store model if store-level update
        if store_id is not None:
            store_obj = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if store_obj:
                if update_dict.get("store_name"):
                    store_obj.name = update_dict["store_name"]
                if "address" in update_dict:
                    store_obj.address = update_dict["address"]
                if "state" in update_dict:
                    store_obj.state = update_dict["state"]
                if "city" in update_dict:
                    store_obj.city = update_dict["city"]
                if "pincode" in update_dict:
                    store_obj.pincode = update_dict["pincode"]
                if "contact_phone" in update_dict:
                    store_obj.phone = update_dict["contact_phone"]
                if "contact_email" in update_dict:
                    store_obj.email = update_dict["contact_email"]

        self.db.commit()
        self.db.refresh(setting)
        return setting

    def toggle_online_status(
        self,
        tenant_id: int,
        store_id: Optional[int],
        is_online: bool,
    ) -> StorefrontSetting:
        setting = self._get_or_create_exact_store_settings(tenant_id, store_id)
        setting.is_online = is_online
        self.db.commit()
        self.db.refresh(setting)
        return setting

    def update_asset(
        self,
        tenant_id: int,
        store_id: Optional[int],
        asset_type: str,
        asset_url: str,
    ) -> StorefrontSetting:
        setting = self._get_or_create_exact_store_settings(tenant_id, store_id)
        old_url: Optional[str] = None
        if asset_type == "logo":
            old_url = setting.logo_url
            setting.logo_url = asset_url
            doc_q = self.db.query(DocumentSetting).filter(DocumentSetting.tenant_id == tenant_id)
            if store_id is not None:
                doc_setting = doc_q.filter(DocumentSetting.store_id == store_id).order_by(DocumentSetting.id.asc()).first()
            else:
                doc_setting = doc_q.filter(DocumentSetting.store_id.is_(None)).order_by(DocumentSetting.id.asc()).first()
            if not doc_setting:
                doc_setting = DocumentSetting(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    logo_path=asset_url,
                )
                self.db.add(doc_setting)
            else:
                if doc_setting.logo_path and doc_setting.logo_path != old_url:
                    _safe_unlink_upload(doc_setting.logo_path)
                doc_setting.logo_path = asset_url
        elif asset_type == "banner":
            old_url = setting.banner_url
            setting.banner_url = asset_url
        elif asset_type == "favicon":
            old_url = setting.favicon_url
            setting.favicon_url = asset_url
        elif asset_type == "og_image":
            old_url = setting.og_image_url
            setting.og_image_url = asset_url

        self.db.commit()
        self.db.refresh(setting)
        if old_url and old_url != asset_url:
            _safe_unlink_upload(old_url)
        return setting

    def delete_asset(
        self,
        tenant_id: int,
        store_id: Optional[int],
        asset_type: str,
    ) -> str:
        setting = self._get_or_create_exact_store_settings(tenant_id, store_id)
        attr_map = {
            "logo": "logo_url",
            "banner": "banner_url",
            "favicon": "favicon_url",
            "og_image": "og_image_url",
        }
        attr = attr_map.get(asset_type)
        if not attr:
            raise NotFoundException(f"Invalid asset_type '{asset_type}'")
        current_url = getattr(setting, attr, None)
        if not current_url and asset_type == "logo":
            doc_q = self.db.query(DocumentSetting).filter(DocumentSetting.tenant_id == tenant_id)
            doc_setting = (
                doc_q.filter(DocumentSetting.store_id == store_id if store_id is not None else DocumentSetting.store_id.is_(None))
                .order_by(DocumentSetting.id.asc())
                .first()
            )
            current_url = doc_setting.logo_path if doc_setting else None
        if not current_url:
            raise NotFoundException(f"No {asset_type} asset found for this scope")

        setattr(setting, attr, None)
        if asset_type == "logo":
            doc_q = self.db.query(DocumentSetting).filter(DocumentSetting.tenant_id == tenant_id)
            doc_setting = (
                doc_q.filter(DocumentSetting.store_id == store_id if store_id is not None else DocumentSetting.store_id.is_(None))
                .order_by(DocumentSetting.id.asc())
                .first()
            )
            if doc_setting and doc_setting.logo_path:
                doc_setting.logo_path = None

        self.db.commit()
        _safe_unlink_upload(current_url)
        return current_url

    def delete_storefront_setting(self, tenant_id: int, store_id: Optional[int]) -> None:
        query = self.db.query(StorefrontSetting).filter(StorefrontSetting.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(StorefrontSetting.store_id == store_id)
        else:
            query = query.filter(StorefrontSetting.store_id.is_(None))
        setting = query.order_by(StorefrontSetting.id.asc()).first()
        if not setting:
            return
        urls_to_unlink = [setting.logo_url, setting.banner_url, setting.favicon_url, setting.og_image_url]
        self.db.delete(setting)
        self.db.commit()
        for url in urls_to_unlink:
            _safe_unlink_upload(url)

    def get_public_storefront(
        self,
        tenant_id: Optional[int] = None,
        subdomain: Optional[str] = None,
        store_id: Optional[int] = None,
        custom_domain: Optional[str] = None,
    ) -> Optional[tuple[StorefrontSetting, Optional[Store]]]:
        query = self.db.query(StorefrontSetting)
        if custom_domain:
            clean_dom = custom_domain.strip().lower().rstrip(".")
            query = query.filter(StorefrontSetting.custom_domain == clean_dom)
        elif subdomain:
            clean_sub = subdomain.strip().lower()
            query = query.filter(
                (StorefrontSetting.subdomain == clean_sub)
                | (StorefrontSetting.url_slug == clean_sub)
                | (StorefrontSetting.custom_domain == clean_sub)
            )
        elif store_id is not None:
            query = query.filter(StorefrontSetting.store_id == store_id)
            if tenant_id is not None:
                query = query.filter(StorefrontSetting.tenant_id == tenant_id)
        elif tenant_id is not None:
            query = query.filter(StorefrontSetting.tenant_id == tenant_id)
            query = query.filter(StorefrontSetting.store_id.is_(None))
        else:
            return None

        # Prefer store-specific over tenant-wide and online rows deterministically
        candidates = query.order_by(
            StorefrontSetting.store_id.desc(),
            StorefrontSetting.is_online.desc(),
            StorefrontSetting.id.asc(),
        ).all()
        for setting in candidates:
            store_obj: Optional[Store] = None
            if setting.store_id is not None:
                store_obj = (
                    self.db.query(Store)
                    .filter(Store.id == setting.store_id, Store.tenant_id == setting.tenant_id)
                    .first()
                )
                if not store_obj or not store_obj.is_active:
                    continue
            else:
                # For tenant-wide setting, verify tenant is active and resolve main active store if present
                tenant = self.db.query(Tenant).filter(Tenant.id == setting.tenant_id, Tenant.is_active.is_(True)).first()
                if not tenant:
                    continue
                store_obj = (
                    self.db.query(Store)
                    .filter(Store.tenant_id == setting.tenant_id, Store.is_active.is_(True))
                    .order_by(Store.is_main.desc(), Store.id.asc())
                    .first()
                )
            return setting, store_obj
        return None

    # --- Custom Pages CRUD ---
    def list_custom_pages(
        self,
        tenant_id: int,
        store_id: Optional[int],
        *,
        published_only: bool = False,
    ) -> list[StorefrontCustomPage]:
        q = self.db.query(StorefrontCustomPage).filter(
            StorefrontCustomPage.tenant_id == tenant_id,
            StorefrontCustomPage.store_id == store_id
            if store_id is not None
            else StorefrontCustomPage.store_id.is_(None),
        )
        if published_only:
            q = q.filter(StorefrontCustomPage.is_published.is_(True))
        return q.order_by(StorefrontCustomPage.display_order.asc(), StorefrontCustomPage.id.asc()).all()

    def create_custom_page(
        self,
        tenant_id: int,
        store_id: Optional[int],
        title: str,
        slug: Optional[str],
        content: Optional[str],
        is_published: bool,
        display_order: int,
    ) -> StorefrontCustomPage:
        self._validate_store(tenant_id, store_id)
        final_slug = slug or _slugify_store_name(title, "page")
        existing = (
            self.db.query(StorefrontCustomPage)
            .filter(
                StorefrontCustomPage.tenant_id == tenant_id,
                StorefrontCustomPage.store_id == store_id
                if store_id is not None
                else StorefrontCustomPage.store_id.is_(None),
                StorefrontCustomPage.slug == final_slug,
            )
            .first()
        )
        if existing:
            raise ConflictException(f"Custom page with slug '{final_slug}' already exists for this scope")
        page = StorefrontCustomPage(
            tenant_id=tenant_id,
            store_id=store_id,
            title=title.strip(),
            slug=final_slug,
            content=content,
            is_published=is_published,
            display_order=display_order,
        )
        self.db.add(page)
        self.db.commit()
        self.db.refresh(page)
        return page

    def update_custom_page(
        self,
        tenant_id: int,
        store_id: Optional[int],
        page_id: int,
        updates: dict,
    ) -> StorefrontCustomPage:
        self._validate_store(tenant_id, store_id)
        page = (
            self.db.query(StorefrontCustomPage)
            .filter(
                StorefrontCustomPage.id == page_id,
                StorefrontCustomPage.tenant_id == tenant_id,
                StorefrontCustomPage.store_id == store_id
                if store_id is not None
                else StorefrontCustomPage.store_id.is_(None),
            )
            .first()
        )
        if not page:
            raise NotFoundException(f"Custom page #{page_id} not found")
        if "slug" in updates and updates["slug"]:
            conflict = (
                self.db.query(StorefrontCustomPage)
                .filter(
                    StorefrontCustomPage.tenant_id == tenant_id,
                    StorefrontCustomPage.store_id == store_id
                    if store_id is not None
                    else StorefrontCustomPage.store_id.is_(None),
                    StorefrontCustomPage.slug == updates["slug"],
                    StorefrontCustomPage.id != page.id,
                )
                .first()
            )
            if conflict:
                raise ConflictException(f"Custom page with slug '{updates['slug']}' already exists")
        for k, v in updates.items():
            if hasattr(page, k):
                setattr(page, k, v)
        self.db.commit()
        self.db.refresh(page)
        return page

    def delete_custom_page(
        self,
        tenant_id: int,
        store_id: Optional[int],
        page_id: int,
    ) -> None:
        self._validate_store(tenant_id, store_id)
        page = (
            self.db.query(StorefrontCustomPage)
            .filter(
                StorefrontCustomPage.id == page_id,
                StorefrontCustomPage.tenant_id == tenant_id,
                StorefrontCustomPage.store_id == store_id
                if store_id is not None
                else StorefrontCustomPage.store_id.is_(None),
            )
            .first()
        )
        if not page:
            raise NotFoundException(f"Custom page #{page_id} not found")
        self.db.delete(page)
        self.db.commit()
