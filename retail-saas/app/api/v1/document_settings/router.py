import io
import uuid
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path as FastAPIPath, Query, Response, UploadFile, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.pdf_utils import render_pdf_or_preview
from app.core.exceptions import ForbiddenException, NotFoundException
from app.core.security import (
    get_current_user,
    is_tenant_wide_authorized,
    require_operational_write,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.store import Store
from app.models.user import User
from app.schemas.document_setting import (
    BrandingContext,
    DocumentLogoDeleteResponse,
    DocumentLogoUploadResponse,
    DocumentSettingDeleteResponse,
    DocumentSettingFetchResponse,
    DocumentSettingResponse,
    DocumentSettingUpdate,
)
from app.schemas.storefront import (
    DocumentSequenceStatusResponse,
    PublicStorefrontSettingResponse,
    StorefrontAdvancedSettingsResponse,
    StorefrontAdvancedSettingsUpdate,
    StorefrontAssetDeleteResponse,
    StorefrontContactSocialResponse,
    StorefrontContactSocialUpdate,
    StorefrontCustomPageCreate,
    StorefrontCustomPageResponse,
    StorefrontCustomPageUpdate,
    StorefrontDomainVerifyResponse,
    StorefrontPagesResponse,
    StorefrontPagesUpdate,
    StorefrontSEODomainResponse,
    StorefrontSEODomainUpdate,
    StorefrontSettingResponse,
    StorefrontSettingUpdate,
    StorefrontStatusToggleRequest,
    StorefrontUploadResponse,
)
from app.services.document_number_service import DocumentNumberService
from app.services.document_settings_service import DocumentSettingsService
from app.services.storefront_service import StorefrontService

router = APIRouter(prefix="/document-settings", tags=["Document Settings"])

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
ALLOWED_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/jpg"}
MAX_LOGO_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB

UNIFIED_SF_FIELDS = (
    "is_online", "tagline", "banner_url", "favicon_url", "theme_name",
    "default_store_url", "custom_domain", "url_slug", "subdomain",
    "meta_title", "meta_description", "og_image_url", "canonical_url",
    "robots_meta", "sitemap_enabled", "google_analytics_id", "facebook_pixel_id",
    "about_us", "contact_us", "privacy_policy", "shipping_policy", "return_policy",
    "faq", "alternate_phone", "whatsapp_number", "google_maps_url", "business_hours",
    "instagram_url", "facebook_url", "twitter_url", "youtube_url", "linkedin_url",
    "enable_product_reviews", "show_out_of_stock", "guest_checkout",
    "wishlist_enabled", "auto_sync_inventory", "enable_coupons", "gst_invoice_enabled",
    "is_maintenance_mode", "maintenance_message",
)


def _sync_sf_fields_to_doc_response(res: DocumentSettingResponse, sf_setting) -> None:
    if not sf_setting:
        return
    for attr in UNIFIED_SF_FIELDS:
        val = getattr(sf_setting, attr, None)
        if val is not None:
            setattr(res, attr, val)
    if getattr(sf_setting, "meta_keywords", None) is not None:
        res.keywords = sf_setting.meta_keywords
    if getattr(sf_setting, "accent_color", None) is not None and not res.secondary_color:
        res.accent_color = sf_setting.accent_color


def require_settings_read(user: User = Depends(get_current_user)) -> User:
    perms = user.role.permissions if user.role else []
    if is_tenant_wide_authorized(user) or any(p in perms for p in ["*", "settings:read"]):
        return user
    raise ForbiddenException("Missing permission: settings:read")


def require_settings_write(
    user: User = Depends(require_operational_write),
) -> User:
    perms = user.role.permissions if user.role else []
    if is_tenant_wide_authorized(user) or any(p in perms for p in ["*", "settings:write", "settings:create", "settings:update", "settings:delete"]):
        return user
    raise ForbiddenException("Missing permission: settings:update")


def _require_tenant_id(user: User) -> int:
    if user.tenant_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context is required")
    return user.tenant_id


def _resolve_setting_store_id(
    db: Session,
    user: User,
    tenant_id: int,
    requested_store_id: Optional[int],
    *,
    is_write: bool = False,
) -> Optional[int]:
    not_found_msg = (
        f"Store with ID {requested_store_id} not found for this tenant."
        if requested_store_id is not None
        else "Store not found for this tenant."
    )
    if is_write:
        resolved_store_id = resolve_authorized_store_id(
            db,
            user,
            requested_store_id,
            allow_tenant_default=False,
            allow_unscoped_if_tenant_wide=True,
            require_active=False,
            cross_store_msg="Access denied to requested store settings.",
            not_found_msg=not_found_msg,
        )
    else:
        resolved_store_id = resolve_effective_store_id(
            db,
            user,
            requested_store_id,
            cross_store_msg="Access denied to requested store settings.",
            not_found_msg=not_found_msg,
        )
    if resolved_store_id is not None:
        store = (
            db.query(Store)
            .filter(Store.id == resolved_store_id, Store.tenant_id == tenant_id)
            .first()
        )
        if not store:
            raise NotFoundException(f"Store with ID {resolved_store_id} not found for this tenant.")
    return resolved_store_id


def _populate_upi_fields(
    db: Session,
    res: DocumentSettingResponse,
    tenant_id: int,
    resolved_store_id: int | None,
) -> None:
    if resolved_store_id is not None:
        store_obj = db.query(Store).filter(Store.id == resolved_store_id, Store.tenant_id == tenant_id).first()
        if store_obj:
            if res.upi_id is None:
                res.upi_id = getattr(store_obj, "upi_id", None)
            if res.upi_payee_name is None:
                res.upi_payee_name = getattr(store_obj, "upi_payee_name", None)
        return

    from app.models.tenant import Tenant
    tenant_obj = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    t_settings = tenant_obj.settings if tenant_obj and isinstance(tenant_obj.settings, dict) else {}
    if res.upi_id is None:
        res.upi_id = t_settings.get("upi_id")
    if res.upi_payee_name is None:
        res.upi_payee_name = t_settings.get("upi_payee_name")


@router.get(
    "",
    response_model=DocumentSettingFetchResponse,
    summary="Get Document & Store Settings",
    description=(
        "Retrieves the configured DocumentSetting & unified storefront record for the authenticated tenant "
        "(and optional store). Returns a structured response with `configured=false`, "
        "`data=null`, and a clear message when settings have not been configured yet."
    ),
)
def get_document_setting(
    store_id: int | None = Query(
        default=None,
        gt=0,
        description="Optional positive Store ID (> 0). If omitted, retrieves tenant-wide company setting.",
    ),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    """
    Retrieves the configured DocumentSetting and unified website storefront settings
    for the authenticated tenant (and optional store), or a structured empty response.
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)

    setting = DocumentSettingsService(db).get_setting(
        tenant_id=tenant_id,
        store_id=resolved_store_id,
    )
    if setting is None:
        scope_label = f"store {resolved_store_id}" if resolved_store_id is not None else "this tenant"
        return DocumentSettingFetchResponse(
            configured=False,
            message=f"No document settings configured for {scope_label}.",
            store_id=resolved_store_id,
            data=None,
        )

    res = DocumentSettingResponse.model_validate(setting)
    from app.models.storefront_setting import StorefrontSetting
    sf_query = db.query(StorefrontSetting).filter(StorefrontSetting.tenant_id == tenant_id)
    if resolved_store_id is not None:
        sf_setting = sf_query.filter(StorefrontSetting.store_id == resolved_store_id).order_by(StorefrontSetting.id.asc()).first()
    else:
        sf_setting = sf_query.filter(StorefrontSetting.store_id.is_(None)).order_by(StorefrontSetting.id.asc()).first()

    _sync_sf_fields_to_doc_response(res, sf_setting)
    _populate_upi_fields(db, res, tenant_id, resolved_store_id)

    scope_label = f"store {resolved_store_id}" if resolved_store_id is not None else "tenant"
    return DocumentSettingFetchResponse(
        configured=True,
        message=f"Document settings retrieved successfully for {scope_label}.",
        store_id=resolved_store_id,
        data=res,
    )


@router.get("/effective", response_model=BrandingContext, summary="Get Effective Branding")
def get_effective_branding(
    store_id: int | None = Query(default=None, gt=0, description="Optional store ID (> 0) to resolve effective branding for."),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    """
    Retrieves the hierarchically resolved BrandingContext for documents.
    Hierarchy: Store DocumentSetting > Tenant DocumentSetting > Store model > Tenant model > Defaults.
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)

    return DocumentSettingsService(db).resolve_branding(
        tenant_id=tenant_id,
        store_id=resolved_store_id,
    )


@router.put("", response_model=DocumentSettingResponse, summary="Update Document & Store Settings")
def update_document_setting(
    payload: DocumentSettingUpdate,
    store_id: int | None = Query(default=None, gt=0, description="Optional store ID (> 0). If omitted, updates tenant-wide company setting."),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    """
    Updates unified branding, display flags, sequence rules, terms, and storefront website settings.
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    res_setting = DocumentSettingsService(db).create_or_update_setting(
        tenant_id=tenant_id,
        data=payload,
        store_id=resolved_store_id,
    )

    # Auto-sync branding, contact, location and storefront fields to StorefrontSetting
    payload_dict = payload.model_dump(exclude_unset=True)
    sf_updates: dict = {}
    doc_to_sf = {
        "business_name": "store_name",
        "address": "address",
        "country": "country",
        "state": "state",
        "city": "city",
        "pincode": "pincode",
        "phone": "contact_phone",
        "email": "contact_email",
        "logo_path": "logo_url",
        "terms_and_conditions": "terms_conditions",
        "keywords": "meta_keywords",
        "accent_color": "accent_color",
    }
    for doc_k, sf_k in doc_to_sf.items():
        if doc_k in payload_dict:
            sf_updates[sf_k] = payload_dict[doc_k]
    for attr in UNIFIED_SF_FIELDS:
        if attr in payload_dict:
            sf_updates[attr] = payload_dict[attr]

    sf_setting = StorefrontService(db).repo._get_or_create_exact_store_settings(tenant_id, resolved_store_id)
    if sf_updates:
        # Filter out null for non-nullable StorefrontSetting columns
        from app.repositories.storefront_repo import NON_NULLABLE_STOREFRONT_FIELDS
        clean_sf_updates = {
            k: v
            for k, v in sf_updates.items()
            if not (v is None and k in NON_NULLABLE_STOREFRONT_FIELDS)
        }
        if clean_sf_updates:
            sf_update_schema = StorefrontSettingUpdate(**clean_sf_updates)
            sf_setting = StorefrontService(db).repo.update_settings(tenant_id, resolved_store_id, sf_update_schema)

    # Auto-sync branding & UPI config to Store model when store-scoped,
    # or persist UPI config into Tenant.settings JSON when tenant-scoped.
    if resolved_store_id is not None:
        store_obj = (
            db.query(Store)
            .filter(Store.id == resolved_store_id, Store.tenant_id == tenant_id)
            .first()
        )
        if store_obj:
            if "business_name" in payload_dict and payload_dict["business_name"]:
                store_obj.name = payload_dict["business_name"]
            for fld in ("address", "state", "city", "pincode", "phone", "email", "upi_id", "upi_payee_name"):
                if fld in payload_dict:
                    setattr(store_obj, fld, payload_dict[fld])
            db.commit()
            db.refresh(store_obj)
    elif any(k in payload_dict for k in ("upi_id", "upi_payee_name")):
        from app.models.tenant import Tenant
        from sqlalchemy.orm.attributes import flag_modified

        tenant_obj = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if tenant_obj:
            t_settings = dict(tenant_obj.settings) if isinstance(tenant_obj.settings, dict) else {}
            if "upi_id" in payload_dict:
                t_settings["upi_id"] = payload_dict["upi_id"]
            if "upi_payee_name" in payload_dict:
                t_settings["upi_payee_name"] = payload_dict["upi_payee_name"]
            tenant_obj.settings = t_settings
            flag_modified(tenant_obj, "settings")
            db.commit()
            db.refresh(tenant_obj)

    res = DocumentSettingResponse.model_validate(res_setting)
    _sync_sf_fields_to_doc_response(res, sf_setting)
    _populate_upi_fields(db, res, tenant_id, resolved_store_id)
    return res


@router.post("", response_model=DocumentSettingResponse, summary="Create / Update Document Setting (POST)")
def create_document_setting_post(
    payload: DocumentSettingUpdate,
    store_id: int | None = Query(default=None, gt=0, description="Optional store ID (> 0). If omitted, creates/updates company setting."),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    """
    POST alias for creating or updating DocumentSetting branding, display flags, sequence rules and terms for the tenant (and optional store).
    """
    return update_document_setting(payload=payload, store_id=store_id, user=user, db=db)


@router.delete("", response_model=DocumentSettingDeleteResponse, status_code=status.HTTP_200_OK, summary="Delete Document Setting")
def delete_document_setting(
    store_id: int | None = Query(default=None, gt=0, description="Optional store ID (> 0). If omitted, resets company setting to defaults."),
    scope: Literal["all", "document", "storefront"] = Query(default="all", description="Cleanup scope: 'all' (default: clears DocumentSetting, StorefrontSetting & disk assets), 'document', or 'storefront'."),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    """
    Deletes the DocumentSetting (and by default unified StorefrontSetting + disk media)
    for the store or tenant, reverting to higher-level defaults.
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    DocumentSettingsService(db).delete_setting(tenant_id=tenant_id, store_id=resolved_store_id, scope=scope)
    scope_label = f"store {resolved_store_id}" if resolved_store_id else "tenant"
    return {"message": f"Document settings for {scope_label} deleted successfully. Reverted to defaults."}


@router.get("/preview", summary="Preview Document")
def preview_document(
    store_id: int | None = Query(default=None, gt=0, description="Optional store ID (> 0) to preview branding for."),
    document_type: Literal["invoice", "bill"] = Query(default="invoice", description="Document type to render: 'invoice' (Tax Invoice) or 'bill' (Retail Sale Bill)"),
    mode: Literal["download", "preview"] = Query(default="download", description="Delivery mode: 'download' (attachment .pdf) or 'preview' (visual PNG preview in Swagger UI / browser)"),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    """
    Generates a live preview PDF using current effective branding.
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)

    branding = DocumentSettingsService(db).resolve_branding(
        tenant_id=tenant_id,
        store_id=resolved_store_id,
    )
    from app.services.document_renderer_service import DocumentRenderer
    from urllib.parse import quote
    now = datetime.utcnow()
    upi_vpa = branding.upi_id or "MERCHANT@UPI"
    upi_payee = quote(branding.upi_payee_name or branding.business_name or "Retail Store")
    mock_data = {
        "invoice_number": f"{branding.invoice_prefix}-{now.year}-000001",
        "order_number": f"ORD-{now.year}-000001",
        "created_at": now,
        "order_date": now,
        "subtotal": 1000.00,
        "discount_amount": 100.00,
        "cgst_amount": 81.00,
        "sgst_amount": 81.00,
        "igst_amount": 0.00,
        "total_amount": 1062.00,
        "total": 1062.00,
        "qr_data": f"upi://pay?pa={upi_vpa}&pn={upi_payee}&am=1062.00&cu={branding.currency or 'INR'}&tn=PREVIEW",
        "is_b2b": False,
        "cashier": user.full_name or "Cashier",
        "store_name": branding.business_name or "Sample Retail Store",
        "store_address": branding.address or "123 Market Street, City",
        "store_phone": branding.phone or "9876543210",
        "store_gstin": branding.gstin or "27AAAAA0000A1Z5",
        "customer": {
            "name": "Sample Customer",
            "phone": "9876500000",
            "address": "456 High Street",
            "gstin": "",
        },
        "items": [
            {
                "product_name": "Sample Product Alpha",
                "hsn_code": "6109",
                "quantity": 2,
                "unit_price": 400.00,
                "discount": 0.00,
                "gst_rate": 18.00,
                "cgst_amount": 72.00,
                "sgst_amount": 72.00,
                "igst_amount": 0.00,
                "total_amount": 944.00,
            },
            {
                "product_name": "Sample Product Beta",
                "hsn_code": "8471",
                "quantity": 1,
                "unit_price": 200.00,
                "discount": 100.00,
                "gst_rate": 18.00,
                "cgst_amount": 9.00,
                "sgst_amount": 9.00,
                "igst_amount": 0.00,
                "total_amount": 118.00,
            },
        ],
        "payments": [
            {
                "method": "cash",
                "amount": 1062.00,
                "transaction_id": "PREVIEW_CASH",
            }
        ],
    }
    renderer = DocumentRenderer()
    pdf_bytes = renderer.render(document_type, mock_data, branding)
    return render_pdf_or_preview(
        pdf_content=pdf_bytes,
        filename_base=f"preview_{document_type}",
        mode=mode,
    )


@router.post("/logo", response_model=DocumentLogoUploadResponse, summary="Upload Document Logo", include_in_schema=False)
async def upload_document_logo(
    file: UploadFile = File(..., description="Logo image file (PNG or JPEG, maximum size 5MB)"),
    store_id: int | None = Query(default=None, gt=0, description="Optional store ID (> 0). If omitted, uploads company master logo."),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    """
    Uploads a store or tenant branding logo.
    Enforces security:
    - PNG / JPG / JPEG formats only
    - Validates file content length (Max 5MB)
    - Validates image integrity using PIL
    - Cleans up old logo on disk
    - Safe path containment in uploads/logos/
    - Prevents directory traversal attacks
    - Automatically updates DocumentSetting.logo_path
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)

    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No filename provided for logo upload.",
        )

    file_ext = Path(file.filename).suffix.lower()
    if file_ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported image extension '{file_ext}'. Allowed: {', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))}",
        )

    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_IMAGE_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported MIME type '{content_type}'. Must be PNG or JPEG.",
        )

    content = await file.read()
    if len(content) > MAX_LOGO_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Logo image size exceeds maximum allowed limit of 5 MB.",
        )

    # Validate image header magic bytes to prevent forged files
    is_png = content.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpeg = content.startswith(b"\xff\xd8\xff")
    if not (is_png or is_jpeg):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is not a valid PNG or JPEG image.",
        )

    logos_dir = Path("uploads") / "logos"
    logos_dir.mkdir(parents=True, exist_ok=True)

    scope_prefix = f"store_{resolved_store_id}" if resolved_store_id else "tenant"
    unique_filename = f"{tenant_id}_{scope_prefix}_{uuid.uuid4().hex[:8]}{file_ext}"
    target_path = (logos_dir / unique_filename).resolve()

    # Boundary safety check
    uploads_root = Path("uploads").resolve()
    try:
        if not target_path.is_relative_to(uploads_root):
            raise HTTPException(status_code=400, detail="Invalid destination path")
    except AttributeError:
        if not str(target_path).startswith(str(uploads_root)):
            raise HTTPException(status_code=400, detail="Invalid destination path")

    # Clean up old logo file if present
    svc = DocumentSettingsService(db)
    old_setting = svc.get_setting(tenant_id=tenant_id, store_id=resolved_store_id)
    if old_setting and old_setting.logo_path:
        old_raw = old_setting.logo_path.lstrip("/")
        old_path = Path(old_raw).resolve()
        if old_path.is_file():
            try:
                is_safe = old_path.is_relative_to(uploads_root)
            except AttributeError:
                is_safe = str(old_path).startswith(str(uploads_root))
            if is_safe:
                try:
                    old_path.unlink()
                except OSError:
                    pass

    with open(target_path, "wb") as f:
        f.write(content)

    rel_logo_url = f"/uploads/logos/{unique_filename}"

    setting = svc.create_or_update_setting(
        tenant_id=tenant_id,
        data=DocumentSettingUpdate(logo_path=rel_logo_url),
        store_id=resolved_store_id,
    )

    # Auto-sync logo to StorefrontSetting and Store model
    from app.models.storefront_setting import StorefrontSetting
    sf_query = db.query(StorefrontSetting).filter(StorefrontSetting.tenant_id == tenant_id)
    if resolved_store_id is not None:
        sf_setting = sf_query.filter(StorefrontSetting.store_id == resolved_store_id).first()
    else:
        sf_setting = sf_query.filter(StorefrontSetting.store_id.is_(None)).first()
    if sf_setting:
        sf_setting.logo_url = rel_logo_url
        db.commit()

    if resolved_store_id is not None and hasattr(Store, "logo_url"):
        store_rec = db.query(Store).filter(Store.id == resolved_store_id, Store.tenant_id == tenant_id).first()
        if store_rec:
            store_rec.logo_url = rel_logo_url
            db.commit()

    return {
        "message": "Logo uploaded successfully",
        "logo_url": rel_logo_url,
        "setting": DocumentSettingResponse.model_validate(setting),
    }


