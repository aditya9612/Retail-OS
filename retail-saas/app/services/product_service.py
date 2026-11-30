import base64
from datetime import date
from decimal import Decimal
import os
from typing import Any, List, Optional

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictException, NotFoundException
from app.models.category import Category
from app.models.product import Product
from app.models.saas_plan_entitlement import EntitlementDimension
from app.models.store import Store
from app.repositories.product_repo import ProductRepository
from app.schemas.product import (
    ProductCreate,
    ProductLowStockResponse,
    ProductUpdate,
)
from app.services.saas_entitlement_service import SaaSEntitlementService
from app.utils.barcode_generator import (
    generate_barcode_image,
    generate_ean13_barcode,
    generate_thermal_sticker_image,
)


class ProductService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = ProductRepository(db)

    def create_product(
        self,
        tenant_id: int,
        data: ProductCreate,
    ) -> Product:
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

        product_data["sku"] = sku
        product_data["barcode"] = barcode

        product = Product(
            tenant_id=tenant_id,
            **product_data,
        )

        product = self.repo.create(product)

        self.db.commit()
        self.db.refresh(product)

        return self.repo.get_by_id(product.id, tenant_id) or product

    def get_product(
        self,
        tenant_id: int,
        product_id: int,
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

        return product

    def get_by_barcode(
        self,
        tenant_id: int,
        barcode: str,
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

        return product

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

        return self.repo.list_products(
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
        )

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
            if effective_expiry_date and effective_expiry_date < date.today():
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
            if product.expiry_date and product.expiry_date < date.today():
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
        store_id: int,
        threshold: int = 10,
    ) -> List[ProductLowStockResponse]:
        if store_id <= 0:
            raise ConflictException(
                "Store ID must be greater than 0"
            )

        if threshold <= 0:
            raise ConflictException(
                "Threshold must be greater than 0"
            )

        if threshold > 1000000:
            raise ConflictException(
                "Threshold must not exceed 1000000"
            )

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
            raise NotFoundException(
                "Store not found"
            )

        rows = self.repo.list_low_stock(
            tenant_id,
            store_id,
            threshold,
        )

        result = []

        for product, qty in rows:
            response = ProductLowStockResponse.model_validate(
                product
            )

            response.store_id = store_id
            response.current_stock = qty
            response.quantity = qty
            response.threshold = threshold

            result.append(response)

        return result

    def list_expiring_soon(
        self,
        tenant_id: int,
        store_id: int,
        days: int = 30,
    ) -> list[Product]:
        if store_id <= 0:
            raise ConflictException(
                "Store ID must be greater than 0"
            )

        if days <= 0 or days > 365:
            raise ConflictException(
                "Days must be between 1 and 365"
            )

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
            raise NotFoundException(
                "Store not found"
            )

        return self.repo.list_expiring_soon(
            tenant_id,
            store_id,
            days,
        )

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

        # If product already has a barcode and overwrite is false, protect existing barcode and raise Conflict
        if product.barcode and not overwrite:
            raise ConflictException(
                f"Product '{product.name}' already has barcode '{product.barcode}'. Set overwrite=true to replace it."
            )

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

    def bulk_create_products(
        self,
        tenant_id: int,
        items: list[ProductCreate],
    ) -> dict:
        if not items:
            raise ConflictException("No products provided for bulk creation")

        entitlement_svc = SaaSEntitlementService(self.db)
        entitlement_svc.require_limit(
            tenant_id=tenant_id,
            dimension=EntitlementDimension.PRODUCTS,
            requested_amount=len(items),
            lock_tenant=True,
        )

        created_products: list[Product] = []

        for data in items:
            sku = data.sku.strip().upper()
            barcode = data.barcode.strip() if data.barcode else None

            if data.category_id is not None:
                cat = self.db.query(Category).filter(
                    Category.id == data.category_id,
                    Category.tenant_id == tenant_id,
                ).first()
                if not cat:
                    raise ConflictException(f"Category {data.category_id} not found or does not belong to this tenant")

            if not barcode:
                for _ in range(10):
                    candidate = generate_ean13_barcode(tenant_id)
                    if not self.repo.is_barcode_taken(candidate, tenant_id):
                        barcode = candidate
                        break

            if self.repo.is_sku_taken(sku, tenant_id):
                raise ConflictException(f"SKU '{sku}' already exists")

            if barcode and self.repo.is_barcode_taken(barcode, tenant_id):
                raise ConflictException(f"Barcode '{barcode}' already exists")

            product_data = data.model_dump()
            product_data["sku"] = sku
            product_data["barcode"] = barcode

            product = Product(
                tenant_id=tenant_id,
                **product_data,
            )
            self.db.add(product)
            self.db.flush()
            created_products.append(product)

        self.db.commit()

        # Refresh all created products with relations
        final_products = [
            self.repo.get_by_id(p.id, tenant_id) or p
            for p in created_products
        ]

        return {
            "success": True,
            "total_created": len(final_products),
            "products": final_products,
        }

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

        products = query.order_by(Product.name.asc()).all()

        # Inventory map for stock quantities
        inv_query = (
            self.db.query(
                Inventory.product_id,
                func.coalesce(func.sum(Inventory.quantity), 0).label("tot_qty"),
            )
            .filter(Inventory.tenant_id == tenant_id)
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
            exp_date = p.expiry_date.strftime("%Y-%m-%d") if p.expiry_date else ""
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
