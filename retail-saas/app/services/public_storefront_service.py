from datetime import datetime
from decimal import Decimal
import json
import re
from typing import Dict, List, Optional
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.exceptions import AppException, ForbiddenException, NotFoundException
from app.core.redis_client import get_redis
from app.models.category import Category
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.order import Order, OrderTracking
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.store import Store
from app.models.storefront_setting import StorefrontSetting
from app.models.whatsapp import WhatsAppSetting
from app.schemas.inventory import StockOutRequest
from app.schemas.public_storefront import (
    PublicCartItemAddRequest,
    PublicCartItemResponse,
    PublicCartItemUpdateRequest,
    PublicCartResponse,
    PublicCheckoutRequest,
    PublicCheckoutResponse,
    PublicProductDetailResponse,
    PublicProductItem,
    PublicProductListResponse,
    PublicProductVariantItem,
    PublicStoreCategoryItem,
    PublicStoreProfileResponse,
)
from app.schemas.store import StoreShareLinkResponse
from app.services.inventory_service import InventoryService
from app.services.order_service import OrderService
from app.services.payment_service import PaymentService
from app.utils.constants import OrderStatus, PaymentStatus
from app.utils.gst_engine import calculate_line_tax, resolve_gst_rate
from app.utils.pagination import compute_total_pages


PUBLIC_CART_TTL = 86400 * 7
_PUBLIC_CARTS: Dict[str, dict] = {}