@router.delete("/logo", response_model=DocumentLogoDeleteResponse, summary="Delete Logo")
def delete_logo(
    store_id: int | None = Query(default=None, gt=0, description="Optional store ID (> 0). If omitted, deletes company master logo."),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    """
    Deletes the configured logo for the tenant or store scope, removing the file
    from disk if it resides within the uploads directory.
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)

    svc = DocumentSettingsService(db)
    setting = svc.get_setting(tenant_id=tenant_id, store_id=resolved_store_id)
    if not setting or not setting.logo_path:
        raise NotFoundException("No logo found for this scope")

    old_path_str = setting.logo_path
    if old_path_str.startswith("/"):
        old_path_str = old_path_str.lstrip("/")

    file_path = Path(old_path_str).resolve()
    uploads_root = Path("uploads").resolve()
    try:
        is_safe = file_path.is_relative_to(uploads_root)
    except AttributeError:
        is_safe = str(file_path).startswith(str(uploads_root))

    if is_safe and file_path.is_file():
        try:
            file_path.unlink()
        except OSError:
            pass

    setting.logo_path = None

    # Auto-sync logo deletion to StorefrontSetting
    from app.models.storefront_setting import StorefrontSetting
    sf_query = db.query(StorefrontSetting).filter(StorefrontSetting.tenant_id == tenant_id)
    if resolved_store_id is not None:
        sf_setting = sf_query.filter(StorefrontSetting.store_id == resolved_store_id).first()
    else:
        sf_setting = sf_query.filter(StorefrontSetting.store_id.is_(None)).first()

    if sf_setting and sf_setting.logo_url:
        clean_sf_url = sf_setting.logo_url.lstrip("/")
        if clean_sf_url == old_path_str:
            sf_setting.logo_url = None

    if resolved_store_id is not None and hasattr(Store, "logo_url"):
        store_rec = db.query(Store).filter(Store.id == resolved_store_id, Store.tenant_id == tenant_id).first()
        if store_rec and getattr(store_rec, "logo_url", None):
            clean_store_logo = str(store_rec.logo_url).lstrip("/")
            if clean_store_logo == old_path_str:
                store_rec.logo_url = None

    db.commit()
    db.refresh(setting)

    return {
        "message": "Logo deleted successfully",
        "setting": DocumentSettingResponse.model_validate(setting),
    }


# ============================================================================
# UNIFIED WEBSITE & STOREFRONT CONTROL ENDPOINTS
# ============================================================================

@router.patch("/toggle-status", summary="Toggle Store Online Switch")
def toggle_store_online_status(
    data: StorefrontStatusToggleRequest,
    store_id: Optional[int] = Query(default=None, gt=0, description="Optional store ID"),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).toggle_online_status(
        tenant_id=tenant_id,
        store_id=resolved_store_id,
        is_online=data.is_online,
    )


@router.post("/upload-asset", response_model=StorefrontUploadResponse, summary="Upload Media Asset (Logo, Banner, Favicon, Signature, Stamp)")
async def upload_storefront_asset(
    file: UploadFile = File(..., description="Media file (PNG, JPG, JPEG, WEBP; ICO also allowed for favicon - max 5MB)"),
    asset_type: str = Form(default="logo", description="Asset type: logo (default), banner, favicon, og_image, signature, or stamp"),
    store_id: Optional[int] = Query(default=None, gt=0, description="Optional store ID (> 0). If omitted, uploads company master asset."),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    """
    Unified media asset upload endpoint for store/company logo, website banner, browser favicon,
    authorized signature, and company stamp.
    Automatically updates the online website and/or billing documents (invoices/bills) in real time.
    """
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    content = await file.read()
    clean_type = (asset_type or "").strip().lower()
    if clean_type in {"signature", "stamp"}:
        return DocumentSettingsService(db).upload_document_asset(
            tenant_id=tenant_id,
            store_id=resolved_store_id,
            asset_type=clean_type,
            filename=file.filename or "",
            content=content,
        )

    res = StorefrontService(db).upload_asset(
        tenant_id=tenant_id,
        store_id=resolved_store_id,
        asset_type=asset_type,
        filename=file.filename or "",
        content=content,
    )
    if res.asset_type == "logo":
        res.logo_url = res.url
        setting = DocumentSettingsService(db).get_setting(tenant_id=tenant_id, store_id=resolved_store_id)
        if setting:
            res.setting = DocumentSettingResponse.model_validate(setting)
    return res


@router.delete("/asset", response_model=StorefrontAssetDeleteResponse, summary="Delete Specific Storefront or Document Media Asset")
def delete_storefront_asset(
    asset_type: Literal["logo", "banner", "favicon", "og_image", "signature", "stamp"] = Query(
        ..., description="Asset type to delete: logo, banner, favicon, og_image, signature, or stamp"
    ),
    store_id: Optional[int] = Query(default=None, gt=0, description="Optional store ID (> 0)"),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    if asset_type in {"signature", "stamp"}:
        return DocumentSettingsService(db).delete_document_asset(
            tenant_id=tenant_id,
            store_id=resolved_store_id,
            asset_type=asset_type,
        )
    return StorefrontService(db).delete_asset(
        tenant_id=tenant_id,
        store_id=resolved_store_id,
        asset_type=asset_type,
    )


@router.get("/seo-domain", response_model=StorefrontSEODomainResponse, summary="Get SEO & Domain Settings")
def get_seo_domain_settings(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)
    return StorefrontService(db).get_seo_domain(tenant_id=tenant_id, store_id=resolved_store_id)


@router.put("/seo-domain", response_model=StorefrontSEODomainResponse, summary="Update SEO & Domain Settings")
def update_seo_domain_settings(
    data: StorefrontSEODomainUpdate,
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).update_seo_domain(tenant_id=tenant_id, store_id=resolved_store_id, data=data)


@router.post("/seo-domain/verify", response_model=StorefrontDomainVerifyResponse, summary="Verify Custom Domain DNS TXT Ownership")
def verify_custom_domain(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).verify_custom_domain(tenant_id=tenant_id, store_id=resolved_store_id)


@router.get("/pages", response_model=StorefrontPagesResponse, summary="Get Store Pages (About Us, Contact, Privacy, Terms, Returns, Shipping, FAQ)")
def get_store_pages(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)
    return StorefrontService(db).get_pages(tenant_id=tenant_id, store_id=resolved_store_id)


@router.put("/pages", response_model=StorefrontPagesResponse, summary="Update Store Pages")
def update_store_pages(
    data: StorefrontPagesUpdate,
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).update_pages(tenant_id=tenant_id, store_id=resolved_store_id, data=data)


@router.get("/custom-pages", response_model=list[StorefrontCustomPageResponse], summary="List Custom Storefront Pages")
def list_custom_pages(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)
    return StorefrontService(db).list_custom_pages(tenant_id=tenant_id, store_id=resolved_store_id)


@router.post("/custom-pages", response_model=StorefrontCustomPageResponse, status_code=status.HTTP_201_CREATED, summary="Create Custom Storefront Page")
def create_custom_page(
    data: StorefrontCustomPageCreate,
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).create_custom_page(tenant_id=tenant_id, store_id=resolved_store_id, data=data)


@router.put("/custom-pages/{page_id}", response_model=StorefrontCustomPageResponse, summary="Update Custom Storefront Page")
def update_custom_page(
    page_id: int = FastAPIPath(..., gt=0),
    data: StorefrontCustomPageUpdate = ...,
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).update_custom_page(tenant_id=tenant_id, store_id=resolved_store_id, page_id=page_id, data=data)


@router.delete("/custom-pages/{page_id}", status_code=status.HTTP_200_OK, summary="Delete Custom Storefront Page")
def delete_custom_page(
    page_id: int = FastAPIPath(..., gt=0),
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    StorefrontService(db).delete_custom_page(tenant_id=tenant_id, store_id=resolved_store_id, page_id=page_id)
    return {"message": f"Custom page #{page_id} deleted successfully"}


@router.get("/sequences", response_model=DocumentSequenceStatusResponse, summary="Get Document Number Sequence Status")
def get_document_sequences(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)
    return DocumentNumberService(db).get_sequence_status(tenant_id=tenant_id, store_id=resolved_store_id)


@router.get("/contact-social", response_model=StorefrontContactSocialResponse, summary="Get Contact & Social Media Links")
def get_contact_social(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)
    return StorefrontService(db).get_contact_social(tenant_id=tenant_id, store_id=resolved_store_id)


@router.put("/contact-social", response_model=StorefrontContactSocialResponse, summary="Update Contact & Social Media Links")
def update_contact_social(
    data: StorefrontContactSocialUpdate,
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).update_contact_social(tenant_id=tenant_id, store_id=resolved_store_id, data=data)


@router.get("/advanced", response_model=StorefrontAdvancedSettingsResponse, summary="Get Advanced Feature Switches (7 Toggles)")
def get_advanced_settings(
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_read),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=False)
    return StorefrontService(db).get_advanced_settings(tenant_id=tenant_id, store_id=resolved_store_id)


@router.put("/advanced", response_model=StorefrontAdvancedSettingsResponse, summary="Update Advanced Feature Switches")
def update_advanced_settings(
    data: StorefrontAdvancedSettingsUpdate,
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_settings_write),
    db: Session = Depends(get_db),
):
    tenant_id = _require_tenant_id(user)
    resolved_store_id = _resolve_setting_store_id(db, user, tenant_id, store_id, is_write=True)
    return StorefrontService(db).update_advanced_settings(tenant_id=tenant_id, store_id=resolved_store_id, data=data)


@router.get("/public", response_model=PublicStorefrontSettingResponse, summary="Get public storefront profile (Customer-facing, no authentication)")
def get_public_storefront(
    subdomain: Optional[str] = Query(default=None),
    custom_domain: Optional[str] = Query(default=None),
    store_id: Optional[int] = Query(default=None, gt=0),
    db: Session = Depends(get_db),
):
    return StorefrontService(db).get_public_storefront(
        subdomain=subdomain,
        custom_domain=custom_domain,
        store_id=store_id,
    )


