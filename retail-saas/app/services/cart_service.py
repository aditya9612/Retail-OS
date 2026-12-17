
import json
import time
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.core.redis_client import get_redis
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.services.audit_service import AuditService
from app.services.coupon_service import CouponService
from app.utils.gst_engine import aggregate_taxes, calculate_line_tax, resolve_gst_rate
from app.utils.validators import validate_quantity_for_uom


CART_TTL_SECONDS = 3600
MONEY = Decimal("0.01")
ZERO = Decimal("0.00")
_MEMORY_CARTS: dict[str, tuple[float, str]] = {}


def _money(value: Decimal) -> Decimal:
    return Decimal(str(value)).quantize(MONEY, rounding=ROUND_HALF_UP)


def _empty_cart() -> dict:
    return {
        "cart_id": None,
        "store_id": None,
        "customer_id": None,
        "same_state": True,
        "discount_amount": "0.00",
        "coupon_code": None,
        "payment_method": "cash",
        "place_of_supply": None,
        "bill_date": None,
        "notes": None,
        "customer_name": None,
        "customer_phone": None,
        "customer_email": None,
        "customer_gstin": None,
        "customer_address": None,
        "pending_order_id": None,
        "pending_order_number": None,
        "payment_id": None,
        "items": [],
    }


class CartService:
    def __init__(self, db: Session):
        self.db = db
        try:
            self.redis = get_redis()
        except Exception:
            self.redis = None

    def _active_store_key(self, tenant_id: int, user_id: int) -> str:
        return f"cart_active_store:{tenant_id}:{user_id}"

    def _get_active_store_id(self, tenant_id: int, user_id: int) -> int:
        key = self._active_store_key(tenant_id, user_id)
        raw = None
        if self.redis is not None:
            try:
                raw = self.redis.get(key)
            except Exception:
                raw = None
        if not raw:
            raw = self._memory_get(key)
        if raw:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                val = int(raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
        return 0

    def _set_active_store_id(self, tenant_id: int, user_id: int, store_id: int | None) -> None:
        key = self._active_store_key(tenant_id, user_id)
        if not store_id or int(store_id) <= 0:
            if self.redis is not None:
                try:
                    self.redis.delete(key)
                except Exception:
                    pass
            _MEMORY_CARTS.pop(key, None)
            return

        payload = str(int(store_id))
        saved = False
        if self.redis is not None:
            try:
                self.redis.setex(key, CART_TTL_SECONDS, payload)
                saved = True
            except Exception:
                saved = False
        if not saved:
            self._memory_set(key, payload)

    def _cart_key(self, tenant_id: int, user_id: int, store_id: int | None = None, cart_id: int | None = None) -> str:
        if cart_id is not None and int(cart_id) > 0:
            return f"cart:{tenant_id}:{user_id}:{int(cart_id)}"
        sid = int(store_id) if store_id is not None and int(store_id) > 0 else self._get_active_store_id(tenant_id, user_id)
        return f"cart:{tenant_id}:{user_id}:{sid}"

    def _memory_get(self, key: str) -> str | None:
        entry = _MEMORY_CARTS.get(key)
        if not entry:
            return None

        expires_at, payload = entry

        if expires_at < time.time():
            _MEMORY_CARTS.pop(key, None)
            return None

        return payload

    def _memory_set(self, key: str, payload: str) -> None:
        _MEMORY_CARTS[key] = (
            time.time() + CART_TTL_SECONDS,
            payload,
        )

    def _load_cart(self, tenant_id: int, user_id: int, store_id: int | None = None, cart_id: int | None = None) -> dict:
        key = self._cart_key(tenant_id, user_id, store_id=store_id, cart_id=cart_id)
        raw = None

        if self.redis is not None:
            try:
                raw = self.redis.get(key)
            except Exception:
                raw = None

        if not raw:
            raw = self._memory_get(key)

        if raw:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")

            cart = json.loads(raw)

            cart["items"] = [
                {
                    **item,
                    "product_id": int(item["product_id"]),
                }
                for item in cart.get("items", [])
            ]

            # Ensure cart_id is present
            if not cart.get("cart_id"):
                cart["cart_id"] = cart_id or self._get_active_store_id(tenant_id, user_id) or 0

            # Ensure cart_item_id is present on each item
            for idx, item in enumerate(cart.get("items", []), start=1):
                if not item.get("cart_item_id"):
                    item["cart_item_id"] = idx

            return cart

        return _empty_cart()

    def _save_cart(self, tenant_id: int, user_id: int, cart: dict, store_id: int | None = None, cart_id: int | None = None) -> None:
        resolved_sid = store_id if (store_id is not None and int(store_id) > 0) else cart.get("store_id")
        resolved_cart_id = cart_id or cart.get("cart_id")
        if not resolved_cart_id:
            resolved_cart_id = resolved_sid or 0
        cart["cart_id"] = int(resolved_cart_id)
        payload = json.dumps(cart)
        key = self._cart_key(tenant_id, user_id, store_id=resolved_sid, cart_id=resolved_cart_id)
        saved = False

        if self.redis is not None:
            try:
                self.redis.setex(
                    key,
                    CART_TTL_SECONDS,
                    payload,
                )
                saved = True
            except Exception:
                saved = False

        if not saved:
            self._memory_set(key, payload)

        if resolved_sid and int(resolved_sid) > 0 and self._has_active_cart_state(cart):
            self._set_active_store_id(tenant_id, user_id, int(resolved_sid))

    def _has_active_cart_state(self, cart: dict) -> bool:
        return bool(
            cart.get("items")
            or cart.get("customer_id")
            or Decimal(str(cart.get("discount_amount", "0.00"))) > ZERO
            or cart.get("coupon_code")
        )

    def _enforce_store_product_access(
        self,
        tenant_id: int,
        product_id: int,
        store_id: int | None,
    ) -> None:
        if store_id is None:
            return
        from app.services.product_service import ProductService

        ProductService(self.db)._enforce_store_product_access(
            tenant_id,
            product_id,
            store_id=store_id,
            not_found_msg=f"Product {product_id} not found",
        )

    def _validate_store_inventory_and_stock(
        self,
        tenant_id: int,
        store_id: int | None,
        product: Product,
        requested_qty: Decimal,
        variant_id: int | None = None,
    ) -> None:
        if store_id is None:
            return

        has_store_inv = (
            self.db.query(Inventory.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.product_id == product.id,
                Inventory.store_id == store_id,
            )
            .first()
            is not None
        )
        if not has_store_inv:
            raise AppException(
                f"Product '{product.name}' does not belong to store #{store_id}'s inventory"
            )

        if (
            bool(getattr(product, "track_expiry", False))
            and not bool(getattr(product, "track_batch", False))
            and getattr(product, "expiry_date", None) is not None
            and product.expiry_date < date.today()
        ):
            raise AppException(
                f"Product '{product.name}' expired on {product.expiry_date} and cannot be added to cart"
            )

        from app.services.product_service import get_pos_sellable_stock

        available = get_pos_sellable_stock(
            self.db,
            tenant_id=tenant_id,
            store_id=store_id,
            product=product,
            variant_id=variant_id,
        )
        if available <= Decimal("0"):
            raise AppException(
                f"Product '{product.name}' is out of stock in store #{store_id} (Available: 0)"
            )
        if available < requested_qty:
            raise AppException(
                f"Insufficient stock for '{product.name}' in store #{store_id}. "
                f"Requested: {requested_qty.normalize()}, Available: {available.normalize()}"
            )

    def _get_product(
        self,
        tenant_id: int,
        product_id: int,
    ) -> Product:
        product = (
            self.db.query(Product)
            .filter(
                Product.id == product_id,
                Product.tenant_id == tenant_id,
            )
            .first()
        )

        if not product:
            raise NotFoundException(
                f"Product {product_id} not found"
            )

        if hasattr(product, "is_active") and not product.is_active:
            raise AppException(
                f"Product {product_id} is inactive"
            )

        if (
            getattr(product, "track_expiry", False)
            and not getattr(product, "track_batch", False)
            and getattr(product, "expiry_date", None)
            and product.expiry_date < date.today()
        ):
            raise AppException(
                f"Product {product_id} has expired"
            )

        return product

    def _get_variant(
        self,
        tenant_id: int,
        product_id: int,
        variant_id: int | None,
    ) -> ProductVariant | None:
        if variant_id is None:
            return None
        variant = (
            self.db.query(ProductVariant)
            .filter(
                ProductVariant.id == variant_id,
                ProductVariant.tenant_id == tenant_id,
            )
            .first()
        )
        if not variant:
            raise NotFoundException(f"ProductVariant {variant_id} not found")
        if variant.product_id != product_id:
            raise AppException(
                f"ProductVariant {variant_id} does not belong to product {product_id}"
            )
        if hasattr(variant, "is_active") and not variant.is_active:
            raise AppException(f"ProductVariant {variant_id} is inactive")
        return variant

    def _validate_item_values(
        self,
        quantity: Decimal,
        unit_price: Decimal,
        discount: Decimal,
    ) -> None:
        if quantity <= 0:
            raise AppException(
                "Quantity must be greater than zero"
            )

        if unit_price <= 0:
            raise AppException(
                "Unit price must be greater than zero"
            )

        if discount < 0:
            raise AppException(
                "Discount cannot be negative"
            )

        gross_amount = _money(quantity * unit_price)

        if discount > gross_amount:
            raise AppException(
                "Discount cannot exceed item amount"
            )

    def _compute_item(
        self,
        tenant_id: int,
        item: dict,
        same_state: bool,
    ) -> dict:
        product = self._get_product(
            tenant_id,
            int(item["product_id"]),
        )
        variant_id = item.get("variant_id")
        variant = self._get_variant(tenant_id, product.id, int(variant_id)) if variant_id is not None else None

        quantity = Decimal(str(item["quantity"]))

        raw_price = item.get("unit_price")

        if raw_price is None or raw_price == "":
            base_price = variant.selling_price if (variant is not None and variant.selling_price is not None) else product.selling_price
            if base_price is None:
                raise AppException(
                    f"Product {product.id} does not have a valid price"
                )
            unit_price = Decimal(str(base_price))
        else:
            unit_price = Decimal(str(raw_price))

        discount = Decimal(
            str(item.get("discount", "0.00"))
        )

        self._validate_item_values(
            quantity,
            unit_price,
            discount,
        )

        gst_rate = resolve_gst_rate(
            self.db,
            tenant_id,
            product,
        )

        try:
            tax = calculate_line_tax(
                quantity,
                unit_price,
                discount,
                gst_rate,
                same_state,
            )
        except ValueError as exc:
            raise AppException(str(exc))

        return {
            "product_id": product.id,
            "variant_id": variant.id if variant else None,
            "variant_name": variant.variant_name if variant else None,
            "product_name": product.name,
            "sku": (variant.sku if variant else product.sku) or "",
            "barcode": (variant.barcode if variant else product.barcode) or None,
            "hsn_code": product.hsn_code,
            "unit": getattr(product, "unit", None) or "pcs",
            "quantity": str(quantity),
            "unit_price": str(_money(unit_price)),
            "discount": str(_money(discount)),
            **{
                key: str(value)
                for key, value in tax.items()
            },
        }

    def _build_summary(self, cart: dict) -> dict:
        tenant_id = cart.get("_tenant_id")

        if not tenant_id:
            raise AppException(
                "Tenant context is required"
            )

        same_state = bool(
            cart.get("same_state", True)
        )

        items = [
            self._compute_item(
                tenant_id,
                item,
                same_state,
            )
            for item in cart.get("items", [])
        ]

        line_taxes = [
            {
                "taxable_amount": Decimal(
                    item["taxable_amount"]
                ),
                "gst_amount": Decimal(
                    item["gst_amount"]
                ),
                "cgst_amount": Decimal(
                    item["cgst_amount"]
                ),
                "sgst_amount": Decimal(
                    item["sgst_amount"]
                ),
                "igst_amount": Decimal(
                    item["igst_amount"]
                ),
                "total_amount": Decimal(
                    item["total_amount"]
                ),
            }
            for item in items
        ]

        totals = aggregate_taxes(line_taxes)

        invoice_discount = _money(
            Decimal(
                str(
                    cart.get(
                        "discount_amount",
                        "0.00",
                    )
                )
            )
        )

        if invoice_discount < ZERO:
            raise AppException(
                "Cart discount cannot be negative"
            )

        if invoice_discount > totals["subtotal"]:
            raise AppException(
                "Cart discount cannot exceed subtotal"
            )

        if same_state:
            if totals["igst_amount"] != ZERO:
                raise AppException(
                    "IGST must be zero for intra-state billing"
                )

            if _money(
                totals["cgst_amount"]
                + totals["sgst_amount"]
            ) != totals["gst_amount"]:
                raise AppException(
                    "Total GST amount does not match the sum of CGST and SGST amounts"
                )
        else:
            if (
                totals["cgst_amount"] != ZERO
                or totals["sgst_amount"] != ZERO
            ):
                raise AppException(
                    "CGST and SGST must be zero for inter-state billing"
                )

            if totals["igst_amount"] != totals["gst_amount"]:
                raise AppException(
                    "Total GST amount does not match IGST amount"
                )

        grand_total = _money(
            totals["grand_total"]
            - invoice_discount
        )

        if grand_total < ZERO:
            raise AppException(
                "Grand total cannot be negative"
            )

        return self._enrich_bill_info(
            cart.get("_tenant_id"),
            cart,
            {
                "store_id": cart.get("store_id"),
                "customer_id": cart.get("customer_id"),
                "items": items,
                "subtotal": str(totals["subtotal"]),
                "discount_amount": str(invoice_discount),
                "gst_amount": str(totals["gst_amount"]),
                "cgst_amount": str(totals["cgst_amount"]),
                "sgst_amount": str(totals["sgst_amount"]),
                "igst_amount": str(totals["igst_amount"]),
                "grand_total": str(grand_total),
                "same_state": same_state,
                "coupon_code": cart.get("coupon_code"),
            },
        )

    def _enrich_bill_info(
        self,
        tenant_id: int | None,
        cart: dict,
        summary: dict,
        *,
        fallback_store_id: int | None = None,
    ) -> dict:
        store_id = summary.get("store_id") or cart.get("store_id") or fallback_store_id or 0
        summary["store_id"] = int(store_id) if store_id else 0

        store_info = {}
        if tenant_id and summary["store_id"]:
            from app.models.store import Store
            from app.models.whatsapp import WhatsAppSetting

            store = (
                self.db.query(Store)
                .filter(Store.id == summary["store_id"], Store.tenant_id == tenant_id)
                .first()
            )
            if store:
                effective_upi = (getattr(store, "upi_id", None) or "").strip() or None
                effective_payee = (getattr(store, "upi_payee_name", None) or "").strip() or store.name
                if not effective_upi:
                    wa_cfg = (
                        self.db.query(WhatsAppSetting)
                        .filter(
                            WhatsAppSetting.tenant_id == tenant_id,
                            WhatsAppSetting.store_id == store.id,
                        )
                        .first()
                    )
                    if wa_cfg and getattr(wa_cfg, "upi_vpa", None):
                        effective_upi = wa_cfg.upi_vpa.strip() or None
                        if wa_cfg.upi_payee_name and not getattr(store, "upi_payee_name", None):
                            effective_payee = wa_cfg.upi_payee_name.strip() or effective_payee

                addr_parts = [p for p in [store.address, store.city, store.state, store.pincode] if p]
                from app.services.document_settings_service import DocumentSettingsService
                branding = DocumentSettingsService(self.db).resolve_branding(
                    tenant_id=tenant_id,
                    store_id=store.id,
                )
                effective_gstin = branding.gstin if branding.show_gstin else None
                store_info = {
                    "store_name": branding.business_name or store.name,
                    "store_address": branding.address or (", ".join(addr_parts) if addr_parts else None),
                    "store_phone": branding.phone or store.phone,
                    "store_gstin": effective_gstin,
                    "store_state": store.state,
                    "store_upi_id": effective_upi or branding.upi_id,
                    "store_upi_payee_name": effective_payee or branding.upi_payee_name,
                }

        cust_info = {
            "customer_name": cart.get("customer_name"),
            "customer_phone": cart.get("customer_phone"),
            "customer_email": cart.get("customer_email"),
            "customer_gstin": cart.get("customer_gstin"),
            "customer_address": cart.get("customer_address"),
        }
        cust_id = summary.get("customer_id") or cart.get("customer_id")
        if tenant_id and cust_id:
            from app.models.customer import Customer

            cust = (
                self.db.query(Customer)
                .filter(Customer.id == cust_id, Customer.tenant_id == tenant_id)
                .first()
            )
            if cust:
                cust_info = {
                    "customer_name": cust.name,
                    "customer_phone": cust.phone,
                    "customer_email": cust.email,
                    "customer_gstin": getattr(cust, "gstin", None),
                    "customer_address": cust.address,
                }

        items_list = summary.get("items") or []
        total_qty = sum((Decimal(str(i.get("quantity", "0"))) for i in items_list), ZERO)
        summary.update(store_info)
        summary.update(cust_info)
        summary["payment_method"] = cart.get("payment_method") or "cash"
        summary["place_of_supply"] = cart.get("place_of_supply") or store_info.get("store_state")
        summary["bill_date"] = cart.get("bill_date") or date.today().isoformat()
        summary["notes"] = cart.get("notes")
        summary["total_items"] = len(items_list)
        summary["total_quantity"] = str(total_qty)

        pending_order_id = cart.get("pending_order_id")
        pending_order_number = None
        pending_payment_id = None
        if tenant_id and pending_order_id:
            from app.models.payment import Payment
            from app.utils.constants import OrderStatus, PaymentStatus

            ord_row = self._get_unpaid_pending_order(tenant_id, int(pending_order_id))
            if (
                ord_row
                and ord_row.status == OrderStatus.PENDING.value
                and ord_row.payment_status == "pending"
                and (not summary["store_id"] or ord_row.store_id == summary["store_id"])
            ):
                pending_order_id = ord_row.id
                pending_order_number = ord_row.order_number
                cart_pmt_id = cart.get("payment_id")
                pmt_q = self.db.query(Payment).filter(
                    Payment.tenant_id == tenant_id,
                    Payment.order_id == ord_row.id,
                    Payment.status == PaymentStatus.PENDING.value,
                )
                pmt_row = (
                    pmt_q.filter(Payment.id == int(cart_pmt_id)).first()
                    if cart_pmt_id
                    else None
                ) or pmt_q.order_by(Payment.id.desc()).first()
                pending_payment_id = pmt_row.id if pmt_row else None
            else:
                pending_order_id = None

        summary["pending_order_id"] = pending_order_id
        summary["pending_order_number"] = pending_order_number
        summary["payment_id"] = pending_payment_id
        return summary

    def add_item(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int,
        product_id: int,
        quantity: Decimal,
        unit_price: Decimal | None = None,
        discount: Decimal = ZERO,
        same_state: bool = True,
        variant_id: int | None = None,
        cart_id: int | None = None,
    ) -> dict:
        if store_id <= 0:
            raise AppException(
                "Store ID must be greater than zero"
            )

        if product_id <= 0:
            raise AppException(
                "Product ID must be greater than zero"
            )

        quantity = Decimal(str(quantity))
        discount = Decimal(str(discount))

        product = self._get_product(
            tenant_id,
            product_id,
        )
        self._enforce_store_product_access(tenant_id, product_id, store_id)
        try:
            quantity = validate_quantity_for_uom(
                quantity,
                unit=getattr(product, "unit", "pcs"),
                field_name="Quantity",
                allow_zero=True,
                max_decimal_places=3,
                max_value=Decimal("100000"),
            )
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc
        variant = self._get_variant(tenant_id, product_id, variant_id)
        default_price = (
            variant.selling_price
            if (variant is not None and variant.selling_price is not None)
            else product.selling_price
        )

        effective_price = (
            Decimal(str(unit_price))
            if unit_price is not None
            else Decimal(str(default_price))
        )

        self._validate_item_values(
            quantity,
            effective_price,
            discount,
        )

        cart = self._load_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

        if quantity is not None and Decimal(str(quantity)) == Decimal("0"):
            existing_item = next(
                (
                    item
                    for item in cart["items"]
                    if int(item["product_id"]) == int(product_id)
                    and item.get("variant_id") == variant_id
                ),
                None,
            )
            if existing_item is None:
                return self.get_cart(
                    tenant_id,
                    user_id,
                    store_id=store_id,
                    cart_id=cart_id,
                )
            return self.remove_item(
                tenant_id,
                user_id,
                product_id,
                variant_id=variant_id,
                store_id=store_id,
                cart_id=cart_id,
            )

        cart["_tenant_id"] = tenant_id
        cart["store_id"] = store_id
        cart["same_state"] = bool(same_state)

        existing = next(
            (
                item
                for item in cart["items"]
                if int(item["product_id"]) == int(product_id)
                and item.get("variant_id") == variant_id
            ),
            None,
        )

        if existing:
            new_quantity = (
                Decimal(str(existing["quantity"]))
                + quantity
            )
            try:
                new_quantity = validate_quantity_for_uom(
                    new_quantity,
                    unit=getattr(product, "unit", "pcs"),
                    field_name="Quantity",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("100000"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

            existing_price = (
                Decimal(str(existing["unit_price"]))
                if existing.get("unit_price") is not None
                else effective_price
            )

            new_discount = (
                Decimal(
                    str(existing.get("discount", "0.00"))
                )
                + discount
            )

            if unit_price is not None:
                existing_price = effective_price

            self._validate_item_values(
                new_quantity,
                existing_price,
                new_discount,
            )
            self._validate_store_inventory_and_stock(
                tenant_id,
                store_id,
                product,
                new_quantity,
                variant_id=variant_id,
            )

            existing["quantity"] = str(
                new_quantity
            )
            existing["unit_price"] = str(
                existing_price
            )
            existing["discount"] = str(
                new_discount
            )
        else:
            self._validate_store_inventory_and_stock(
                tenant_id,
                store_id,
                product,
                quantity,
                variant_id=variant_id,
            )
            cart["items"].append(
                {
                    "product_id": product_id,
                    "variant_id": variant_id,
                    "quantity": str(quantity),
                    "unit_price": (
                        str(effective_price)
                        if unit_price is not None
                        else None
                    ),
                    "discount": str(discount),
                    "cart_item_id": len(cart["items"]) + 1,
                }
            )

        self._log_price_or_item_discount(
            tenant_id,
            user_id,
            product,
            unit_price,
            discount,
        )

        if same_state is not None:
            cart["same_state"] = bool(same_state)

        self._build_summary(cart)
        self._save_cart(
            tenant_id,
            user_id,
            cart,
            store_id=store_id,
            cart_id=cart_id,
        )

        return self.get_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

    def update_item(
        self,
        tenant_id: int,
        user_id: int,
        product_id: int,
        quantity: Decimal | None = None,
        unit_price: Decimal | None = None,
        discount: Decimal | None = None,
        variant_id: int | None = None,
        store_id: int | None = None,
        same_state: bool | None = None,
        cart_id: int | None = None,
    ) -> dict:
        if product_id <= 0:
            raise AppException(
                "Product ID must be greater than zero"
            )

        cart = self._load_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

        cart["_tenant_id"] = tenant_id

        item = next(
            (
                i
                for i in cart["items"]
                if int(i["product_id"]) == int(product_id)
                and (variant_id is None or i.get("variant_id") == variant_id)
            ),
            None,
        )

        if not item:
            raise NotFoundException(
                "Cart item not found"
            )

        product = self._get_product(
            tenant_id,
            product_id,
        )
        try:
            quantity = validate_quantity_for_uom(
                quantity,
                unit=getattr(product, "unit", "pcs"),
                field_name="Quantity",
                allow_zero=True,
                max_decimal_places=3,
                max_value=Decimal("100000"),
            )
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc
        eff_var_id = variant_id if variant_id is not None else item.get("variant_id")
        variant = self._get_variant(tenant_id, product_id, int(eff_var_id)) if eff_var_id is not None else None
        fallback_price = (
            variant.selling_price
            if (variant is not None and variant.selling_price is not None)
            else product.selling_price
        )

        current_quantity = Decimal(
            str(item["quantity"])
        )

        current_price = (
            Decimal(str(item["unit_price"]))
            if item.get("unit_price") is not None
            else Decimal(str(fallback_price))
        )

        current_discount = Decimal(
            str(item.get("discount", "0.00"))
        )

        new_quantity = (
            Decimal(str(quantity))
            if quantity is not None
            else current_quantity
        )
        if quantity is not None:
            try:
                new_quantity = validate_quantity_for_uom(
                    new_quantity,
                    unit=getattr(product, "unit", "pcs"),
                    field_name="Quantity",
                    allow_zero=True,
                    max_decimal_places=3,
                    max_value=Decimal("100000"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

        new_price = (
            Decimal(str(unit_price))
            if unit_price is not None
            else current_price
        )

        new_discount = (
            Decimal(str(discount))
            if discount is not None
            else current_discount
        )

        if new_quantity == Decimal("0"):
            return self.remove_item(
                tenant_id,
                user_id,
                product_id,
                variant_id=eff_var_id,
                store_id=store_id,
                cart_id=cart_id,
            )

        self._validate_item_values(
            new_quantity,
            new_price,
            new_discount,
        )
        cart_store_id = cart.get("store_id")
        if cart_store_id is not None:
            self._validate_store_inventory_and_stock(
                tenant_id,
                int(cart_store_id),
                product,
                new_quantity,
                variant_id=int(eff_var_id) if eff_var_id is not None else None,
            )

        item["quantity"] = str(new_quantity)
        item["unit_price"] = str(new_price)
        item["discount"] = str(new_discount)

        self._log_price_or_item_discount(
            tenant_id,
            user_id,
            product,
            unit_price,
            new_discount,
        )

        if same_state is not None:
            cart["same_state"] = bool(same_state)

        self._build_summary(cart)

        resolved_store_id = store_id or cart.get("store_id")
        self._save_cart(
            tenant_id,
            user_id,
            cart,
            store_id=resolved_store_id,
            cart_id=cart_id,
        )

        return self.get_cart(
            tenant_id,
            user_id,
            store_id=resolved_store_id,
            cart_id=cart_id,
        )

    def remove_item(
        self,
        tenant_id: int,
        user_id: int,
        product_id: int,
        variant_id: int | None = None,
        store_id: int | None = None,
        cart_id: int | None = None,
    ) -> dict:
        if product_id <= 0:
            raise AppException(
                "Product ID must be greater than zero"
            )

        cart = self._load_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

        cart["_tenant_id"] = tenant_id

        original_count = len(cart["items"])

        cart["items"] = [
            item
            for item in cart["items"]
            if not (
                int(item["product_id"]) == int(product_id)
                and (variant_id is None or item.get("variant_id") == variant_id)
            )
        ]

        if len(cart["items"]) == original_count:
            raise NotFoundException(
                "Cart item not found"
            )

        resolved_store_id = store_id or cart.get("store_id")
        if not cart["items"]:
            cart["discount_amount"] = "0.00"
            cart["coupon_code"] = None
            cart["customer_id"] = None
            if not cart.get("customer_id"):
                cart["store_id"] = store_id

        self._build_summary(cart)

        self._save_cart(
            tenant_id,
            user_id,
            cart,
            store_id=resolved_store_id,
            cart_id=cart_id,
        )

        return self.get_cart(
            tenant_id,
            user_id,
            store_id=resolved_store_id,
            cart_id=cart_id,
        )

    def apply_discount(
        self,
        tenant_id: int,
        user_id: int,
        discount_type: str,
        value: Decimal,
        coupon_code: str | None = None,
        store_id: int | None = None,
        user=None,
        cart_id: int | None = None,
    ) -> dict:
        discount_type = discount_type.strip().lower()
        value = Decimal(str(value))

        if discount_type not in {
            "percentage",
            "fixed",
            "coupon",
            "store_wide",
        }:
            raise AppException(
                "Unknown discount type"
            )

        if value < ZERO:
            raise AppException(
                "Discount value cannot be negative"
            )

        cart = self._load_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

        cart["_tenant_id"] = tenant_id

        summary = self._build_summary(cart)

        subtotal = Decimal(
            summary["subtotal"]
        )

        normalized_coupon_code = None
        if discount_type == "coupon":
            if not coupon_code or not coupon_code.strip():
                raise AppException("Coupon code is required for coupon discounts")

            effective_sf_store_id = store_id or cart.get("store_id")
            from app.models.storefront_setting import StorefrontSetting
            sf_setting = None
            if effective_sf_store_id is not None:
                sf_setting = (
                    self.db.query(StorefrontSetting)
                    .filter(
                        StorefrontSetting.tenant_id == tenant_id,
                        StorefrontSetting.store_id == effective_sf_store_id,
                    )
                    .order_by(StorefrontSetting.id.asc())
                    .first()
                )
            if sf_setting is None:
                sf_setting = (
                    self.db.query(StorefrontSetting)
                    .filter(
                        StorefrontSetting.tenant_id == tenant_id,
                        StorefrontSetting.store_id.is_(None),
                    )
                    .order_by(StorefrontSetting.id.asc())
                    .first()
                )
            if sf_setting is not None and sf_setting.enable_coupons is False:
                raise AppException("Coupons are disabled for this store")

            coupon_result = CouponService(self.db).apply_coupon(
                tenant_id,
                coupon_code,
                subtotal,
                customer_id=cart.get("customer_id"),
                store_id=effective_sf_store_id,
                user=user,
            )
            discount_amount = _money(
                Decimal(str(coupon_result["discount_amount"]))
            )
            normalized_coupon_code = coupon_result["coupon_code"]
        elif coupon_code:
            raise AppException(
                "Coupon code can only be used with a coupon discount"
            )
        elif discount_type == "percentage":
            if value > Decimal("100"):
                raise AppException(
                    "Percentage discount cannot exceed 100%"
                )

            discount_amount = _money(
                subtotal
                * value
                / Decimal("100")
            )
        else:
            discount_amount = _money(value)

        if discount_amount > subtotal:
            raise AppException(
                "Discount cannot exceed subtotal"
            )

        cart["discount_amount"] = str(
            discount_amount
        )

        cart["coupon_code"] = normalized_coupon_code

        self._build_summary(cart)

        resolved_store_id = store_id or cart.get("store_id")
        self._save_cart(
            tenant_id,
            user_id,
            cart,
            store_id=resolved_store_id,
            cart_id=cart_id,
        )

        AuditService(self.db).log(
            tenant_id,
            user_id,
            "cart_discount_applied",
            "cart",
            details={
                "discount_type": discount_type,
                "value": str(value),
                "discount_amount": str(
                    discount_amount
                ),
                "coupon_code": normalized_coupon_code,
            },
        )

        return self.get_cart(
            tenant_id,
            user_id,
            store_id=resolved_store_id,
            cart_id=cart_id,
        )

    def _log_price_or_item_discount(
        self,
        tenant_id: int,
        user_id: int,
        product: Product,
        unit_price: Decimal | None,
        discount: Decimal,
    ) -> None:
        audit = AuditService(self.db)

        if (
            unit_price is not None
            and Decimal(str(unit_price))
            != Decimal(str(product.selling_price))
        ):
            audit.log(
                tenant_id,
                user_id,
                "price_override",
                "product",
                product.id,
                {
                    "product_name": product.name,
                    "catalog_price": str(product.selling_price),
                    "override_price": str(unit_price),
                },
            )

        if discount is not None and discount > ZERO:
            audit.log(
                tenant_id,
                user_id,
                "item_discount_applied",
                "product",
                product.id,
                {
                    "product_name": product.name,
                    "discount": str(discount),
                },
            )

    def get_cart(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int | None = None,
        cart_id: int | None = None,
    ) -> dict:
        cart = self._load_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

        cart["_tenant_id"] = tenant_id

        if not cart["items"]:
            return self._enrich_bill_info(
                tenant_id,
                cart,
                {
                    "store_id": cart.get("store_id") or store_id or 0,
                    "customer_id": cart.get("customer_id"),
                    "items": [],
                    "subtotal": "0.00",
                    "discount_amount": str(
                        cart.get(
                            "discount_amount",
                            "0.00",
                        )
                    ),
                    "gst_amount": "0.00",
                    "cgst_amount": "0.00",
                    "sgst_amount": "0.00",
                    "igst_amount": "0.00",
                    "grand_total": "0.00",
                    "same_state": bool(
                        cart.get("same_state", True)
                    ),
                    "coupon_code": cart.get(
                        "coupon_code"
                    ),
                },
                fallback_store_id=store_id,
            )

        return self._build_summary(cart)

    def update_bill_info(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int | None,
        bill_data: dict,
        cart_id: int | None = None,
    ) -> dict:
        cart = self._load_cart(tenant_id, user_id, store_id=store_id, cart_id=cart_id)
        cart["_tenant_id"] = tenant_id
        if store_id is not None and not cart.get("store_id"):
            cart["store_id"] = store_id

        for key in (
            "customer_id",
            "customer_name",
            "customer_phone",
            "customer_email",
            "customer_gstin",
            "customer_address",
            "payment_method",
            "same_state",
            "place_of_supply",
            "bill_date",
            "notes",
        ):
            if key in bill_data:
                cart[key] = bill_data[key]

        if "customer_id" in bill_data and bill_data["customer_id"] is not None:
            from app.models.customer import Customer

            cust = (
                self.db.query(Customer)
                .filter(
                    Customer.id == bill_data["customer_id"],
                    Customer.tenant_id == tenant_id,
                )
                .first()
            )
            if not cust:
                raise NotFoundException("Customer not found")
            if store_id is not None and getattr(cust, "store_id", None) not in (None, store_id):
                raise NotFoundException("Customer not found for this store")

        self._save_cart(tenant_id, user_id, cart, store_id=store_id, cart_id=cart_id)
        return self.get_cart(tenant_id, user_id, store_id=store_id, cart_id=cart_id)

    def set_pending_order(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int,
        order_id: int,
        order_number: str,
        payment_id: int | None,
    ) -> None:
        cart = self._load_cart(tenant_id, user_id, store_id=store_id)
        if cart.get("store_id") in (None, store_id):
            if cart.get("store_id") is None:
                cart["store_id"] = store_id
            cart["pending_order_id"] = order_id
            cart["pending_order_number"] = order_number
            cart["payment_id"] = payment_id
            self._save_cart(tenant_id, user_id, cart, store_id=store_id)

    def clear_pending_order(
        self,
        tenant_id: int,
        user_id: int,
        order_id: int | None = None,
        store_id: int | None = None,
    ) -> None:
        cart = self._load_cart(tenant_id, user_id, store_id=store_id)
        if not cart.get("pending_order_id"):
            return
        if order_id is not None and int(cart["pending_order_id"]) != int(order_id):
            return
        cart["pending_order_id"] = None
        cart["pending_order_number"] = None
        cart["payment_id"] = None
        self._save_cart(tenant_id, user_id, cart, store_id=store_id or cart.get("store_id"))

    def _get_unpaid_pending_order(self, tenant_id: int, order_id: int):
        from app.models.invoice import Invoice
        from app.models.order import Order

        ord_row = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not ord_row:
            return None
        has_invoice = (
            self.db.query(Invoice.id)
            .filter(Invoice.order_id == ord_row.id, Invoice.tenant_id == tenant_id)
            .first()
            is not None
        )
        if has_invoice:
            return None
        return ord_row

    def fail_cart_pending_order_if_any(
        self,
        tenant_id: int,
        user_id: int,
        reason: str = "Cart cleared before payment",
        store_id: int | None = None,
    ) -> None:
        cart = self._load_cart(tenant_id, user_id, store_id=store_id)
        pending_order_id = cart.get("pending_order_id")
        if not pending_order_id:
            return
        from app.models.payment import Payment
        from app.utils.constants import OrderStatus, PaymentStatus

        ord_row = self._get_unpaid_pending_order(tenant_id, int(pending_order_id))
        if ord_row and ord_row.status == OrderStatus.PENDING.value and ord_row.payment_status != "paid":
            payments = (
                self.db.query(Payment)
                .filter(
                    Payment.tenant_id == tenant_id,
                    Payment.order_id == ord_row.id,
                    Payment.status == PaymentStatus.PENDING.value,
                )
                .all()
            )
            for pmt in payments:
                pmt.status = PaymentStatus.FAILED.value
                pmt.gateway_response = reason
            ord_row.status = OrderStatus.CANCELLED.value
            ord_row.payment_status = "failed"
            ord_row.notes = f"{ord_row.notes or ''} | Failed: {reason}".strip(" |")
            self.db.commit()

    def clear_cart(
        self,
        tenant_id: int,
        user_id: int,
        cancel_pending: bool = True,
        store_id: int | None = None,
        force: bool = False,
        cart_id: int | None = None,
    ) -> None:
        target_sid = (
            int(store_id)
            if store_id is not None and int(store_id) > 0
            else self._get_active_store_id(tenant_id, user_id)
        )
        active_sid = self._get_active_store_id(tenant_id, user_id)
        if force and active_sid and target_sid != active_sid:
            self.clear_cart(tenant_id, user_id, cancel_pending=cancel_pending, store_id=active_sid, force=False)

        if cancel_pending:
            self.fail_cart_pending_order_if_any(tenant_id, user_id, store_id=target_sid)

        key = self._cart_key(
            tenant_id,
            user_id,
            store_id=target_sid,
            cart_id=cart_id,
        )

        if self.redis is not None:
            try:
                self.redis.delete(key)
            except Exception:
                pass

        _MEMORY_CARTS.pop(key, None)

        if target_sid == self._get_active_store_id(tenant_id, user_id):
            self._set_active_store_id(tenant_id, user_id, None)

    def set_customer(
        self,
        tenant_id: int,
        user_id: int,
        customer_id: int | None,
        store_id: int | None = None,
        cart_id: int | None = None,
    ) -> dict:
        if customer_id is not None and customer_id <= 0:
            raise AppException(
                "Customer ID must be greater than zero"
            )

        cart = self._load_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

        cart["_tenant_id"] = tenant_id
        if store_id is not None and not cart.get("store_id"):
            cart["store_id"] = store_id
        cart["customer_id"] = customer_id

        self._save_cart(
            tenant_id,
            user_id,
            cart,
            store_id=store_id,
            cart_id=cart_id,
        )

        return self.get_cart(
            tenant_id,
            user_id,
            store_id=store_id,
            cart_id=cart_id,
        )

    def scan_barcode(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int,
        barcode: str | None = None,
        sku: str | None = None,
        quantity: Decimal = Decimal("1.000"),
        unit_price: Decimal | None = None,
        discount: Decimal = ZERO,
        same_state: bool = True,
        price_override_validator=None,
        cart_id: int | None = None,
    ) -> dict:
        if store_id <= 0:
            raise AppException("Store ID must be greater than zero")

        clean_barcode = barcode.strip() if barcode else ""
        clean_sku = sku.strip().upper() if sku else ""
        if not clean_barcode and not clean_sku:
            raise AppException("Either barcode or sku must be provided")

        from sqlalchemy import func
        product = None
        matched_variant_id: int | None = None

        if clean_barcode:
            product = (
                self.db.query(Product)
                .filter(
                    Product.tenant_id == tenant_id,
                    Product.barcode == clean_barcode,
                )
                .first()
            )
            if not product:
                variant = (
                    self.db.query(ProductVariant)
                    .filter(
                        ProductVariant.tenant_id == tenant_id,
                        ProductVariant.barcode == clean_barcode,
                    )
                    .first()
                )
                if variant:
                    if hasattr(variant, "is_active") and not variant.is_active:
                        raise AppException(f"Product variant '{variant.variant_name}' is inactive")
                    if clean_sku and (variant.sku or "").strip().upper() != clean_sku:
                        raise NotFoundException(
                            f"No product variant matches both barcode '{clean_barcode}' and SKU '{clean_sku}'"
                        )
                    product = (
                        self.db.query(Product)
                        .filter(
                            Product.id == variant.product_id,
                            Product.tenant_id == tenant_id,
                        )
                        .first()
                    )
                    matched_variant_id = variant.id
            elif clean_sku and (product.sku or "").strip().upper() != clean_sku:
                raise NotFoundException(
                    f"No product matches both barcode '{clean_barcode}' and SKU '{clean_sku}'"
                )
        else:
            product = (
                self.db.query(Product)
                .filter(
                    Product.tenant_id == tenant_id,
                    func.upper(Product.sku) == clean_sku,
                )
                .first()
            )
            if not product:
                variant = (
                    self.db.query(ProductVariant)
                    .filter(
                        ProductVariant.tenant_id == tenant_id,
                        func.upper(ProductVariant.sku) == clean_sku,
                    )
                    .first()
                )
                if variant:
                    if hasattr(variant, "is_active") and not variant.is_active:
                        raise AppException(f"Product variant '{variant.variant_name}' is inactive")
                    product = (
                        self.db.query(Product)
                        .filter(
                            Product.id == variant.product_id,
                            Product.tenant_id == tenant_id,
                        )
                        .first()
                    )
                    matched_variant_id = variant.id

        if not product:
            if clean_barcode:
                raise NotFoundException(f"Product with barcode '{clean_barcode}' not found")
            raise NotFoundException(f"Product with SKU '{clean_sku}' not found")

        if hasattr(product, "is_active") and not product.is_active:
            raise AppException(f"Product '{product.name}' is inactive")

        if (
            getattr(product, "track_expiry", False)
            and not getattr(product, "track_batch", False)
            and getattr(product, "expiry_date", None)
            and product.expiry_date < date.today()
        ):
            raise AppException(f"Product '{product.name}' has expired")

        if price_override_validator is not None and unit_price is not None:
            price_override_validator(product.id, unit_price, matched_variant_id)

        return self.add_item(
            tenant_id=tenant_id,
            user_id=user_id,
            store_id=store_id,
            product_id=product.id,
            quantity=quantity,
            unit_price=unit_price,
            discount=discount,
            same_state=same_state,
            variant_id=matched_variant_id,
            cart_id=cart_id,
        )

    def validate_stock(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int | None = None,
        cart_id: int | None = None,
    ) -> dict:
        cart = self._load_cart(tenant_id, user_id, store_id=store_id, cart_id=cart_id)
        effective_store_id = store_id or cart.get("store_id")
        if not effective_store_id:
            raise AppException("store_id is required to validate stock")

        items_validation = []
        is_all_valid = True
        insufficient_count = 0

        from app.services.product_service import get_pos_sellable_stock

        for item in cart.get("items", []):
            prod_id = int(item["product_id"])
            variant_id = item.get("variant_id")
            qty_needed = Decimal(str(item["quantity"]))
            prod = self._get_product(tenant_id, prod_id)

            available = get_pos_sellable_stock(
                self.db,
                tenant_id=tenant_id,
                store_id=effective_store_id,
                product=prod,
                variant_id=variant_id,
            )

            is_sufficient = available >= qty_needed
            if not is_sufficient:
                is_all_valid = False
                insufficient_count += 1

            items_validation.append({
                "product_id": prod_id,
                "product_name": prod.name,
                "sku": prod.sku or "",
                "requested_quantity": qty_needed,
                "available_quantity": available,
                "is_sufficient": is_sufficient,
            })

        return {
            "store_id": effective_store_id,
            "is_valid": is_all_valid,
            "items": items_validation,
            "insufficient_items_count": insufficient_count,
        }

    def clear_customer(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int | None = None,
        force: bool = False,
        cart_id: int | None = None,
    ) -> dict:
        if force and store_id is not None:
            active_sid = self._get_active_store_id(tenant_id, user_id)
            if active_sid and int(active_sid) != int(store_id):
                self.clear_cart(tenant_id, user_id, cancel_pending=True, store_id=active_sid, force=False)
        cart = self._load_cart(tenant_id, user_id, store_id=store_id, cart_id=cart_id)
        resolved_store_id = store_id or cart.get("store_id")
        cart["_tenant_id"] = tenant_id
        cart["customer_id"] = None
        if (
            not cart.get("items")
            and Decimal(str(cart.get("discount_amount", "0.00"))) == ZERO
            and not cart.get("coupon_code")
        ):
            cart["store_id"] = store_id
        self._save_cart(tenant_id, user_id, cart, store_id=resolved_store_id, cart_id=cart_id)
        return self.get_cart(tenant_id, user_id, store_id=resolved_store_id, cart_id=cart_id)