def _slugify_store(name: str, store_id: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug or f"store-{store_id}"


class PublicStorefrontService:
    def __init__(self, db: Session):
        self.db = db
        try:
            self.redis = get_redis()
        except Exception:
            self.redis = None

    def _get_storefront_setting(self, store: Store) -> Optional[StorefrontSetting]:
        setting = (
            self.db.query(StorefrontSetting)
            .filter(
                StorefrontSetting.tenant_id == store.tenant_id,
                StorefrontSetting.store_id == store.id,
            )
            .first()
        )
        if not setting:
            setting = (
                self.db.query(StorefrontSetting)
                .filter(
                    StorefrontSetting.tenant_id == store.tenant_id,
                    StorefrontSetting.store_id.is_(None),
                )
                .first()
            )
        return setting

    def _store_slug(self, store: Store, setting: Optional[StorefrontSetting]) -> str:
        if setting:
            if getattr(setting, "url_slug", None) and setting.url_slug.strip():
                return setting.url_slug.strip()
            if getattr(setting, "subdomain", None) and setting.subdomain.strip():
                return setting.subdomain.strip()
        if store.code:
            return store.code.lower()
        return _slugify_store(store.name, store.id)

    def _resolve_store_upi(self, store: Store) -> tuple[Optional[str], str]:
        upi_id = (getattr(store, "upi_id", None) or "").strip() or None
        payee = (getattr(store, "upi_payee_name", None) or "").strip() or store.name
        if not upi_id:
            wa = (
                self.db.query(WhatsAppSetting)
                .filter(
                    WhatsAppSetting.tenant_id == store.tenant_id,
                    WhatsAppSetting.store_id == store.id,
                )
                .first()
            )
            if wa and getattr(wa, "upi_vpa", None):
                upi_id = wa.upi_vpa.strip() or None
                if wa.upi_payee_name and not getattr(store, "upi_payee_name", None):
                    payee = wa.upi_payee_name.strip() or payee
        return upi_id, payee

    def resolve_public_store(self, store_ref: str) -> tuple[Store, Optional[StorefrontSetting], str]:
        ref = (store_ref or "").strip()
        if not ref:
            raise NotFoundException("Store reference is required")

        store = None
        setting = None

        if ref.isdigit():
            store = (
                self.db.query(Store)
                .filter(Store.id == int(ref), Store.is_active.is_(True))
                .first()
            )
        if store is None:
            lower_ref = ref.lower()
            setting = (
                self.db.query(StorefrontSetting)
                .filter(
                    (StorefrontSetting.url_slug == ref)
                    | (StorefrontSetting.subdomain == ref)
                    | (StorefrontSetting.custom_domain == lower_ref)
                )
                .order_by(StorefrontSetting.store_id.desc(), StorefrontSetting.id.asc())
                .first()
            )
            if setting:
                if setting.store_id is not None:
                    store = (
                        self.db.query(Store)
                        .filter(
                            Store.id == setting.store_id,
                            Store.tenant_id == setting.tenant_id,
                            Store.is_active.is_(True),
                        )
                        .first()
                    )
                else:
                    store = (
                        self.db.query(Store)
                        .filter(Store.tenant_id == setting.tenant_id, Store.is_active.is_(True))
                        .order_by(Store.is_main.desc(), Store.id.asc())
                        .first()
                    )

        if store is None:
            store = (
                self.db.query(Store)
                .filter(func.upper(Store.code) == ref.upper(), Store.is_active.is_(True))
                .first()
            )

        if store is None:
            raise NotFoundException("Online store not found or inactive")

        if setting is None:
            setting = self._get_storefront_setting(store)

        if setting is not None and setting.is_online is False:
            raise ForbiddenException("This online store is currently offline")

        slug = ref if (not ref.isdigit() and store) else self._store_slug(store, setting)
        if store and not ref.isdigit():
            slug = self._store_slug(store, setting) if setting and setting.store_id == store.id else ref

        return store, setting, slug

    def get_store_share_link(self, tenant_id: int, store_id: int) -> StoreShareLinkResponse:
        store = (
            self.db.query(Store)
            .filter(Store.id == store_id, Store.tenant_id == tenant_id, Store.is_active.is_(True))
            .first()
        )
        if not store:
            raise NotFoundException("Store not found or inactive")
        setting = self._get_storefront_setting(store)
        slug = self._store_slug(store, setting) if (setting and setting.store_id == store.id) else (store.code.lower() if store.code else str(store.id))
        upi_id, _ = self._resolve_store_upi(store)
        return StoreShareLinkResponse(
            store_id=store.id,
            store_name=store.name,
            store_code=store.code,
            store_slug=slug,
            catalogue_path=f"/store/{slug}",
            api_catalogue_path=f"/api/v1/public/stores/{slug}",
            api_products_path=f"/api/v1/public/stores/{slug}/products",
            is_online=setting.is_online if setting else True,
            guest_checkout=setting.guest_checkout if setting else True,
            upi_id=upi_id,
            upi_configured=bool(upi_id),
        )

    def _get_store_stock_map(self, tenant_id: int, store_id: int, product_ids: Optional[List[int]] = None) -> Dict[int, Decimal]:
        q = self.db.query(
            Inventory.product_id,
            func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000")),
        ).filter(
            Inventory.tenant_id == tenant_id,
            Inventory.store_id == store_id,
        )
        if product_ids is not None:
            if not product_ids:
                return {}
            q = q.filter(Inventory.product_id.in_(product_ids))
        rows = q.group_by(Inventory.product_id).all()
        return {int(pid): Decimal(str(qty or 0)) for pid, qty in rows}

    def get_public_store_profile(self, store_ref: str) -> PublicStoreProfileResponse:
        store, setting, slug = self.resolve_public_store(store_ref)
        upi_id, payee_name = self._resolve_store_upi(store)

        cats = (
            self.db.query(Category)
            .filter(
                Category.tenant_id == store.tenant_id,
                Category.is_active.is_(True),
                (Category.store_id.is_(None) | (Category.store_id == store.id)),
            )
            .order_by(Category.display_order.asc(), Category.name.asc())
            .all()
        )
        cat_name_map = {c.id: c.name for c in cats}

        in_stock_counts_rows = (
            self.db.query(Product.category_id, func.count(func.distinct(Product.id)))
            .join(Inventory, (Inventory.product_id == Product.id) & (Inventory.store_id == store.id))
            .filter(
                Product.tenant_id == store.tenant_id,
                Product.is_active.is_(True),
                Inventory.quantity > 0,
            )
            .group_by(Product.category_id)
            .all()
        )
        cat_prod_count = {int(cid): int(cnt) for cid, cnt in in_stock_counts_rows if cid is not None}

        cat_items = [
            PublicStoreCategoryItem(
                id=c.id,
                name=c.name,
                slug=getattr(c, "slug", None),
                description=c.description,
                image_url=getattr(c, "image_url", None),
                parent_id=c.parent_id,
                parent_name=cat_name_map.get(c.parent_id) if c.parent_id else None,
                product_count=cat_prod_count.get(c.id, 0),
            )
            for c in cats
        ]

        return PublicStoreProfileResponse(
            store_id=store.id,
            tenant_id=store.tenant_id,
            store_name=(setting.store_name if setting and setting.store_name and setting.store_id == store.id else store.name),
            store_code=store.code,
            store_slug=slug,
            tagline=setting.tagline if setting else "Your trusted neighborhood store — now online",
            logo_url=setting.logo_url if setting else None,
            banner_url=setting.banner_url if setting else None,
            primary_color=(setting.primary_color if setting else "#4f46e5"),
            accent_color=(setting.accent_color if setting else "#10b981"),
            theme_name=(setting.theme_name if setting else "modern_light"),
            address=store.address,
            city=store.city,
            state=store.state,
            pincode=store.pincode,
            phone=store.phone,
            email=store.email,
            is_online=setting.is_online if setting else True,
            is_maintenance_mode=bool(setting.is_maintenance_mode) if setting else False,
            maintenance_message=setting.maintenance_message if setting else None,
            guest_checkout=setting.guest_checkout if setting else False,
            show_out_of_stock=setting.show_out_of_stock if setting else True,
            enable_coupons=setting.enable_coupons if setting else True,
            wishlist_enabled=setting.wishlist_enabled if setting else True,
            upi_configured=bool(upi_id),
            upi_id=upi_id,
            upi_payee_name=payee_name,
            catalogue_path=f"/store/{slug}",
            api_catalogue_path=f"/api/v1/public/stores/{slug}",
            api_products_path=f"/api/v1/public/stores/{slug}/products",
            categories=cat_items,
        )

    def _to_public_product(
        self,
        store: Store,
        slug: str,
        product: Product,
        avail_stock: Decimal,
    ) -> PublicProductItem:
        selling = Decimal(str(getattr(product, "selling_price", getattr(product, "price", Decimal("0.00"))) or 0))
        mrp = Decimal(str(getattr(product, "mrp", selling) or selling))
        if mrp < selling:
            mrp = selling
        discount_pct = Decimal("0.00")
        if mrp > 0 and mrp > selling:
            discount_pct = (((mrp - selling) / mrp) * Decimal("100")).quantize(Decimal("0.01"))

        gst_rate = resolve_gst_rate(self.db, store.tenant_id, product)
        imgs = [img.image_url for img in (product.images or []) if getattr(img, "image_url", None)]
        if not imgs and product.image_url:
            imgs = [product.image_url]

        in_stock = avail_stock > 0
        min_alert = getattr(product, "min_stock_alert", 5) or 5
        if avail_stock <= 0:
            stock_status = "out_of_stock"
        elif avail_stock <= min_alert:
            stock_status = "low_stock"
        else:
            stock_status = "in_stock"

        return PublicProductItem(
            id=product.id,
            name=product.name,
            sku=product.sku,
            barcode=product.barcode,
            brand=getattr(product, "brand", None),
            price=selling,
            mrp=mrp,
            discount_percent=discount_pct,
            gst_rate=gst_rate,
            unit=getattr(product, "unit", "pcs") or "pcs",
            category_id=product.category_id,
            category_name=product.category.name if product.category else None,
            in_stock=in_stock,
            available_stock=max(Decimal("0.0000"), avail_stock),
            stock_status=stock_status,
            image_url=product.image_url or (imgs[0] if imgs else None),
            images=imgs,
            share_path=f"/store/{slug}/products/{product.id}",
            api_product_path=f"/api/v1/public/stores/{slug}/products/{product.id}",
        )

    def list_public_products(
        self,
        store_ref: str,
        category_id: Optional[int] = None,
        search: Optional[str] = None,
        in_stock: Optional[bool] = None,
        sort: str = "name_asc",
        page: int = 1,
        page_size: int = 24,
    ) -> PublicProductListResponse:
        store, setting, slug = self.resolve_public_store(store_ref)

        query = self.db.query(Product).filter(
            Product.tenant_id == store.tenant_id,
            Product.is_active.is_(True),
        )
        if category_id is not None:
            query = query.filter(Product.category_id == category_id)
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.filter(
                Product.name.ilike(term)
                | Product.sku.ilike(term)
                | (Product.barcode == search.strip())
                | Product.brand.ilike(term)
            )

        stock_filter_required = in_stock
        if stock_filter_required is None and setting is not None and setting.show_out_of_stock is False:
            stock_filter_required = True

        inv_sub = (
            self.db.query(
                Inventory.product_id.label("pid"),
                func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000")).label("qty"),
            )
            .filter(
                Inventory.tenant_id == store.tenant_id,
                Inventory.store_id == store.id,
            )
            .group_by(Inventory.product_id)
            .subquery()
        )

        # Counts before pagination & in_stock filter
        all_prod_ids = [r[0] for r in query.with_entities(Product.id).all()]
        stock_map_all = self._get_store_stock_map(store.tenant_id, store.id, all_prod_ids)
        in_stock_count = sum(1 for pid in all_prod_ids if stock_map_all.get(pid, Decimal("0")) > 0)
        out_of_stock_count = max(0, len(all_prod_ids) - in_stock_count)

        if stock_filter_required is True:
            query = query.join(inv_sub, inv_sub.c.pid == Product.id).filter(inv_sub.c.qty > 0)
        elif stock_filter_required is False:
            query = query.outerjoin(inv_sub, inv_sub.c.pid == Product.id).filter(
                func.coalesce(inv_sub.c.qty, Decimal("0")) <= 0
            )

        if sort == "price_asc":
            query = query.order_by(Product.selling_price.asc(), Product.id.asc())
        elif sort == "price_desc":
            query = query.order_by(Product.selling_price.desc(), Product.id.asc())
        elif sort == "newest":
            query = query.order_by(Product.id.desc())
        else:
            query = query.order_by(Product.name.asc(), Product.id.asc())

        total = query.count()
        rows = query.offset((page - 1) * page_size).limit(page_size).all()
        items = [
            self._to_public_product(
                store,
                slug,
                p,
                stock_map_all.get(p.id, Decimal("0.0000")),
            )
            for p in rows
        ]

        return PublicProductListResponse(
            store_id=store.id,
            store_name=store.name,
            store_slug=slug,
            items=items,
            total=total,
            in_stock_count=in_stock_count,
            out_of_stock_count=out_of_stock_count,
            page=page,
            page_size=page_size,
            total_pages=compute_total_pages(total, page_size),
        )

    def get_public_product_detail(self, store_ref: str, product_id: int) -> PublicProductDetailResponse:
        store, _, slug = self.resolve_public_store(store_ref)
        product = (
            self.db.query(Product)
            .filter(
                Product.id == product_id,
                Product.tenant_id == store.tenant_id,
                Product.is_active.is_(True),
            )
            .first()
        )
        if not product:
            raise NotFoundException(f"Product #{product_id} not found or inactive")

        stock_map = self._get_store_stock_map(store.tenant_id, store.id, [product.id])
        base = self._to_public_product(store, slug, product, stock_map.get(product.id, Decimal("0.0000")))

        active_variants = [
            PublicProductVariantItem(
                id=v.id,
                variant_name=v.variant_name,
                sku=v.sku,
                barcode=v.barcode,
                size=v.size,
                color=v.color,
                price=Decimal(str(v.selling_price if v.selling_price is not None else base.price)),
                is_active=v.is_active,
            )
            for v in (product.variant_list or [])
            if v.is_active
        ]

        return PublicProductDetailResponse(
            **base.model_dump(),
            store_id=store.id,
            store_name=store.name,
            store_slug=slug,
            description=product.description,
            hsn_code=product.hsn_code,
            variants=active_variants,
        )

    # ------------------------------------------------------------------
    # Public Guest Cart (Session/Token Based)
    # ------------------------------------------------------------------

    def _cart_key(self, tenant_id: int, store_id: int, guest_token: str) -> str:
        return f"public_cart:{tenant_id}:{store_id}:{guest_token}"

    def _load_guest_cart(self, tenant_id: int, store_id: int, guest_token: str) -> dict:
        key = self._cart_key(tenant_id, store_id, guest_token)
        if self.redis:
            try:
                raw = self.redis.get(key)
                if raw:
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8")
                    return json.loads(raw)
            except Exception:
                pass
        return _PUBLIC_CARTS.get(key, {"items": {}})

    def _save_guest_cart(self, tenant_id: int, store_id: int, guest_token: str, cart: dict) -> None:
        key = self._cart_key(tenant_id, store_id, guest_token)
        if self.redis:
            try:
                self.redis.setex(key, PUBLIC_CART_TTL, json.dumps(cart))
            except Exception:
                pass
        _PUBLIC_CARTS[key] = cart

    def _delete_guest_cart(self, tenant_id: int, store_id: int, guest_token: str) -> None:
        key = self._cart_key(tenant_id, store_id, guest_token)
        if self.redis:
            try:
                self.redis.delete(key)
            except Exception:
                pass
        _PUBLIC_CARTS.pop(key, None)

    @staticmethod
    def _item_key(product_id: int, variant_id: Optional[int]) -> str:
        return f"{product_id}:{variant_id or 0}"

    def _build_guest_cart_response(
        self,
        store: Store,
        slug: str,
        guest_token: str,
        cart: dict,
    ) -> PublicCartResponse:
        raw_items = cart.get("items", {})
        if not raw_items:
            return PublicCartResponse(
                guest_token=guest_token,
                store_id=store.id,
                store_name=store.name,
                store_slug=slug,
            )

        parsed_entries = []
        prod_ids = set()
        variant_ids = set()
        for ikey, qty in raw_items.items():
            parts = str(ikey).split(":")
            pid = int(parts[0])
            vid = int(parts[1]) if len(parts) > 1 and int(parts[1]) > 0 else None
            prod_ids.add(pid)
            if vid:
                variant_ids.add(vid)
            parsed_entries.append((pid, vid, int(qty)))

        prods = {
            p.id: p
            for p in self.db.query(Product)
            .filter(Product.tenant_id == store.tenant_id, Product.id.in_(prod_ids), Product.is_active.is_(True))
            .all()
        }
        variants = (
            {
                v.id: v
                for v in self.db.query(ProductVariant)
                .filter(ProductVariant.tenant_id == store.tenant_id, ProductVariant.id.in_(variant_ids), ProductVariant.is_active.is_(True))
                .all()
            }
            if variant_ids
            else {}
        )
        stock_map = self._get_store_stock_map(store.tenant_id, store.id, list(prod_ids))

        cart_items: List[PublicCartItemResponse] = []
        subtotal = Decimal("0.00")
        tax_total = Decimal("0.00")
        total_qty = 0
        all_in_stock = True

        for pid, vid, qty in parsed_entries:
            p = prods.get(pid)
            if not p or qty <= 0:
                continue
            v = variants.get(vid) if vid else None
            unit_price = Decimal(
                str(
                    (v.selling_price if (v and v.selling_price is not None) else getattr(p, "selling_price", getattr(p, "price", 0)))
                    or 0
                )
            )
            gst_rate = resolve_gst_rate(self.db, store.tenant_id, p)
            tax_info = calculate_line_tax(Decimal(qty), unit_price, Decimal("0.00"), gst_rate, same_state=True)
            avail = stock_map.get(pid, Decimal("0.0000"))
            in_stock = avail >= Decimal(qty)
            if not in_stock:
                all_in_stock = False

            subtotal += tax_info["taxable_amount"]
            tax_total += tax_info["gst_amount"]
            total_qty += qty
            cart_items.append(
                PublicCartItemResponse(
                    product_id=pid,
                    variant_id=vid,
                    variant_name=v.variant_name if v else None,
                    name=p.name,
                    sku=v.sku if v else p.sku,
                    quantity=qty,
                    unit_price=unit_price,
                    gst_rate=gst_rate,
                    tax_amount=tax_info["gst_amount"],
                    line_total=tax_info["total_amount"],
                    available_stock=max(Decimal("0.0000"), avail),
                    in_stock=in_stock,
                    image_url=p.image_url,
                    share_path=f"/store/{slug}/products/{pid}",
                )
            )

        return PublicCartResponse(
            guest_token=guest_token,
            store_id=store.id,
            store_name=store.name,
            store_slug=slug,
            items=cart_items,
            subtotal=subtotal.quantize(Decimal("0.01")),
            tax_amount=tax_total.quantize(Decimal("0.01")),
            total_amount=(subtotal + tax_total).quantize(Decimal("0.01")),
            total_items=total_qty,
            all_items_in_stock=all_in_stock,
        )

    def get_guest_cart(self, store_ref: str, guest_token: Optional[str]) -> PublicCartResponse:
        store, _, slug = self.resolve_public_store(store_ref)
        token = (guest_token or "").strip() or uuid.uuid4().hex
        cart = self._load_guest_cart(store.tenant_id, store.id, token)
        return self._build_guest_cart_response(store, slug, token, cart)

    def add_to_guest_cart(
        self,
        store_ref: str,
        payload: PublicCartItemAddRequest,
        header_token: Optional[str] = None,
    ) -> PublicCartResponse:
        store, _, slug = self.resolve_public_store(store_ref)
        token = (payload.guest_token or header_token or "").strip() or uuid.uuid4().hex

        prod = (
            self.db.query(Product)
            .filter(
                Product.id == payload.product_id,
                Product.tenant_id == store.tenant_id,
                Product.is_active.is_(True),
            )
            .first()
        )
        if not prod:
            raise NotFoundException(f"Product #{payload.product_id} not found or inactive")

        if payload.variant_id is not None:
            variant = (
                self.db.query(ProductVariant)
                .filter(
                    ProductVariant.id == payload.variant_id,
                    ProductVariant.product_id == prod.id,
                    ProductVariant.tenant_id == store.tenant_id,
                    ProductVariant.is_active.is_(True),
                )
                .first()
            )
            if not variant:
                raise NotFoundException("Product variant not found or inactive")

        cart = self._load_guest_cart(store.tenant_id, store.id, token)
        items = cart.setdefault("items", {})
        ikey = self._item_key(payload.product_id, payload.variant_id)
        new_qty = int(items.get(ikey, 0)) + payload.quantity

        stock_map = self._get_store_stock_map(store.tenant_id, store.id, [payload.product_id])
        avail = stock_map.get(payload.product_id, Decimal("0.0000"))
        if avail < Decimal(new_qty):
            raise AppException(
                f"Insufficient stock for '{prod.name}' in {store.name} (Available: {avail}, Requested: {new_qty})"
            )

        items[ikey] = new_qty
        self._save_guest_cart(store.tenant_id, store.id, token, cart)
        return self._build_guest_cart_response(store, slug, token, cart)

    def update_guest_cart_item(
        self,
        store_ref: str,
        product_id: int,
        payload: PublicCartItemUpdateRequest,
        header_token: Optional[str] = None,
    ) -> PublicCartResponse:
        store, _, slug = self.resolve_public_store(store_ref)
        token = (payload.guest_token or header_token or "").strip()
        if not token:
            raise AppException("guest_token is required to update guest cart")

        cart = self._load_guest_cart(store.tenant_id, store.id, token)
        items = cart.setdefault("items", {})
        ikey = self._item_key(product_id, payload.variant_id)

        if payload.quantity == 0:
            items.pop(ikey, None)
        else:
            prod = (
                self.db.query(Product)
                .filter(Product.id == product_id, Product.tenant_id == store.tenant_id, Product.is_active.is_(True))
                .first()
            )
            if not prod:
                raise NotFoundException("Product not found or inactive")
            stock_map = self._get_store_stock_map(store.tenant_id, store.id, [product_id])
            avail = stock_map.get(product_id, Decimal("0.0000"))
            if avail < Decimal(payload.quantity):
                raise AppException(
                    f"Insufficient stock for '{prod.name}' in {store.name} (Available: {avail}, Requested: {payload.quantity})"
                )
            items[ikey] = payload.quantity

        self._save_guest_cart(store.tenant_id, store.id, token, cart)
        return self._build_guest_cart_response(store, slug, token, cart)

    def remove_from_guest_cart(
        self,
        store_ref: str,
        product_id: int,
        variant_id: Optional[int],
        guest_token: Optional[str],
    ) -> PublicCartResponse:
        store, _, slug = self.resolve_public_store(store_ref)
        token = (guest_token or "").strip()
        if not token:
            raise AppException("guest_token is required")
        cart = self._load_guest_cart(store.tenant_id, store.id, token)
        cart.get("items", {}).pop(self._item_key(product_id, variant_id), None)
        self._save_guest_cart(store.tenant_id, store.id, token, cart)
        return self._build_guest_cart_response(store, slug, token, cart)

    def clear_guest_cart(self, store_ref: str, guest_token: Optional[str]) -> PublicCartResponse:
        store, _, slug = self.resolve_public_store(store_ref)
        token = (guest_token or "").strip() or uuid.uuid4().hex
        self._delete_guest_cart(store.tenant_id, store.id, token)
        return PublicCartResponse(
            guest_token=token,
            store_id=store.id,
            store_name=store.name,
            store_slug=slug,
        )

    # ------------------------------------------------------------------
    # Public Checkout (Unauthenticated Customer Order Placement)
    # ------------------------------------------------------------------

    def public_checkout(
        self,
        store_ref: str,
        payload: PublicCheckoutRequest,
        header_token: Optional[str] = None,
    ) -> PublicCheckoutResponse:
        store, setting, slug = self.resolve_public_store(store_ref)
        if setting is not None and setting.is_maintenance_mode:
            raise ForbiddenException(
                setting.maintenance_message or "Store is currently under maintenance. Checkout is temporarily paused."
            )
        if setting is not None and setting.guest_checkout is False:
            raise ForbiddenException("Guest checkout is disabled for this store")

        if payload.delivery_type == "delivery" and not (payload.delivery_address or "").strip():
            raise AppException("Delivery address is required for home delivery orders")

        token = (payload.guest_token or header_token or "").strip() or None

        # Idempotency check
        idem_key = (payload.idempotency_key or "").strip() or None
        if idem_key and self.redis:
            try:
                cached = self.redis.get(f"idempotency:public_order:{store.id}:{idem_key}")
                if cached:
                    if isinstance(cached, bytes):
                        cached = cached.decode("utf-8")
                    existing_order = self.db.query(Order).filter(Order.id == int(cached), Order.store_id == store.id).first()
                    if existing_order:
                        cust = self.db.query(Customer).filter(Customer.id == existing_order.customer_id).first()
                        pmt = (
                            self.db.query(Payment)
                            .filter(Payment.order_id == existing_order.id)
                            .order_by(Payment.id.desc())
                            .first()
                        )
                        qr_info = None
                        if existing_order.payment_method == "UPI":
                            qr_info = PaymentService(self.db, store.tenant_id).generate_qr_payload(existing_order.id)
                        return PublicCheckoutResponse(
                            order_id=existing_order.id,
                            order_number=existing_order.order_number,
                            store_id=store.id,
                            store_name=store.name,
                            store_slug=slug,
                            customer_id=existing_order.customer_id or 0,
                            customer_name=cust.name if cust else payload.customer_name,
                            customer_phone=cust.phone if cust else payload.customer_phone,
                            status=existing_order.status,
                            payment_method=payload.payment_method,
                            payment_status=existing_order.payment_status,
                            delivery_type=payload.delivery_type,
                            subtotal=existing_order.subtotal,
                            discount_amount=existing_order.discount_amount,
                            tax_amount=existing_order.tax_amount,
                            total_amount=existing_order.total_amount,
                            payment_id=pmt.id if pmt else None,
                            upi_id=qr_info["upi_id"] if qr_info else None,
                            payee_name=qr_info.get("payee_name") if qr_info else None,
                            qr_payload=qr_info["qr_payload"] if qr_info else None,
                            qr_code_base64=qr_info["qr_code_base64"] if qr_info else None,
                            qr_url=f"/api/v1/payments/qr/{existing_order.id}?mode=preview" if qr_info else None,
                            message="Order placed successfully",
                            created_at=existing_order.created_at or datetime.utcnow(),
                        )
            except Exception:
                pass

        # Collect checkout line requests from payload.items or guest cart
        line_specs = []
        used_guest_cart = False
        if payload.items:
            line_specs = [(i.product_id, i.variant_id, i.quantity) for i in payload.items]
        elif token:
            cart = self._load_guest_cart(store.tenant_id, store.id, token)
            raw_items = cart.get("items", {})
            for ikey, qty in raw_items.items():
                parts = str(ikey).split(":")
                pid = int(parts[0])
                vid = int(parts[1]) if len(parts) > 1 and int(parts[1]) > 0 else None
                line_specs.append((pid, vid, int(qty)))
            used_guest_cart = True

        if not line_specs:
            raise AppException("Your cart is empty. Add products before checkout.")

        prod_ids = list({pid for pid, _, _ in line_specs})
        prods = {
            p.id: p
            for p in self.db.query(Product)
            .filter(Product.tenant_id == store.tenant_id, Product.id.in_(prod_ids), Product.is_active.is_(True))
            .all()
        }
        stock_map = self._get_store_stock_map(store.tenant_id, store.id, prod_ids)

        # Validate per-product total qty against store stock
        qty_by_prod: Dict[int, int] = {}
        for pid, _, qty in line_specs:
            if pid not in prods:
                raise NotFoundException(f"Product #{pid} not found or inactive")
            qty_by_prod[pid] = qty_by_prod.get(pid, 0) + qty

        for pid, req_qty in qty_by_prod.items():
            avail = stock_map.get(pid, Decimal("0.0000"))
            if avail < Decimal(req_qty):
                raise AppException(
                    f"Insufficient stock for '{prods[pid].name}' in {store.name} (Available: {avail}, Requested: {req_qty})"
                )

        # Compute line prices & GST
        order_subtotal = Decimal("0.00")
        order_cgst = Decimal("0.00")
        order_sgst = Decimal("0.00")
        order_igst = Decimal("0.00")
        order_tax = Decimal("0.00")
        resolved_lines = []

        for pid, vid, qty in line_specs:
            prod = prods[pid]
            variant = None
            if vid is not None:
                variant = (
                    self.db.query(ProductVariant)
                    .filter(
                        ProductVariant.id == vid,
                        ProductVariant.product_id == pid,
                        ProductVariant.tenant_id == store.tenant_id,
                        ProductVariant.is_active.is_(True),
                    )
                    .first()
                )
                if not variant:
                    raise NotFoundException(f"Product variant #{vid} not found or inactive")

            unit_price = Decimal(
                str(
                    (variant.selling_price if (variant and variant.selling_price is not None) else getattr(prod, "selling_price", getattr(prod, "price", 0)))
                    or 0
                )
            )
            gst_enabled = True if (setting is None or setting.gst_invoice_enabled) else False
            gst_rate = resolve_gst_rate(self.db, store.tenant_id, prod) if gst_enabled else Decimal("0.00")
            t_info = calculate_line_tax(
                quantity=Decimal(qty),
                unit_price=unit_price,
                discount=Decimal("0.00"),
                gst_rate=gst_rate,
                same_state=payload.same_state,
            )
            order_subtotal += t_info["taxable_amount"]
            order_cgst += t_info["cgst_amount"]
            order_sgst += t_info["sgst_amount"]
            order_igst += t_info["igst_amount"]
            order_tax += t_info["gst_amount"]
            resolved_lines.append((prod, variant, qty, unit_price, t_info))

        order_svc = OrderService(self.db)
        discount_amount = Decimal("0.00")
        if payload.coupon_code:
            if setting is not None and setting.enable_coupons is False:
                raise ForbiddenException("Coupons are disabled for this store")
            coupon = order_svc._validate_coupon(
                tenant_id=store.tenant_id,
                coupon_code=payload.coupon_code,
                order_amount=order_subtotal,
            )
            discount_amount = order_svc._calculate_coupon_discount(coupon, order_subtotal)

        order_total = max(Decimal("0.00"), (order_subtotal - discount_amount + order_tax).quantize(Decimal("0.01")))

        # Find or create store-scoped Customer by phone
        digits = re.sub(r"\D", "", payload.customer_phone)
        last10 = digits[-10:] if len(digits) >= 10 else digits
        customer = (
            self.db.query(Customer)
            .filter(
                Customer.tenant_id == store.tenant_id,
                Customer.status == "active",
                (Customer.store_id == store.id) | (Customer.store_id.is_(None)),
                Customer.phone.ilike(f"%{last10}"),
            )
            .order_by(Customer.store_id.desc())
            .first()
        )
        if not customer:
            customer = Customer(
                tenant_id=store.tenant_id,
                store_id=store.id,
                name=payload.customer_name,
                phone=last10,
                email=payload.customer_email,
                address=payload.delivery_address,
                status="active",
            )
            self.db.add(customer)
            self.db.flush()

        final_address = (payload.delivery_address or "").strip() or (customer.address or "Store Pickup Counter")
        order_number = f"ORD-PUB-{datetime.utcnow().strftime('%y%m%d%H%M')}-{uuid.uuid4().hex[:6].upper()}"

        try:
            order = Order(
                tenant_id=store.tenant_id,
                store_id=store.id,
                customer_id=customer.id,
                order_number=order_number,
                order_type="online",
                status=OrderStatus.PENDING.value,
                subtotal=order_subtotal.quantize(Decimal("0.01")),
                discount_amount=discount_amount.quantize(Decimal("0.01")),
                cgst_amount=order_cgst.quantize(Decimal("0.01")),
                sgst_amount=order_sgst.quantize(Decimal("0.01")),
                igst_amount=order_igst.quantize(Decimal("0.01")),
                tax_amount=order_tax.quantize(Decimal("0.01")),
                round_off=Decimal("0.00"),
                total_amount=order_total,
                payment_method=payload.payment_method.upper(),
                payment_status="pending",
                delivery_address=final_address,
                notes=f"Public Storefront ({payload.delivery_type.capitalize()}) | {payload.notes or ''}".strip(" |"),
            )
            self.db.add(order)
            self.db.flush()

            for prod, variant, qty, unit_price, t_info in resolved_lines:
                self.db.add(
                    OrderItem(
                        order_id=order.id,
                        product_id=prod.id,
                        variant_id=variant.id if variant else None,
                        quantity=qty,
                        unit_price=unit_price,
                        discount_amount=Decimal("0.00"),
                        cgst_amount=t_info["cgst_amount"],
                        sgst_amount=t_info["sgst_amount"],
                        igst_amount=t_info["igst_amount"],
                        tax_amount=t_info["gst_amount"],
                        total_amount=t_info["total_amount"],
                        notes=f"Public item: {prod.name}",
                    )
                )

            try:
                from app.models.delivery import Delivery
                self.db.add(
                    Delivery(
                        tenant_id=store.tenant_id,
                        order_id=order.id,
                        status="pending",
                        is_cod=(payload.payment_method == "cod"),
                    )
                )
                self.db.add(
                    OrderTracking(
                        order_id=order.id,
                        status="pending",
                        remarks=f"Public storefront order placed ({payload.delivery_type})",
                    )
                )
            except Exception:
                pass

            # Deduct store inventory atomically per product when auto_sync_inventory is enabled
            auto_sync_inv = True if (setting is None or setting.auto_sync_inventory) else False
            if auto_sync_inv:
                inv_svc = InventoryService(self.db)
                for pid, req_qty in qty_by_prod.items():
                    inv_svc.stock_out(
                        tenant_id=store.tenant_id,
                        data=StockOutRequest(
                            store_id=store.id,
                            product_id=pid,
                            quantity=req_qty,
                            notes=f"Public Online Store Checkout #{order_number}",
                        ),
                        commit=False,
                    )

            pmt = None
            if payload.payment_method == "upi":
                pmt = Payment(
                    tenant_id=store.tenant_id,
                    order_id=order.id,
                    customer_id=customer.id,
                    payment_method="upi",
                    amount=order_total,
                    status=PaymentStatus.PENDING.value,
                )
                self.db.add(pmt)
                self.db.flush()

            self.db.commit()
            self.db.refresh(order)

            try:
                from app.services.notification_events import emit_order_event
                emit_order_event(self.db, order=order, event_type="online_placed")
            except Exception:
                pass

            if used_guest_cart and token:
                self._delete_guest_cart(store.tenant_id, store.id, token)

            if idem_key and self.redis:
                try:
                    self.redis.setex(f"idempotency:public_order:{store.id}:{idem_key}", 3600, str(order.id))
                except Exception:
                    pass

            qr_info = None
            if payload.payment_method == "upi":
                qr_info = PaymentService(self.db, store.tenant_id).generate_qr_payload(order.id)

            return PublicCheckoutResponse(
                order_id=order.id,
                order_number=order.order_number,
                store_id=store.id,
                store_name=store.name,
                store_slug=slug,
                customer_id=customer.id,
                customer_name=customer.name,
                customer_phone=customer.phone,
                status=order.status,
                payment_method=payload.payment_method,
                payment_status=order.payment_status,
                delivery_type=payload.delivery_type,
                subtotal=order.subtotal,
                discount_amount=order.discount_amount,
                tax_amount=order.tax_amount,
                total_amount=order.total_amount,
                payment_id=pmt.id if pmt else None,
                upi_id=qr_info["upi_id"] if qr_info else None,
                payee_name=qr_info.get("payee_name") if qr_info else None,
                qr_payload=qr_info["qr_payload"] if qr_info else None,
                qr_code_base64=qr_info["qr_code_base64"] if qr_info else None,
                qr_url=f"/api/v1/payments/qr/{order.id}?mode=preview" if qr_info else None,
                message="Order placed successfully! Thank you for shopping with us.",
                created_at=order.created_at or datetime.utcnow(),
            )
        except Exception:
            self.db.rollback()
            raise

    def get_public_custom_page(self, store_ref: str, slug: str):
        store, setting, _ = self.resolve_public_store(store_ref)
        from app.models.storefront_custom_page import StorefrontCustomPage
        from app.schemas.storefront import StorefrontCustomPageResponse
        clean_slug = (slug or "").strip().lower()
        q = self.db.query(StorefrontCustomPage).filter(
            StorefrontCustomPage.tenant_id == store.tenant_id,
            StorefrontCustomPage.slug == clean_slug,
            StorefrontCustomPage.is_published.is_(True),
        )
        page = q.filter(StorefrontCustomPage.store_id == store.id).first()
        if not page:
            page = q.filter(StorefrontCustomPage.store_id.is_(None)).first()
        if not page:
            raise NotFoundException(f"Page '{clean_slug}' not found")
        return StorefrontCustomPageResponse.model_validate(page)
