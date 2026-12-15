from typing import Literal, Optional
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundException
from app.models.document_setting import DocumentSetting
from app.models.store import Store
from app.models.storefront_setting import StorefrontSetting
from app.models.tenant import Tenant
from app.repositories.storefront_repo import _safe_unlink_upload
from app.schemas.document_setting import BrandingContext, DocumentSettingCreate, DocumentSettingUpdate


NON_NULLABLE_DOC_FIELDS = {"padding_length", "invoice_start_number", "show_gstin", "show_qr", "show_signature", "show_payment_details"}


class DocumentSettingsService:
    def __init__(self, db: Session):
        self.db = db

    def get_setting(self, tenant_id: int, store_id: Optional[int] = None) -> Optional[DocumentSetting]:
        query = self.db.query(DocumentSetting).filter(DocumentSetting.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(DocumentSetting.store_id == store_id)
        else:
            query = query.filter(DocumentSetting.store_id.is_(None))
        return query.order_by(DocumentSetting.id.asc()).first()

    def create_or_update_setting(
        self,
        tenant_id: int,
        data: DocumentSettingCreate | DocumentSettingUpdate,
        store_id: Optional[int] = None,
    ) -> DocumentSetting:
        store = None
        if store_id is not None:
            store = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not store:
                raise NotFoundException(f"Store with ID {store_id} not found for this tenant.")

        setting = self.get_setting(tenant_id, store_id=store_id)
        is_new = setting is None
        if is_new:
            setting = DocumentSetting(
                tenant_id=tenant_id,
                store_id=store_id,
            )
            # Inherit baseline non-nullable flags & sequence rules from tenant master setting
            if store_id is not None:
                tenant_master = self.get_setting(tenant_id, store_id=None)
                if tenant_master is not None:
                    for inherit_key in (
                        *NON_NULLABLE_DOC_FIELDS,
                        "currency",
                        "currency_symbol",
                        "timezone",
                        "date_format",
                        "time_format",
                        "sequence_reset_frequency",
                        "document_template",
                        "primary_color",
                        "secondary_color",
                    ):
                        t_val = getattr(tenant_master, inherit_key, None)
                        if t_val is not None:
                            setattr(setting, inherit_key, t_val)
            self.db.add(setting)

        payload = data.model_dump(exclude_unset=True) if hasattr(data, "model_dump") else data.dict(exclude_unset=True)
        for key, value in payload.items():
            if not hasattr(setting, key):
                continue
            if value is None and key in NON_NULLABLE_DOC_FIELDS:
                continue
            setattr(setting, key, value)

        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            setting = self.get_setting(tenant_id, store_id=store_id)
            if not setting:
                raise
            for key, value in payload.items():
                if not hasattr(setting, key):
                    continue
                if value is None and key in NON_NULLABLE_DOC_FIELDS:
                    continue
                setattr(setting, key, value)
            self.db.commit()
        self.db.refresh(setting)
        return setting

    def delete_setting(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        *,
        scope: Literal["all", "document", "storefront"] = "all",
    ) -> bool:
        if store_id is not None:
            store = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not store:
                raise NotFoundException(f"Store with ID {store_id} not found for this tenant.")

        setting = self.get_setting(tenant_id, store_id=store_id)
        sf_query = self.db.query(StorefrontSetting).filter(StorefrontSetting.tenant_id == tenant_id)
        sf_setting = (
            sf_query.filter(StorefrontSetting.store_id == store_id if store_id is not None else StorefrontSetting.store_id.is_(None))
            .order_by(StorefrontSetting.id.asc())
            .first()
        )

        if scope == "document" and not setting:
            scope_lbl = f"store {store_id}" if store_id else "tenant"
            raise NotFoundException(f"Document setting for {scope_lbl} not found.")
        if scope == "storefront" and not sf_setting:
            scope_lbl = f"store {store_id}" if store_id else "tenant"
            raise NotFoundException(f"Storefront setting for {scope_lbl} not found.")
        if scope == "all" and not setting and not sf_setting:
            scope_lbl = f"store {store_id}" if store_id else "tenant"
            raise NotFoundException(f"Document setting for {scope_lbl} not found.")

        if scope in {"all", "document"} and setting:
            logo_to_unlink = setting.logo_path
            sig_to_unlink = getattr(setting, "signature_image_url", None)
            self.db.delete(setting)
            self.db.commit()
            _safe_unlink_upload(logo_to_unlink)
            _safe_unlink_upload(sig_to_unlink)

        if scope in {"all", "storefront"} and sf_setting:
            from app.repositories.storefront_repo import StorefrontRepository
            StorefrontRepository(self.db).delete_storefront_setting(tenant_id, store_id)

        return True

    def _get_sf_fallback(self, tenant_id: int, store_id: Optional[int]) -> Optional[StorefrontSetting]:
        sf_row = None
        if store_id is not None:
            sf_row = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == tenant_id,
                    StorefrontSetting.store_id == store_id,
                )
                .order_by(StorefrontSetting.id.asc())
                .first()
            )
        if not sf_row:
            sf_row = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == tenant_id,
                    StorefrontSetting.store_id.is_(None),
                )
                .order_by(StorefrontSetting.id.asc())
                .first()
            )
        return sf_row

    def resolve_branding(self, tenant_id: int, store_id: Optional[int] = None) -> BrandingContext:
        """
        Resolves effective document branding using standard inheritance hierarchy:
        1. Store-level DocumentSetting overrides
        2. Tenant-level DocumentSetting overrides
        3. Store model details
        4. Tenant model & StorefrontSetting details
        5. Default values
        """
        store_setting = self.get_setting(tenant_id, store_id=store_id) if store_id else None
        tenant_setting = self.get_setting(tenant_id, store_id=None)
        sf_fallback = self._get_sf_fallback(tenant_id, store_id)

        store = (
            self.db.query(Store)
            .filter(Store.id == store_id, Store.tenant_id == tenant_id)
            .first()
            if store_id
            else None
        )
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        t_settings = tenant.settings if tenant and isinstance(tenant.settings, dict) else {}

        def _pick_str(attr: str, default: str = "") -> str:
            for obj in (store_setting, tenant_setting):
                if obj is not None:
                    val = getattr(obj, attr, None)
                    if val is not None and str(val).strip() != "":
                        return str(val)
            return default

        def _pick_store_str(store_attr: str, setting_attr: Optional[str] = None) -> str:
            """Store override -> exact Store model field -> Tenant DocumentSetting."""
            s_attr = setting_attr or store_attr
            if store_setting is not None:
                val = getattr(store_setting, s_attr, None)
                if val is not None and str(val).strip() != "":
                    return str(val)
            if store is not None:
                s_val = getattr(store, store_attr, None)
                if s_val is not None and str(s_val).strip() != "":
                    return str(s_val)
            if tenant_setting is not None:
                t_val = getattr(tenant_setting, s_attr, None)
                if t_val is not None and str(t_val).strip() != "":
                    return str(t_val)
            return ""

        branch_name = (store.name.strip() if store and store.name else "")
        branch_code = (store.code.strip() if store and getattr(store, "code", None) else "")

        # Resolve Business Name (Store setting > Store name when tenant setting absent > Tenant setting > Store name > Tenant name)
        business_name = _pick_str("business_name")
        if not business_name:
            if store and store.name:
                business_name = store.name
            elif tenant and tenant.name:
                business_name = tenant.name
            elif sf_fallback and sf_fallback.store_name and sf_fallback.store_name != "RetailOS Shop":
                business_name = sf_fallback.store_name

        # Resolve Structured Address (selected store's own address fields take precedence over tenant master)
        country = _pick_str("country") or (sf_fallback.country if sf_fallback and sf_fallback.country else "")
        state = _pick_store_str("state") or (sf_fallback.state if sf_fallback and sf_fallback.state else "")
        city = _pick_store_str("city") or (sf_fallback.city if sf_fallback and sf_fallback.city else "")
        pincode = _pick_store_str("pincode") or (sf_fallback.pincode if sf_fallback and sf_fallback.pincode else "")

        address = ""
        if store_setting is not None:
            s_addr = getattr(store_setting, "address", None)
            if s_addr is not None and str(s_addr).strip() != "":
                address = str(s_addr)
        if not address and store is not None and store.address and str(store.address).strip():
            addr_parts = [p for p in [store.address, store.city, store.state, store.pincode] if p and str(p).strip()]
            address = ", ".join(addr_parts)
        if not address:
            address = _pick_str("address")
        if not address:
            if t_settings.get("address"):
                address = str(t_settings.get("address"))
            elif sf_fallback and sf_fallback.address:
                address = sf_fallback.address

        phone = _pick_store_str("phone")
        if not phone:
            if t_settings.get("phone"):
                phone = str(t_settings.get("phone"))
            elif sf_fallback:
                phone = sf_fallback.contact_phone or sf_fallback.whatsapp_number or ""

        email = _pick_store_str("email")
        if not email:
            if tenant and tenant.email:
                email = tenant.email
            elif sf_fallback and sf_fallback.contact_email:
                email = sf_fallback.contact_email

        website = _pick_str("website") or (str(t_settings.get("website")) if t_settings.get("website") else "")
        gstin = _pick_store_str("gstin") or (tenant.gstin if tenant and tenant.gstin else "")

        # Resolve UPI ID & Payee Name
        upi_id = None
        upi_payee_name = None
        if store and getattr(store, "upi_id", None):
            upi_id = store.upi_id.strip() or None
            upi_payee_name = getattr(store, "upi_payee_name", None)
        elif t_settings.get("upi_id"):
            upi_id = str(t_settings.get("upi_id")).strip() or None
            upi_payee_name = t_settings.get("upi_payee_name")

        # Resolve Display Flags
        flag_src = store_setting if store_setting is not None else tenant_setting
        show_gstin = flag_src.show_gstin if flag_src is not None else True
        show_qr = flag_src.show_qr if flag_src is not None else True
        show_signature = flag_src.show_signature if flag_src is not None else False
        show_payment_details = flag_src.show_payment_details if flag_src is not None else True

        # Resolve Logo
        logo_url = _pick_str("logo_path") or None
        if not logo_url and store and getattr(store, "logo_url", None):
            logo_url = getattr(store, "logo_url")
        if not logo_url and t_settings.get("logo_url"):
            logo_url = str(t_settings.get("logo_url"))
        if not logo_url and sf_fallback and sf_fallback.logo_url:
            logo_url = sf_fallback.logo_url

        signature_image_url = _pick_str("signature_image_url") or None

        return BrandingContext(
            business_name=business_name,
            branch_name=branch_name,
            branch_code=branch_code,
            address=address,
            country=country,
            state=state,
            city=city,
            pincode=pincode,
            phone=phone,
            email=email,
            website=website,
            gstin=gstin,
            pan_number=_pick_str("pan_number"),
            cin_number=_pick_str("cin_number"),
            fssai_license=_pick_str("fssai_license"),
            currency=_pick_str("currency", "INR") or "INR",
            currency_symbol=_pick_str("currency_symbol", "₹") or "₹",
            timezone=_pick_str("timezone", "Asia/Kolkata") or "Asia/Kolkata",
            date_format=_pick_str("date_format", "DD/MM/YYYY") or "DD/MM/YYYY",
            time_format=_pick_str("time_format", "12h") or "12h",
            upi_id=upi_id,
            upi_payee_name=upi_payee_name or business_name or None,
            bank_account_details=_pick_str("bank_account_details"),
            footer_text=_pick_str("footer_text"),
            terms_and_conditions=_pick_str("terms_and_conditions"),
            invoice_prefix=_pick_str("invoice_prefix", "INV") or "INV",
            bill_prefix=_pick_str("bill_prefix", "BILL") or "BILL",
            padding_length=(
                (store_setting.padding_length if store_setting and getattr(store_setting, "padding_length", None) else None)
                or (tenant_setting.padding_length if tenant_setting and getattr(tenant_setting, "padding_length", None) else None)
                or 6
            ),
            invoice_start_number=(
                (store_setting.invoice_start_number if store_setting and getattr(store_setting, "invoice_start_number", None) else None)
                or (tenant_setting.invoice_start_number if tenant_setting and getattr(tenant_setting, "invoice_start_number", None) else None)
                or 1
            ),
            sequence_reset_frequency=_pick_str("sequence_reset_frequency", "yearly") or "yearly",
            document_template=_pick_str("document_template", "modern") or "modern",
            primary_color=_pick_str("primary_color", "#1E3A8A") or "#1E3A8A",
            secondary_color=_pick_str("secondary_color", "#059669") or "#059669",
            show_gstin=show_gstin,
            show_qr=show_qr,
            show_signature=show_signature,
            show_payment_details=show_payment_details,
            logo_url=logo_url,
            signature_image_url=signature_image_url,
        )
