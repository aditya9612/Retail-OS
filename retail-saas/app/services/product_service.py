import base64
from datetime import date
from decimal import Decimal
import os
from typing import Any, List, Optional

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.models.category import Category
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.product_variant import ProductVariant
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.models.saas_plan_entitlement import EntitlementDimension
from app.models.store import Store
from app.repositories.product_repo import ProductRepository
from app.schemas.inventory import StockInRequest
from app.schemas.product import (
    ProductCreate,
    ProductLowStockResponse,
    ProductUpdate,
)
from app.schemas.product_variant import ProductVariantCreate
from app.services.inventory_service import InventoryService
from app.services.saas_entitlement_service import SaaSEntitlementService
from app.utils.barcode_generator import (
    generate_barcode_image,
    generate_ean13_barcode,
    generate_thermal_sticker_image,
)
from app.utils.gst_engine import resolve_gst_rate
from app.utils.validators import (
    CANONICAL_DISCRETE_UOMS,
    CANONICAL_UOMS,
    normalize_uom,
)


class ProductService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = ProductRepository(db)

    def _enrich_product_metadata(
        self,
        product: Product,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> Product:
        try:
            product.effective_gst_rate = resolve_gst_rate(self.db, tenant_id, product)
        except Exception:
            product.effective_gst_rate = Decimal(str(getattr(product, "tax_rate", Decimal("0.00")) or Decimal("0.00")))

        if store_id is not None:
            stock_sum = (
                self.db.query(func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000")))
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store_id,
                    Inventory.product_id == product.id,
                    Inventory.batch_id.is_(None),
                )
                .scalar()
            )
            product.available_stock = Decimal(str(stock_sum or Decimal("0.0000")))
        else:
            product.available_stock = None
        return product

    def create_product(
        self,
        tenant_id: int,
        data: ProductCreate,
        user_store_id: Optional[int] = None,
        created_by_id: Optional[int] = None,
    ) -> Product:
        name_val = str(data.name).strip() if data.name else ""
        if not name_val or len(name_val) < 2:
            raise ConflictException("Product name must be at least 2 characters")
        if sum(c.isalpha() for c in name_val) < 2:
            raise ConflictException("Product name must contain at least 2 letters")
        if name_val.lower() in {
            "string", "null", "none", "undefined", "test", "sample", "temp",
            "n/a", "na", "product", "dummy", "item", "untitled", "asdf", "qwerty"
        }:
            raise ConflictException(f"Invalid product name: '{name_val}' is a placeholder")

        if data.selling_price < Decimal("0.01"):
            raise ConflictException("Selling price must be at least 0.01")
        if data.selling_price.as_tuple().exponent < -2:
            raise ConflictException("Selling price cannot have more than 2 decimal places")

        sku = data.sku.strip().upper()
        barcode = data.barcode.strip() if data.barcode else None

        if data.category_id is not None:
            cat = self.db.query(Category).filter(
                Category.id == data.category_id,
                Category.tenant_id == tenant_id,
            ).first()
            if not cat:
                raise ConflictException("Category not found or does not belong to this tenant")

        if not barcode:
            for _ in range(10):
                candidate = generate_ean13_barcode(tenant_id)
                if not self.repo.is_barcode_taken(candidate, tenant_id):
                    barcode = candidate
                    break

        if not sku:
            raise ConflictException(
                "SKU cannot be empty"
            )

        if barcode:
            if not barcode.isdigit():
                raise ConflictException(
                    "Barcode must contain digits only"
                )

            if len(barcode) != 13:
                raise ConflictException(
                    f"Barcode must contain exactly 13 numeric digits (got {len(barcode)})"
                )

            if not barcode.startswith("890"):
                raise ConflictException(
                    "Barcode must start with '890' (EAN-13 India country code)"
                )

            base = barcode[:12]
            s = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(base))
            expected_check = (10 - (s % 10)) % 10
            if int(barcode[12]) != expected_check:
                raise ConflictException(
                    f"Invalid EAN-13 check digit: expected {expected_check}, got {barcode[12]}"
                )

            if len(set(barcode)) == 1:
                raise ConflictException(
                    "Barcode cannot consist of a single repeated digit"
                )

            if sku == barcode:
                raise ConflictException(
                    "SKU and Barcode cannot have the same value"
                )

            if self.repo.is_barcode_taken(barcode, tenant_id):
                raise ConflictException("Barcode already exists")

        if self.repo.is_sku_taken(sku, tenant_id):
            raise ConflictException("SKU already exists")

        if (
            data.mrp is not None
            and data.mrp > 0
            and data.mrp < data.selling_price
        ):
            raise ConflictException(
                "MRP cannot be lower than selling price"
            )

        if data.track_batch:
            if (
                not data.batch_number
                or not str(data.batch_number).strip()
            ):
                raise ConflictException(
                    "batch_number is required when track_batch is true"
                )

            batch_value = str(
                data.batch_number
            ).strip()

            if batch_value.lower() in {
                "string",
                "null",
                "none",
                "undefined",
                "test",
                "sample",
                "temp",
                "n/a",
                "na",
            }:
                raise ConflictException(
                    f"Batch number cannot be placeholder '{batch_value}'"
                )

        if data.track_expiry:
            if data.expiry_date is None:
                raise ConflictException(
                    "expiry_date is required when track_expiry is true"
                )

            if data.expiry_date < date.today():
                raise ConflictException(
                    "expiry_date cannot be in the past"
                )

        entitlement_svc = SaaSEntitlementService(
            self.db
        )

        entitlement_svc.require_limit(
            tenant_id=tenant_id,
            dimension=EntitlementDimension.PRODUCTS,
            requested_amount=1,
            lock_tenant=True,
        )

        product_data = data.model_dump()
        store_id = product_data.pop("store_id", None)
        opening_stock = product_data.pop("opening_stock", None)
        raw_variants = product_data.pop("variants", None)

        effective_store_id: Optional[int] = None
        if store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == store_id,
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .first()
            )
            if not store:
                raise NotFoundException(f"Store with ID {store_id} not found or inactive")
            effective_store_id = store.id
        elif opening_stock is not None and opening_stock > 0:
            if user_store_id is not None:
                effective_store_id = user_store_id
            else:
                raise ConflictException("store_id is required when opening_stock is provided")

        product_data["sku"] = sku
        product_data["barcode"] = barcode

        product = Product(
            tenant_id=tenant_id,
            **product_data,
        )

        product = self.repo.create(product)

        # Persist variants in product_variants table when supplied on product creation
        if raw_variants is not None:
            if not isinstance(raw_variants, list):
                raise ConflictException("variants must be a JSON array of variant objects")
            seen_variant_skus: set[str] = {sku}
            seen_variant_barcodes: set[str] = {barcode} if barcode else set()
            for idx, v_raw in enumerate(raw_variants):
                try:
                    v_schema = ProductVariantCreate.model_validate(v_raw)
                except Exception as exc:
                    raise ConflictException(f"Invalid variant at index {idx}: {exc}") from exc

                v_sku = v_schema.sku.strip().upper()
                if v_sku in seen_variant_skus or self.repo.is_sku_taken(v_sku, tenant_id):
                    raise ConflictException(f"Variant SKU '{v_sku}' already exists")
                seen_variant_skus.add(v_sku)

                v_barcode = v_schema.barcode.strip() if v_schema.barcode else None
                if not v_barcode and v_schema.auto_generate_barcode:
                    for _ in range(10):
                        cand = generate_ean13_barcode(tenant_id)
                        if cand not in seen_variant_barcodes and not self.repo.is_barcode_taken(cand, tenant_id):
                            v_barcode = cand
                            break
                if v_barcode:
                    if v_barcode in seen_variant_barcodes or self.repo.is_barcode_taken(v_barcode, tenant_id):
                        raise ConflictException(f"Variant barcode '{v_barcode}' already exists")
                    seen_variant_barcodes.add(v_barcode)

                variant = ProductVariant(
                    tenant_id=tenant_id,
                    product_id=product.id,
                    variant_name=v_schema.variant_name,
                    sku=v_sku,
                    barcode=v_barcode,
                    size=v_schema.size,
                    color=v_schema.color,
                    attributes=v_schema.attributes,
                    selling_price=v_schema.selling_price,
                    cost_price=v_schema.cost_price,
                    is_active=v_schema.is_active,
                )
                self.db.add(variant)
            self.db.flush()
            product._variants = None

        # Seed opening store stock (and batch record if applicable) atomically
        if opening_stock is not None and opening_stock > 0 and effective_store_id is not None:
            stock_in_kwargs: dict[str, Any] = {
                "store_id": effective_store_id,
                "product_id": product.id,
                "quantity": opening_stock,
                "notes": f"Opening stock on product creation ({product.sku})",
            }
            if product.batch_number:
                stock_in_kwargs["batch_number"] = product.batch_number
            elif product.track_batch:
                stock_in_kwargs["batch_number"] = f"OPEN-{product.sku[:20]}"
            if product.track_expiry and product.expiry_date and product.expiry_date > date.today():
                stock_in_kwargs["expiry_date"] = product.expiry_date
            if product.cost_price and product.cost_price >= Decimal("1.00"):
                stock_in_kwargs["unit_cost"] = product.cost_price

            InventoryService(self.db).stock_in(
                tenant_id=tenant_id,
                data=StockInRequest(**stock_in_kwargs),
                commit=False,
                created_by=created_by_id,
            )

        self.db.commit()
        self.db.expire(product)

        loaded = self.repo.get_by_id(product.id, tenant_id) or product
        return self._enrich_product_metadata(loaded, tenant_id, store_id=effective_store_id)

    def get_product(
        self,
        tenant_id: int,
        product_id: int,
        store_id: Optional[int] = None,
    ) -> Product:
        if product_id <= 0:
            raise NotFoundException(
                "Invalid product ID"
            )

        product = self.repo.get_by_id(
            product_id,
            tenant_id,
        )

        if not product:
            raise NotFoundException(
                "Product not found"
            )

        return self._enrich_product_metadata(product, tenant_id, store_id=store_id)

    def get_by_barcode(
        self,
        tenant_id: int,
        barcode: str,
        store_id: Optional[int] = None,
    ) -> Product:
        barcode = barcode.strip()

        if not barcode:
            raise NotFoundException(
                "Barcode cannot be empty"
            )

        if not barcode.isdigit():
            raise NotFoundException(
                "Invalid barcode"
            )

        if len(barcode) < 8 or len(barcode) > 50:
            raise NotFoundException(
                "Barcode must contain between 8 and 50 digits"
            )

        if len(set(barcode)) == 1:
            raise NotFoundException(
                "Invalid barcode"
            )

        product = self.repo.get_by_barcode(
            barcode,
            tenant_id,
        )

        if not product:
            raise NotFoundException(
                "Product not found for barcode"
            )

        return self._enrich_product_metadata(product, tenant_id, store_id=store_id)

    def search_products(
        self,
        tenant_id: int,
        query: str,
        page: int = 1,
        page_size: int = 20,
        include_inactive: bool = True,
    ) -> list[Product]:
        if page <= 0:
            raise ConflictException(
                "Page must be greater than 0"
            )

        if page_size <= 0 or page_size > 100:
            raise ConflictException(
                "Page size must be between 1 and 100"
            )

        query = query.strip()

        if not query:
            raise ConflictException(
                "Search query cannot be empty"
            )

        skip = (page - 1) * page_size

        products = self.repo.search_products(
            tenant_id,
            query,
            skip,
            page_size,
            include_inactive=include_inactive,
        )
        return products or []
    def list_products(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        include_inactive: bool = False,
        category_id: Optional[int] = None,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> list[Product]:
        if page <= 0:
            raise ConflictException(
                "Page must be greater than 0"
            )

        if page_size <= 0 or page_size > 100:
            raise ConflictException(
                "Page size must be between 1 and 100"
            )

        skip = (page - 1) * page_size

        items = self.repo.list_products(
            tenant_id,
            skip,
            page_size,
            include_inactive,
            category_id=category_id,
            brand=brand,
            stock_status=stock_status,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            search=search,
            store_id=store_id,
            in_store_only=in_store_only,
        )
        return [self._enrich_product_metadata(p, tenant_id, store_id=store_id) for p in items]

    def search_products_with_counts(
        self,
        tenant_id: int,
        query: str,
        page: int = 1,
        page_size: int = 20,
        include_inactive: bool = True,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        if page <= 0:
            raise ConflictException("Page must be greater than 0")
        if page_size <= 0 or page_size > 100:
            raise ConflictException("Page size must be between 1 and 100")
        query = query.strip()
        if not query:
            raise ConflictException("Search query cannot be empty")

        skip = (page - 1) * page_size
        items, total, counts = self.repo.search_products_with_meta(
            tenant_id, query, skip, page_size, include_inactive=include_inactive
        )
        return {
            "success": True,
            "message": "Products retrieved successfully" if items else "No products found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": counts,
        }

    def list_products_with_counts(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        include_inactive: bool = False,
        category_id: Optional[int] = None,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        if page <= 0:
            raise ConflictException("Page must be greater than 0")
        if page_size <= 0 or page_size > 100:
            raise ConflictException("Page size must be between 1 and 100")

        skip = (page - 1) * page_size
        items, total, counts = self.repo.list_products_with_meta(
            tenant_id=tenant_id,
            skip=skip,
            limit=page_size,
            include_inactive=include_inactive,
            category_id=category_id,
            brand=brand,
            stock_status=stock_status,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            search=search,
            store_id=store_id,
            in_store_only=in_store_only,
        )
        items = [self._enrich_product_metadata(p, tenant_id, store_id=store_id) for p in items]
        return {
            "success": True,
            "message": "Products retrieved successfully" if items else "No products found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": counts,
        }

    def update_product(
        self,
        tenant_id: int,
        product_id: int,
        data: ProductUpdate,
    ) -> Product:
        product = self.get_product(
            tenant_id,
            product_id,
        )

        update_data = data.model_dump(
            exclude_unset=True
        )

        if "unit" in update_data:
            requested_raw = update_data.get("unit")
            if requested_raw is None:
                update_data.pop("unit", None)
            else:
                current_raw = (product.unit or "pcs").strip() or "pcs"
                current_norm = normalize_uom(current_raw, allow_unknown=True)
                requested_norm = normalize_uom(requested_raw, allow_unknown=True)
                if requested_norm == current_norm:
                    if current_norm in CANONICAL_UOMS:
                        update_data["unit"] = current_norm
                    else:
                        # Preserve unchanged legacy unknown UOMs during unrelated updates.
                        update_data.pop("unit", None)
                else:
                    if requested_norm not in CANONICAL_UOMS:
                        raise AppException(
                            f"Unsupported unit of measure '{requested_raw}'",
                            status_code=422,
                        )
                    if requested_norm in CANONICAL_DISCRETE_UOMS:
                        inv_qtys = (
                            self.db.query(Inventory.quantity)
                            .filter(
                                Inventory.tenant_id == tenant_id,
                                Inventory.product_id == product.id,
                                Inventory.quantity != 0,
                            )
                            .all()
                        )
                        for (q,) in inv_qtys:
                            qd = Decimal(str(q or 0))
                            if qd != qd.to_integral_value():
                                raise ConflictException(
                                    f"Cannot change product unit to discrete '{requested_norm}' while fractional inventory ({qd}) exists"
                                )
                        batch_qtys = (
                            self.db.query(ProductBatch.remaining_quantity)
                            .filter(
                                ProductBatch.tenant_id == tenant_id,
                                ProductBatch.product_id == product.id,
                                ProductBatch.is_active.is_(True),
                                ProductBatch.remaining_quantity > 0,
                            )
                            .all()
                        )
                        for (bq,) in batch_qtys:
                            bqd = Decimal(str(bq or 0))
                            if bqd != bqd.to_integral_value():
                                raise ConflictException(
                                    f"Cannot change product unit to discrete '{requested_norm}' while fractional active batch stock ({bqd}) exists"
                                )
                    open_po_uoms = (
                        self.db.query(PurchaseOrder.order_number, PurchaseOrderItem.unit_of_measure)
                        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderItem.po_id)
                        .filter(
                            PurchaseOrder.tenant_id == tenant_id,
                            PurchaseOrder.is_deleted.is_(False),
                            PurchaseOrderItem.product_id == product.id,
                            PurchaseOrder.status.in_(
                                ("draft", "pending", "approved", "sent", "ordered", "partially_received")
                            ),
                        )
                        .all()
                    )
                    for order_num, po_uom in open_po_uoms:
                        po_uom_norm = normalize_uom(po_uom or "pcs", allow_unknown=True)
                        if po_uom_norm != requested_norm:
                            raise ConflictException(
                                f"Cannot change product unit to '{requested_norm}': open purchase order #{order_num} uses '{po_uom_norm}'"
                            )
                    update_data["unit"] = requested_norm

        if "category_id" in update_data and update_data["category_id"] is not None:
            cat = self.db.query(Category).filter(
                Category.id == update_data["category_id"],
                Category.tenant_id == tenant_id,
            ).first()
            if not cat:
                raise ConflictException("Category not found or does not belong to this tenant")

        if "sku" in update_data:
            sku = update_data["sku"]

            if sku is not None:
                sku = sku.strip().upper()

                if not sku:
                    raise ConflictException(
                        "SKU cannot be empty"
                    )

                existing_sku = self.repo.get_by_sku(
                    sku,
                    tenant_id,
                )

                if (
                    existing_sku
                    and existing_sku.id != product.id
                ):
                    raise ConflictException(
                        "SKU already exists"
                    )

                update_data["sku"] = sku

        if "barcode" in update_data:
            barcode = update_data["barcode"]

            if barcode is not None:
                barcode = barcode.strip()

                if not barcode:
                    raise ConflictException(
                        "Barcode cannot be empty"
                    )

                if not barcode.isdigit():
                    raise ConflictException(
                        "Barcode must contain digits only"
                    )

                if len(barcode) != 13:
                    raise ConflictException(
                        f"Barcode must contain exactly 13 numeric digits (got {len(barcode)})"
                    )

                if not barcode.startswith("890"):
                    raise ConflictException(
                        "Barcode must start with '890' (EAN-13 India country code)"
                    )

                base = barcode[:12]
                s = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(base))
                expected_check = (10 - (s % 10)) % 10
                if int(barcode[12]) != expected_check:
                    raise ConflictException(
                        f"Invalid EAN-13 check digit: expected {expected_check}, got {barcode[12]}"
                    )

                if len(set(barcode)) == 1:
                    raise ConflictException(
                        "Barcode cannot consist of a single repeated digit"
                    )

                if self.repo.is_barcode_taken(
                    barcode,
                    tenant_id,
                    exclude_product_id=product.id,
                ):
                    raise ConflictException("Barcode already exists")

                update_data["barcode"] = barcode

        effective_sku = update_data.get(
            "sku",
            product.sku,
        )

        effective_barcode = update_data.get(
            "barcode",
            product.barcode,
        )

        if (
            effective_barcode
            and effective_sku == effective_barcode
        ):
            raise ConflictException(
                "SKU and Barcode cannot have the same value"
            )

        effective_mrp = update_data.get(
            "mrp",
            product.mrp,
        )

        effective_price = update_data.get(
            "selling_price",
            product.selling_price,
        )

        if (
            effective_mrp is not None
            and effective_price is not None
            and effective_mrp > 0
            and effective_mrp < effective_price
        ):
            raise ConflictException(
                "MRP cannot be lower than selling price"
            )

        effective_track_batch = update_data.get(
            "track_batch",
            product.track_batch,
        )

        old_track_batch = bool(getattr(product, "track_batch", False))
        new_track_batch = bool(effective_track_batch)
        if "track_batch" in update_data and new_track_batch != old_track_batch:
            from app.models.grn import GRN, GRNItem
            from app.models.order import Order
            from app.models.order_item import OrderItem
            from app.models.order_item_batch_allocation import OrderItemBatchAllocation
            from app.models.order_return import OrderReturn, OrderReturnItem
            from app.models.purchase_order_return import PurchaseOrderReturn, PurchaseOrderReturnItem
            from app.models.sale import Sale, SaleItem
            from app.models.sale_item_batch_allocation import SaleItemBatchAllocation
            from app.models.store_transfer import StoreTransfer
            from app.models.store_transfer_batch_allocation import StoreTransferBatchAllocation
            from app.models.store_transfer_item import StoreTransferItem

            # Lock Product -> Canonical Inventory -> ProductBatch consistently before checking transition preconditions
            locked_prod = (
                self.db.query(Product)
                .filter(Product.id == product.id, Product.tenant_id == tenant_id)
                .with_for_update()
                .first()
            )
            if not locked_prod:
                raise NotFoundException("Product not found")

            inv_rows = (
                self.db.query(Inventory)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.product_id == product.id,
                    Inventory.batch_id.is_(None),
                )
                .order_by(Inventory.store_id.asc(), Inventory.id.asc())
                .with_for_update()
                .all()
            )
            batch_rows = (
                self.db.query(ProductBatch)
                .filter(
                    ProductBatch.tenant_id == tenant_id,
                    ProductBatch.product_id == product.id,
                )
                .order_by(ProductBatch.id.asc())
                .with_for_update()
                .all()
            )

            # Shared open-document blockers for any track_batch toggle
            open_po = (
                self.db.query(PurchaseOrder.order_number)
                .join(PurchaseOrderItem, PurchaseOrderItem.po_id == PurchaseOrder.id)
                .filter(
                    PurchaseOrder.tenant_id == tenant_id,
                    PurchaseOrder.is_deleted.is_(False),
                    PurchaseOrderItem.product_id == product.id,
                    PurchaseOrder.status.in_(
                        ("draft", "pending", "approved", "sent", "ordered", "partially_received")
                    ),
                )
                .first()
            )
            if open_po:
                raise ConflictException(
                    f"Cannot change track_batch: open purchase order #{open_po[0]} exists for this product"
                )

            open_grn = (
                self.db.query(GRN.grn_number)
                .join(GRNItem, GRNItem.grn_id == GRN.id)
                .filter(
                    GRN.tenant_id == tenant_id,
                    GRNItem.product_id == product.id,
                    func.lower(GRN.status).notin_(("received", "rejected", "cancelled")),
                )
                .first()
            )
            if open_grn:
                raise ConflictException(
                    f"Cannot change track_batch: open GRN #{open_grn[0]} exists for this product"
                )

            open_transfer = (
                self.db.query(StoreTransfer.transfer_number)
                .join(StoreTransferItem, StoreTransferItem.transfer_id == StoreTransfer.id)
                .join(Store, Store.id == StoreTransfer.source_store_id)
                .filter(
                    Store.tenant_id == tenant_id,
                    StoreTransferItem.product_id == product.id,
                    func.lower(StoreTransfer.status).in_(("draft", "approved", "dispatched")),
                )
                .first()
            )
            if open_transfer:
                raise ConflictException(
                    f"Cannot change track_batch: open store transfer #{open_transfer[0]} exists for this product"
                )

            open_order_return = (
                self.db.query(OrderReturn.return_number)
                .join(OrderReturnItem, OrderReturnItem.order_return_id == OrderReturn.id)
                .filter(
                    OrderReturn.tenant_id == tenant_id,
                    OrderReturnItem.product_id == product.id,
                    func.lower(OrderReturn.status).in_(("requested", "pending", "approved")),
                )
                .first()
            )
            if open_order_return:
                raise ConflictException(
                    f"Cannot change track_batch: open order return #{open_order_return[0]} exists for this product"
                )

            open_po_return = (
                self.db.query(PurchaseOrderReturn.return_number)
                .join(PurchaseOrderReturnItem, PurchaseOrderReturnItem.purchase_order_return_id == PurchaseOrderReturn.id)
                .filter(
                    PurchaseOrderReturn.tenant_id == tenant_id,
                    PurchaseOrderReturnItem.product_id == product.id,
                    func.lower(PurchaseOrderReturn.status).in_(("requested", "approved")),
                )
                .first()
            )
            if open_po_return:
                raise ConflictException(
                    f"Cannot change track_batch: open purchase order return #{open_po_return[0]} exists for this product"
                )

            if not old_track_batch and new_track_batch:
                batch_sum_by_store: dict[int, Decimal] = {}
                for b in batch_rows:
                    if getattr(b, "is_active", True) and Decimal(str(b.remaining_quantity or 0)) > Decimal("0"):
                        batch_sum_by_store[b.store_id] = (
                            batch_sum_by_store.get(b.store_id, Decimal("0"))
                            + Decimal(str(b.remaining_quantity or 0))
                        )
                for inv in inv_rows:
                    inv_qty = Decimal(str(inv.quantity or 0))
                    store_batch_total = batch_sum_by_store.get(inv.store_id, Decimal("0"))
                    if inv_qty != Decimal("0") and inv_qty != store_batch_total:
                        raise ConflictException(
                            f"Cannot enable track_batch while store #{inv.store_id} has unbatched inventory "
                            f"({inv_qty} vs batch total {store_batch_total}); clear or reconcile inventory before enabling batch tracking"
                        )
            else:
                for b in batch_rows:
                    rem = Decimal(str(b.remaining_quantity or 0))
                    if getattr(b, "is_active", True) and rem > Decimal("0"):
                        raise ConflictException(
                            f"Cannot disable track_batch while active batch '{b.batch_number}' has remaining stock ({rem})"
                        )
                    if rem > Decimal("0"):
                        raise ConflictException(
                            f"Cannot disable track_batch while batch '{b.batch_number}' still has remaining stock ({rem})"
                        )

                open_order_alloc = (
                    self.db.query(OrderItemBatchAllocation.id)
                    .join(OrderItem, OrderItem.id == OrderItemBatchAllocation.order_item_id)
                    .join(Order, Order.id == OrderItem.order_id)
                    .filter(
                        Order.tenant_id == tenant_id,
                        OrderItem.product_id == product.id,
                        func.lower(Order.status).notin_(("delivered", "completed", "cancelled", "returned")),
                        OrderItemBatchAllocation.quantity > OrderItemBatchAllocation.returned_quantity,
                    )
                    .first()
                )
                if open_order_alloc:
                    raise ConflictException(
                        "Cannot disable track_batch while unfulfilled order batch allocations remain"
                    )

                open_sale_alloc = (
                    self.db.query(SaleItemBatchAllocation.id)
                    .join(SaleItem, SaleItem.id == SaleItemBatchAllocation.sale_item_id)
                    .join(Sale, Sale.id == SaleItem.sale_id)
                    .filter(
                        Sale.tenant_id == tenant_id,
                        SaleItem.product_id == product.id,
                        func.lower(Sale.payment_status).notin_(("paid", "completed", "voided", "cancelled", "refunded", "returned")),
                        SaleItemBatchAllocation.quantity > SaleItemBatchAllocation.returned_quantity,
                    )
                    .first()
                )
                if open_sale_alloc:
                    raise ConflictException(
                        "Cannot disable track_batch while open sale batch allocations remain"
                    )

                open_transfer_alloc = (
                    self.db.query(StoreTransferBatchAllocation.id)
                    .join(StoreTransferItem, StoreTransferItem.id == StoreTransferBatchAllocation.transfer_item_id)
                    .join(StoreTransfer, StoreTransfer.id == StoreTransferItem.transfer_id)
                    .join(Store, Store.id == StoreTransfer.source_store_id)
                    .filter(
                        Store.tenant_id == tenant_id,
                        StoreTransferItem.product_id == product.id,
                        func.lower(StoreTransfer.status).in_(("draft", "approved", "dispatched")),
                    )
                    .first()
                )
                if open_transfer_alloc:
                    raise ConflictException(
                        "Cannot disable track_batch while open store transfer batch allocations remain"
                    )

        effective_track_expiry = update_data.get(
            "track_expiry",
            product.track_expiry,
        )

        effective_batch_number = update_data.get(
            "batch_number",
            product.batch_number,
        )

        effective_expiry_date = update_data.get(
            "expiry_date",
            product.expiry_date,
        )

        if effective_track_batch:
            if (
                not effective_batch_number
                or not str(effective_batch_number).strip()
            ):
                raise ConflictException(
                    "batch_number is required when track_batch is true"
                )

            batch_value = str(
                effective_batch_number
            ).strip()

            if batch_value.lower() in {
                "string",
                "null",
                "none",
                "undefined",
                "test",
                "sample",
                "temp",
                "n/a",
                "na",
            }:
                raise ConflictException(
                    f"Batch number cannot be placeholder '{batch_value}'"
                )

        if effective_track_expiry:
            if effective_expiry_date is None:
                raise ConflictException(
                    "expiry_date is required when track_expiry is true"
                )

            if effective_expiry_date < date.today():
                raise ConflictException(
                    "expiry_date cannot be in the past"
                )

        if (
            "is_active" in update_data
            and not product.is_active
            and update_data["is_active"] is True
        ):
            if (
                effective_track_expiry
                and not effective_track_batch
                and effective_expiry_date
                and effective_expiry_date < date.today()
            ):
                raise ConflictException("Cannot activate an expired product")
            entitlement_svc = SaaSEntitlementService(
                self.db
            )

            entitlement_svc.require_limit(
                tenant_id=tenant_id,
                dimension=EntitlementDimension.PRODUCTS,
                requested_amount=1,
                lock_tenant=True,
            )

        for key, value in update_data.items():
            setattr(
                product,
                key,
                value,
            )

        updated = self.repo.update(product)
        return self.repo.get_by_id(product.id, tenant_id) or updated

    def toggle_status(
        self,
        tenant_id: int,
        product_id: int,
    ) -> Product:
        product = self.repo.get_by_id(
            product_id,
            tenant_id,
        )

        if not product:
            raise NotFoundException(
                "Product not found"
            )

        # Quota check only when toggling inactive -> active
        if not product.is_active:
            from datetime import date
            if (
                getattr(product, "track_expiry", False)
                and not getattr(product, "track_batch", False)
                and product.expiry_date
                and product.expiry_date < date.today()
            ):
                raise ConflictException("Cannot activate an expired product")
            entitlement_svc = SaaSEntitlementService(self.db)
            entitlement_svc.require_limit(
                tenant_id=tenant_id,
                dimension=EntitlementDimension.PRODUCTS,
                requested_amount=1,
                lock_tenant=True,
            )

        product.is_active = not product.is_active

        updated = self.repo.update(product)
        return self.repo.get_by_id(product.id, tenant_id) or updated

    def delete_product(
        self,
        tenant_id: int,
        product_id: int,
    ) -> None:
        product = self.get_product(
            tenant_id,
            product_id,
        )

        if self.repo.has_transactions(product.id):
            raise HTTPException(
                status_code=400,
                detail="Cannot delete product with existing sales, purchase, inventory movements, or order records. Please deactivate it instead.",
            )

        # Delete image files on disk
        for img in product.images:
            if img.image_url and img.image_url.startswith("/uploads/products/"):
                rel_path = img.image_url.lstrip("/")
                try:
                    if os.path.exists(rel_path):
                        os.remove(rel_path)
                except Exception:
                    pass

        try:
            self.repo.delete(product)
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=400,
                detail="Cannot delete product with existing sales, purchase, inventory movements, or order records. Please deactivate it instead.",
            )

    def get_barcode_image(
        self,
        tenant_id: int,
        product_id: int,
    ) -> bytes:
        product = self.get_product(
            tenant_id,
            product_id,
        )

        if not product.barcode:
            raise NotFoundException(
                "Product has no barcode"
            )

        return generate_barcode_image(
            product.barcode,
            product.name,
        )

    def list_low_stock(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        threshold: int = 10,
    ) -> List[ProductLowStockResponse]:
        if threshold <= 0:
            raise ConflictException(
                "Threshold must be greater than 0"
            )

        if threshold > 1000000:
            raise ConflictException(
                "Threshold must not exceed 1000000"
            )

        target_store_id = store_id
        if target_store_id is not None:
            if target_store_id <= 0:
                raise ConflictException(
                    "Store ID must be greater than 0"
                )

            store = (
                self.db.query(Store)
                .filter(
                    Store.id == target_store_id,
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .first()
            )

            if not store:
                raise NotFoundException(
                    "Store not found"
                )
        else:
            store = (
                self.db.query(Store)
                .filter(
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .order_by(Store.is_main.desc(), Store.id.asc())
                .first()
            )
            if not store:
                return []
            target_store_id = store.id

        rows = self.repo.list_low_stock(
            tenant_id,
            target_store_id,
            threshold,
        )

        result = []

        for product, qty in rows:
            response = ProductLowStockResponse.model_validate(
                product
            )

            response.store_id = target_store_id
            response.current_stock = qty
            response.quantity = qty
            response.threshold = threshold

            result.append(response)

        return result

    def list_low_stock_with_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        threshold: int = 10,
    ) -> dict:
        items = self.list_low_stock(tenant_id, store_id, threshold)
        total = len(items)
        return {
            "success": True,
            "message": "Low stock products retrieved successfully" if items else "No low stock products found",
            "items": items,
            "total": total,
            "page": 1,
            "page_size": total,
            "total_pages": 1 if total > 0 else 0,
            "counts": {"total": total},
        }

    def list_expiring_soon(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        days: int = 30,
    ) -> list[Product]:
        if days <= 0 or days > 365:
            raise ConflictException(
                "Days must be between 1 and 365"
            )

        target_store_id = store_id
        if target_store_id is not None:
            if target_store_id <= 0:
                raise ConflictException(
                    "Store ID must be greater than 0"
                )
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == target_store_id,
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .first()
            )
            if not store:
                raise NotFoundException(
                    "Store not found"
                )
        else:
            store = (
                self.db.query(Store)
                .filter(
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .order_by(Store.is_main.desc(), Store.id.asc())
                .first()
            )
            if not store:
                return []
            target_store_id = store.id

        return self.repo.list_expiring_soon(
            tenant_id,
            target_store_id,
            days,
        )

    def list_expiring_soon_with_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        days: int = 30,
    ) -> dict:
        items = self.list_expiring_soon(tenant_id, store_id, days)
        total = len(items)
        return {
            "success": True,
            "message": "Expiring products retrieved successfully" if items else "No expiring products found",
            "items": items,
            "total": total,
            "page": 1,
            "page_size": total,
            "total_pages": 1 if total > 0 else 0,
            "counts": {"total": total},
        }

    def generate_barcode_for_product(
        self,
        tenant_id: int,
        product_id: int,
        overwrite: bool = False,
    ) -> Product:
        product = self.get_product(
            tenant_id,
            product_id,
        )

        # If product already has a barcode and overwrite is false,
        # safely and idempotently return the existing barcode instead of raising 409
        if product.barcode and not overwrite:
            return product

        for _ in range(15):
            candidate = generate_ean13_barcode(tenant_id)
            if not self.repo.is_barcode_taken(candidate, tenant_id, exclude_product_id=product.id):
                product.barcode = candidate
                self.db.commit()
                self.db.refresh(product)
                return product

        raise ConflictException("Failed to generate a unique barcode. Please try again.")

    def generate_missing_barcodes(
        self,
        tenant_id: int,
    ) -> dict:
        products_without_barcode = (
            self.db.query(Product)
            .filter(
                Product.tenant_id == tenant_id,
                (Product.barcode.is_(None) | (Product.barcode == "")),
            )
            .all()
        )

        updated_count = 0
        for p in products_without_barcode:
            for _ in range(10):
                candidate = generate_ean13_barcode(tenant_id)
                if not self.repo.is_barcode_taken(candidate, tenant_id):
                    p.barcode = candidate
                    updated_count += 1
                    break

        if updated_count > 0:
            self.db.commit()

        return {
            "success": True,
            "total_checked": len(products_without_barcode),
            "updated_count": updated_count,
            "message": f"Successfully generated barcodes for {updated_count} products",
        }

    def get_catalog_summary(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict:
        if store_id is not None:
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

        return self.repo.get_catalog_summary(
            tenant_id=tenant_id,
            store_id=store_id,
        )

    def get_barcode_label(
        self,
        tenant_id: int,
        product_id: int,
        store_id: Optional[int] = None,
    ) -> dict:
        product = self.get_product(tenant_id, product_id)

        # If product has no barcode, auto-generate one
        if not product.barcode:
            product = self.generate_barcode_for_product(tenant_id, product_id)

        store_name = None
        if store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == store_id,
                    Store.tenant_id == tenant_id,
                )
                .first()
            )
            if store:
                store_name = store.name

        if not store_name:
            main_store = (
                self.db.query(Store)
                .filter(Store.tenant_id == tenant_id, Store.is_active.is_(True))
                .order_by(Store.is_main.desc(), Store.id.asc())
                .first()
            )
            if main_store:
                store_name = main_store.name

        sticker_bytes = generate_thermal_sticker_image(
            barcode_value=product.barcode,
            product_name=product.name,
            selling_price=product.selling_price,
            mrp=product.mrp,
            store_name=store_name,
            sku=product.sku,
        )
        b64_str = base64.b64encode(sticker_bytes).decode("ascii")

        return {
            "product_id": product.id,
            "product_name": product.name,
            "sku": product.sku,
            "barcode": product.barcode,
            "mrp": product.mrp,
            "selling_price": product.selling_price,
            "store_name": store_name,
            "currency_symbol": "₹",
            "barcode_image_base64": f"data:image/png;base64,{b64_str}",
            "label_format": "50x25mm",
        }

    def get_barcode_sticker_image(
        self,
        tenant_id: int,
        product_id: int,
        store_id: Optional[int] = None,
    ) -> bytes:
        product = self.get_product(tenant_id, product_id)
        if not product.barcode:
            product = self.generate_barcode_for_product(tenant_id, product_id)

        store_name = None
        if store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == store_id,
                    Store.tenant_id == tenant_id,
                )
                .first()
            )
            if store:
                store_name = store.name

        if not store_name:
            main_store = (
                self.db.query(Store)
                .filter(Store.tenant_id == tenant_id, Store.is_active.is_(True))
                .order_by(Store.is_main.desc(), Store.id.asc())
                .first()
            )
            if main_store:
                store_name = main_store.name

        return generate_thermal_sticker_image(
            barcode_value=product.barcode,
            product_name=product.name,
            selling_price=product.selling_price,
            mrp=product.mrp,
            store_name=store_name,
            sku=product.sku,
        )

    def export_products(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        category_id: Optional[int] = None,
        brand: Optional[str] = None,
        is_active: Optional[bool] = None,
        store_id: Optional[int] = None,
        format: str = "csv",
    ) -> tuple[Any, str, str]:
        import csv
        from datetime import datetime
        from io import BytesIO, StringIO
        from sqlalchemy import func, or_
        from sqlalchemy.orm import joinedload, selectinload
        from app.models.inventory import Inventory
        from app.services.excel_export_service import ExcelExportService

        f_clean = format.value if hasattr(format, "value") else str(format).strip().lower()
        if f_clean not in ["excel", "csv"]:
            f_clean = "csv"

        query = (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                joinedload(Product.category),
            )
            .filter(Product.tenant_id == tenant_id)
        )

        if is_active is not None:
            query = query.filter(Product.is_active.is_(is_active))

        if category_id is not None:
            query = query.filter(Product.category_id == category_id)

        if brand:
            query = query.filter(Product.brand.ilike(f"%{brand.strip()}%"))

        if search:
            q = search.strip()
            if q:
                conditions = [
                    Product.name.ilike(f"%{q}%"),
                    Product.sku.ilike(f"%{q}%"),
                    Product.brand.ilike(f"%{q}%"),
                    Product.barcode.ilike(f"%{q}%"),
                ]
                if q.isdigit():
                    conditions.append(Product.hsn_code.like(f"{q}%"))
                else:
                    conditions.append(Product.hsn_code.ilike(f"%{q}%"))
                query = query.filter(or_(*conditions))

        if store_id is not None:
            query = query.filter(self.repo._store_product_scope_filter(tenant_id, store_id))

        products = query.order_by(Product.name.asc()).all()

        # Inventory map for stock quantities
        inv_query = (
            self.db.query(
                Inventory.product_id,
                func.coalesce(func.sum(Inventory.quantity), 0).label("tot_qty"),
            )
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
            )
        )
        if store_id is not None:
            inv_query = inv_query.filter(Inventory.store_id == store_id)
        inv_map = {row[0]: row[1] for row in inv_query.group_by(Inventory.product_id).all()}

        headers = [
            "Product ID",
            "Product Name",
            "SKU",
            "Barcode",
            "Category",
            "Brand",
            "HSN Code",
            "Cost Price",
            "Selling Price",
            "MRP",
            "Current Stock",
            "GST Rate (%)",
            "Expiry Date",
            "Status",
            "Created Date",
        ]

        rows = []
        for p in products:
            cat_name = p.category.name if p.category else ""
            status_str = "Active" if p.is_active else "Inactive"
            stock_qty = float(inv_map.get(p.id, 0))
            cost_p = float(p.cost_price) if p.cost_price is not None else 0.0
            sell_p = float(p.selling_price) if p.selling_price is not None else 0.0
            mrp_val = float(p.mrp) if p.mrp is not None else sell_p
            tax_rate_val = f"{p.tax_rate}%" if p.tax_rate is not None else "0%"
            exp_date = (
                p.expiry_date.strftime("%Y-%m-%d")
                if (getattr(p, "track_expiry", False) and p.expiry_date)
                else ""
            )
            created_str = p.created_at.strftime("%Y-%m-%d %H:%M:%S") if p.created_at else ""

            rows.append([
                p.id,
                p.name,
                p.sku,
                p.barcode or "",
                cat_name,
                p.brand or "",
                p.hsn_code or "",
                cost_p,
                sell_p,
                mrp_val,
                stock_qty,
                tax_rate_val,
                exp_date,
                status_str,
                created_str,
            ])

        timestamp_str = datetime.utcnow().strftime("%Y%m%d_%H%M%S")

        if f_clean == "excel":
            output = ExcelExportService().export_to_stream(
                sheet_title="Products",
                headers=headers,
                rows=rows,
            )
            return (
                output,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                f"products_{timestamp_str}.xlsx",
            )
        else:
            str_output = StringIO()
            writer = csv.writer(str_output)
            writer.writerow(headers)
            for r in rows:
                writer.writerow(r)
            bytes_output = BytesIO(str_output.getvalue().encode("utf-8"))
            bytes_output.seek(0)
            return (
                bytes_output,
                "text/csv",
                f"products_{timestamp_str}.csv",
            )
