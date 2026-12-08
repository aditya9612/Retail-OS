from typing import Optional
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundException
from app.models.document_setting import DocumentSetting
from app.models.store import Store
from app.models.storefront_setting import StorefrontSetting
from app.models.tenant import Tenant
from app.schemas.storefront import (
    StorefrontAdvancedSettingsUpdate,
    StorefrontContactSocialUpdate,
    StorefrontPagesUpdate,
    StorefrontSEODomainUpdate,
    StorefrontSettingUpdate,
)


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
                StorefrontSetting.store_id == store_id,
            )
            .first()
        )

        if not setting and store_id is not None:
            setting = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == tenant_id,
                    StorefrontSetting.store_id.is_(None),
                )
                .first()
            )

        if not setting:
            default_name = "RetailOS Shop"
            default_slug = "retailos-shop"
            if store_id is not None:
                store = self.db.query(Store).filter(Store.id == store_id).first()
                if store and store.name:
                    default_name = store.name
                    default_slug = store.name.lower().replace(" ", "-")
            else:
                tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
                if tenant and tenant.name:
                    default_name = tenant.name
                    default_slug = tenant.slug if hasattr(tenant, "slug") else "retailos-shop"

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
            self.db.commit()
            self.db.refresh(setting)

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
            setting = query.filter(StorefrontSetting.store_id == store_id).first()
        else:
            setting = query.filter(StorefrontSetting.store_id.is_(None)).first()

        if setting:
            return setting

        if store_id is not None:
            template = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == tenant_id,
                    StorefrontSetting.store_id.is_(None),
                )
                .first()
            )
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            default_name = (store.name if store and store.name else None) or (template.store_name if template else "RetailOS Shop")
            default_slug = (
                store.name.lower().replace(" ", "-")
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
                contact_phone=(store.phone if store and store.phone else (template.contact_phone if template else None)),
                contact_email=(store.email if store and store.email else (template.contact_email if template else None)),
                meta_title=template.meta_title if template else None,
                meta_description=template.meta_description if template else None,
                meta_keywords=template.meta_keywords if template else None,
                og_image_url=template.og_image_url if template else None,
                google_analytics_id=template.google_analytics_id if template else None,
                about_us=template.about_us if template else None,
                contact_us=template.contact_us if template else None,
                privacy_policy=template.privacy_policy if template else None,
                terms_conditions=template.terms_conditions if template else None,
                return_policy=template.return_policy if template else None,
                whatsapp_number=template.whatsapp_number if template else None,
                instagram_url=template.instagram_url if template else None,
                facebook_url=template.facebook_url if template else None,
                twitter_url=template.twitter_url if template else None,
                enable_product_reviews=template.enable_product_reviews if template else True,
                show_out_of_stock=template.show_out_of_stock if template else True,
                guest_checkout=template.guest_checkout if template else False,
                wishlist_enabled=template.wishlist_enabled if template else True,
                auto_sync_inventory=template.auto_sync_inventory if template else True,
                enable_coupons=template.enable_coupons if template else True,
                gst_invoice_enabled=template.gst_invoice_enabled if template else True,
            )
            self.db.add(setting)
            self.db.commit()
            self.db.refresh(setting)
            return setting

        return self.get_settings(tenant_id, store_id)

    def update_settings(
        self,
        tenant_id: int,
        store_id: Optional[int],
        data: StorefrontSettingUpdate,
    ) -> StorefrontSetting:
        setting = self._get_or_create_exact_store_settings(tenant_id, store_id)

        update_dict = data.model_dump(exclude_unset=True)
        # Handle aliases
        if "keywords" in update_dict and "meta_keywords" not in update_dict:
            update_dict["meta_keywords"] = update_dict["keywords"]
        if "maintenance_mode" in update_dict and "is_maintenance_mode" not in update_dict:
            update_dict["is_maintenance_mode"] = update_dict["maintenance_mode"]
        if "terms_and_conditions" in update_dict and "terms_conditions" not in update_dict:
            update_dict["terms_conditions"] = update_dict["terms_and_conditions"]
        if "refund_policy" in update_dict and "return_policy" not in update_dict:
            update_dict["return_policy"] = update_dict["refund_policy"]

        for key, val in update_dict.items():
            if hasattr(setting, key) and val is not None:
                setattr(setting, key, val)

        # Auto-sync business name, contact info, logo and terms to DocumentSetting if present
        sync_updates = {}
        if "store_name" in update_dict and update_dict["store_name"]:
            sync_updates["business_name"] = update_dict["store_name"]
        if "address" in update_dict and update_dict["address"]:
            sync_updates["address"] = update_dict["address"]
        if "contact_phone" in update_dict and update_dict["contact_phone"]:
            sync_updates["phone"] = update_dict["contact_phone"]
        if "contact_email" in update_dict and update_dict["contact_email"]:
            sync_updates["email"] = update_dict["contact_email"]
        if "logo_url" in update_dict and update_dict["logo_url"]:
            sync_updates["logo_path"] = update_dict["logo_url"]
        if "terms_conditions" in update_dict and update_dict["terms_conditions"]:
            sync_updates["terms_and_conditions"] = update_dict["terms_conditions"]

        if sync_updates:
            doc_q = self.db.query(DocumentSetting).filter(DocumentSetting.tenant_id == tenant_id)
            if store_id is not None:
                doc_setting = doc_q.filter(DocumentSetting.store_id == store_id).first()
            else:
                doc_setting = doc_q.filter(DocumentSetting.store_id.is_(None)).first()
            if not doc_setting:
                doc_setting = DocumentSetting(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    **sync_updates,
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
                if "store_name" in update_dict and update_dict["store_name"]:
                    store_obj.name = update_dict["store_name"]
                if "address" in update_dict and update_dict["address"]:
                    store_obj.address = update_dict["address"]
                if "contact_phone" in update_dict and update_dict["contact_phone"]:
                    store_obj.phone = update_dict["contact_phone"]
                if "contact_email" in update_dict and update_dict["contact_email"]:
                    store_obj.email = update_dict["contact_email"]
                if "logo_url" in update_dict and update_dict["logo_url"] and hasattr(Store, "logo_url"):
                    store_obj.logo_url = update_dict["logo_url"]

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
        if asset_type == "logo":
            setting.logo_url = asset_url
            doc_q = self.db.query(DocumentSetting).filter(DocumentSetting.tenant_id == tenant_id)
            if store_id is not None:
                doc_setting = doc_q.filter(DocumentSetting.store_id == store_id).first()
            else:
                doc_setting = doc_q.filter(DocumentSetting.store_id.is_(None)).first()
            if not doc_setting:
                doc_setting = DocumentSetting(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    logo_path=asset_url,
                )
                self.db.add(doc_setting)
            else:
                doc_setting.logo_path = asset_url

            if store_id is not None:
                store_obj = (
                    self.db.query(Store)
                    .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                    .first()
                )
                if store_obj and hasattr(Store, "logo_url"):
                    store_obj.logo_url = asset_url
        elif asset_type == "banner":
            setting.banner_url = asset_url
        elif asset_type == "favicon":
            setting.favicon_url = asset_url
        elif asset_type == "og_image":
            setting.og_image_url = asset_url

        self.db.commit()
        self.db.refresh(setting)
        return setting

    def get_public_storefront(
        self,
        tenant_id: Optional[int] = None,
        subdomain: Optional[str] = None,
        store_id: Optional[int] = None,
    ) -> Optional[StorefrontSetting]:
        query = self.db.query(StorefrontSetting)
        if subdomain:
            clean_sub = subdomain.strip().lower()
            query = query.filter(
                (StorefrontSetting.subdomain == clean_sub) |
                (StorefrontSetting.url_slug == clean_sub)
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
        return query.first()
