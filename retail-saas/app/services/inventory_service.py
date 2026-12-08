from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import case, distinct, func, or_, text
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import AppException, NotFoundException
from app.models.category import Category
from app.models.document_sequence import DocumentSequence
from app.models.inventory import Inventory, StockMovement
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.models.store import Store
from app.models.store_transfer import StoreTransfer
from app.models.supplier import Supplier
from app.schemas.inventory import (
    BulkInventoryAdjustmentRequest,
    InventoryAdjustmentRequest,
    InventoryResponse,
    StockInRequest,
    StockOutRequest,
    StockTransferRequest,
)
from app.utils.constants import StockMovementType
from app.utils.helpers import cache_delete_pattern


class InventoryService:
    def __init__(self, db: Session):
        self.db = db

    def _generate_movement_reference(self, tenant_id: int, prefix: str) -> tuple[int, str]:
        year = datetime.utcnow().year
        doc_type = f"stock_{prefix.lower()}"
        bind = self.db.get_bind()
        if bind.dialect.name == "mysql":
            self.db.execute(
                text(
                    "INSERT INTO document_sequences (tenant_id, doc_type, year, last_number, created_at, updated_at) "
                    "VALUES (:tenant_id, :doc_type, :year, 0, NOW(), NOW()) "
                    "ON DUPLICATE KEY UPDATE id=id"
                ),
                {"tenant_id": tenant_id, "doc_type": doc_type, "year": year},
            )
            self.db.flush()
        else:
            self.db.execute(
                text(
                    "INSERT OR IGNORE INTO document_sequences (tenant_id, doc_type, year, last_number, created_at, updated_at) "
                    "VALUES (:tenant_id, :doc_type, :year, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"tenant_id": tenant_id, "doc_type": doc_type, "year": year},
            )
            self.db.flush()

        row = (
            self.db.query(DocumentSequence)
            .filter(
                DocumentSequence.tenant_id == tenant_id,
                DocumentSequence.doc_type == doc_type,
                DocumentSequence.year == year,
            )
            .with_for_update()
            .first()
        )
        if not row:
            row = DocumentSequence(
                tenant_id=tenant_id,
                doc_type=doc_type,
                year=year,
                last_number=0,
            )
            self.db.add(row)
            self.db.flush()

        row.last_number += 1
        self.db.flush()
        return row.last_number, f"{prefix}-{year}-{row.last_number:06d}"

    def _get_product(self, tenant_id: int, product_id: int) -> Product:
        product = (
            self.db.query(Product)
            .filter(
                Product.id == product_id,
                Product.tenant_id == tenant_id,
            )
            .first()
        )

        if not product:
            raise NotFoundException(f"Product with ID {product_id} not found")

        return product

    def _get_store(self, tenant_id: int, store_id: int, message: Optional[str] = None) -> Store:
        store = (
            self.db.query(Store)
            .filter(
                Store.id == store_id,
                Store.tenant_id == tenant_id,
            )
            .first()
        )

        if not store:
            raise NotFoundException(message or f"Store with ID {store_id} not found")

        return store

    def _get_or_create_inventory(self, tenant_id: int, store_id: int, product_id: int) -> Inventory:
        inventory = (
            self.db.query(Inventory)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == store_id,
                Inventory.product_id == product_id,
            )
            .first()
        )

        if not inventory:
            product = (
                self.db.query(Product)
                .filter(
                    Product.id == product_id,
                    Product.tenant_id == tenant_id,
                )
                .first()
            )
            min_alert = getattr(product, "min_stock_alert", None) or 5
            inventory = Inventory(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product_id,
                quantity=0,
                min_stock_level=min_alert,
                reorder_point=min_alert,
                max_stock_level=max(min_alert * 20, 100),
            )
            self.db.add(inventory)
            self.db.flush()

        return inventory

    def get_sellable_stock(
        self,
        tenant_id: int,
        store_id: int,
        product_id: int,
        variant_id: Optional[int] = None,
    ) -> Decimal:
        """
        Return the exact sellable stock quantity for (tenant_id, store_id, product_id[, variant_id])
        that both POS / Inventory displays and Order / Invoice confirmation permit.
        Combines active non-expired ProductBatch rows with any non-expired unbatched Inventory rows.
        """
        product = (
            self.db.query(Product)
            .filter(Product.id == product_id, Product.tenant_id == tenant_id)
            .first()
        )
        if not product or (hasattr(product, "is_active") and not product.is_active):
            return Decimal("0.0000")

        today = date.today()
        if getattr(product, "expiry_date", None) and product.expiry_date < today:
            return Decimal("0.0000")

        # 1. Active non-expired batch stock matching strict variant isolation
        batch_query = self.db.query(
            func.coalesce(func.sum(ProductBatch.remaining_quantity), Decimal("0.0000"))
        ).filter(
            ProductBatch.tenant_id == tenant_id,
            ProductBatch.store_id == store_id,
            ProductBatch.product_id == product_id,
            ProductBatch.is_active.is_(True),
            ProductBatch.remaining_quantity > 0,
            or_(ProductBatch.expiry_date.is_(None), ProductBatch.expiry_date >= today),
        )
        if variant_id is not None:
            batch_query = batch_query.filter(ProductBatch.variant_id == variant_id)
        else:
            batch_query = batch_query.filter(ProductBatch.variant_id.is_(None))

        batch_avail = Decimal(str(batch_query.scalar() or Decimal("0.0000")))

        # Variant-specific requests must not borrow unbatched product-level Inventory
        if variant_id is not None:
            return batch_avail

        # 2. Unbatched non-expired Inventory rows (batch_id IS NULL)
        unbatched_avail = Decimal(
            str(
                self.db.query(
                    func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000"))
                )
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store_id,
                    Inventory.product_id == product_id,
                    Inventory.batch_id.is_(None),
                    Inventory.quantity > 0,
                    or_(Inventory.expiry_date.is_(None), Inventory.expiry_date >= today),
                )
                .scalar()
                or Decimal("0.0000")
            )
        )

        # 3. For batched Inventory rows that lack a valid batch link or non-batch products:
        total = batch_avail + unbatched_avail
        if not getattr(product, "track_batch", False) and batch_avail == Decimal("0.0000"):
            raw_sum = Decimal(
                str(
                    self.db.query(
                        func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000"))
                    )
                    .filter(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == store_id,
                        Inventory.product_id == product_id,
                        Inventory.quantity > 0,
                    )
                    .scalar()
                    or Decimal("0.0000")
                )
            )
            return max(total, raw_sum)

        return total

    def reconcile_unbatched_inventory_for_sale(
        self,
        tenant_id: int,
        store_id: int,
        product_id: int,
    ) -> list[ProductBatch]:
        """
        Materialize any non-expired unbatched Inventory rows (batch_id IS NULL, quantity > 0)
        into active ProductBatch records so batch allocation on Order/Invoice confirmation
        honors all valid stock visible in GET /inventory without drift.
        """
        product = (
            self.db.query(Product)
            .filter(Product.id == product_id, Product.tenant_id == tenant_id)
            .first()
        )
        if not product:
            return []

        today = date.today()
        unbatched_rows = (
            self.db.query(Inventory)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == store_id,
                Inventory.product_id == product_id,
                Inventory.batch_id.is_(None),
                Inventory.quantity > 0,
                or_(Inventory.expiry_date.is_(None), Inventory.expiry_date >= today),
            )
            .order_by(Inventory.id.asc())
            .all()
        )
        if not unbatched_rows:
            return []

        created_batches: list[ProductBatch] = []
        sku_token = (getattr(product, "sku", None) or f"PRD{product.id}")[:20]

        for inv in unbatched_rows:
            qty = Decimal(str(inv.quantity or Decimal("0.0000")))
            if qty <= Decimal("0.0000"):
                continue

            base_bn = (getattr(product, "batch_number", None) or "").strip() or f"AUTO-{sku_token}-S{store_id}"
            candidate_bn = base_bn
            existing_bn = (
                self.db.query(ProductBatch)
                .filter(
                    ProductBatch.tenant_id == tenant_id,
                    ProductBatch.store_id == store_id,
                    ProductBatch.product_id == product_id,
                    ProductBatch.batch_number == candidate_bn,
                )
                .first()
            )
            eff_expiry = inv.expiry_date or getattr(product, "expiry_date", None)
            if existing_bn and (existing_bn.variant_id is not None or not existing_bn.is_active):
                candidate_bn = f"AUTO-{sku_token}-I{inv.id}"
                existing_bn = None

            if existing_bn:
                existing_bn.quantity += qty
                existing_bn.remaining_quantity += qty
                if eff_expiry and not existing_bn.expiry_date:
                    existing_bn.expiry_date = eff_expiry
                batch = existing_bn
            else:
                batch = ProductBatch(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    product_id=product_id,
                    variant_id=None,
                    batch_number=candidate_bn,
                    expiry_date=eff_expiry,
                    unit_cost=getattr(product, "cost_price", None) or Decimal("0.00"),
                    quantity=qty,
                    remaining_quantity=qty,
                    is_active=True,
                )
                self.db.add(batch)
                self.db.flush()

            inv.batch_id = batch.id
            created_batches.append(batch)

        self.db.flush()
        return created_batches

    def stock_in(
        self,
        tenant_id: int,
        data: StockInRequest,
        commit: bool = True,
        movement_type: Optional[str] = None,
        reference_id: Optional[int] = None,
        reference_type: Optional[str] = None,
    ) -> StockMovement:
        product = self._get_product(tenant_id, data.product_id)
        self._get_store(tenant_id, data.store_id)

        if data.quantity <= 0:
            raise AppException("quantity must be greater than 0")

        if data.unit_cost is not None and data.unit_cost < Decimal("1.00"):
            raise AppException("unit_cost must be at least 1.00")

        if data.expiry_date and data.expiry_date <= date.today():
            raise AppException("Expiry date cannot be in the past or today (must be a future date)")

        supplier = None
        if data.supplier_id:
            supplier = (
                self.db.query(Supplier)
                .filter(
                    Supplier.id == data.supplier_id,
                    Supplier.tenant_id == tenant_id,
                )
                .first()
            )
            if not supplier:
                raise NotFoundException(f"Supplier with ID {data.supplier_id} not found")
            if movement_type is None and not getattr(supplier, "is_active", True):
                raise AppException(f"Supplier '{supplier.name}' is inactive", status_code=422)

        inventory = self._get_or_create_inventory(
            tenant_id,
            data.store_id,
            data.product_id,
        )
        if supplier is not None:
            inventory.supplier_id = supplier.id

        previous_stock = inventory.quantity
        inventory.quantity += data.quantity
        new_stock = inventory.quantity

        if data.unit_cost is not None and data.unit_cost > Decimal("0.00"):
            product.cost_price = data.unit_cost

        batch = None
        effective_batch_number = data.batch_number
        if not effective_batch_number and getattr(product, "track_batch", False):
            sku_token = (getattr(product, "sku", None) or f"PRD{product.id}")[:20]
            effective_batch_number = getattr(product, "batch_number", None) or f"BATCH-{sku_token}"

        if effective_batch_number:
            batch = (
                self.db.query(ProductBatch)
                .filter(
                    ProductBatch.tenant_id == tenant_id,
                    ProductBatch.store_id == data.store_id,
                    ProductBatch.product_id == data.product_id,
                    ProductBatch.batch_number == effective_batch_number,
                )
                .first()
            )
            if not batch:
                batch = ProductBatch(
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    product_id=data.product_id,
                    batch_number=effective_batch_number,
                    expiry_date=data.expiry_date or getattr(product, "expiry_date", None),
                    unit_cost=data.unit_cost or getattr(product, "cost_price", None) or Decimal("0.00"),
                    quantity=data.quantity,
                    remaining_quantity=data.quantity,
                    is_active=True,
                )
                self.db.add(batch)
                self.db.flush()
            else:
                batch.quantity += data.quantity
                batch.remaining_quantity += data.quantity
                if data.expiry_date:
                    batch.expiry_date = data.expiry_date
                self.db.flush()

            # Keep batch-mirrored Inventory separate from any existing unbatched Inventory with stock
            batch_inv = (
                self.db.query(Inventory)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == data.store_id,
                    Inventory.product_id == data.product_id,
                    Inventory.batch_id == batch.id,
                )
                .first()
            )
            if batch_inv:
                if batch_inv.id != inventory.id:
                    inventory.quantity = previous_stock
                    inventory = batch_inv
                    previous_stock = inventory.quantity
                    inventory.quantity += data.quantity
                    new_stock = inventory.quantity
            elif inventory.batch_id is None and previous_stock == Decimal("0.0000"):
                inventory.batch_id = batch.id
                inventory.batch_number = effective_batch_number
            else:
                # Undo mutation on unrelated inventory row and maintain dedicated batch mirror row
                inventory.quantity = previous_stock
                previous_stock = batch.remaining_quantity - data.quantity
                new_stock = batch.remaining_quantity
                inventory = Inventory(
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    product_id=data.product_id,
                    batch_id=batch.id,
                    supplier_id=supplier.id if supplier else None,
                    quantity=batch.remaining_quantity,
                    min_stock_level=getattr(product, "min_stock_alert", None) or 5,
                    reorder_point=getattr(product, "min_stock_alert", None) or 5,
                    max_stock_level=max((getattr(product, "min_stock_alert", None) or 5) * 20, 100),
                    expiry_date=data.expiry_date or batch.expiry_date,
                )
                self.db.add(inventory)
                self.db.flush()

        if data.expiry_date:
            inventory.expiry_date = data.expiry_date

        if reference_id is not None or reference_type is not None:
            ref_id = reference_id
            ref_str = reference_type
        else:
            ref_id, ref_str = self._generate_movement_reference(tenant_id, "IN")

        movement = StockMovement(
            tenant_id=tenant_id,
            store_id=data.store_id,
            product_id=data.product_id,
            batch_id=batch.id if batch else None,
            movement_type=movement_type or StockMovementType.STOCK_IN.value,
            quantity=data.quantity,
            previous_stock=previous_stock,
            new_stock=new_stock,
            reference_id=ref_id,
            reference_type=ref_str,
            supplier_id=data.supplier_id if supplier else None,
            unit_cost=data.unit_cost,
            notes=data.notes,
        )

        if commit:
            try:
                self.db.add(movement)
                self.db.commit()
                self.db.refresh(movement)
            except Exception:
                self.db.rollback()
                raise
        else:
            self.db.add(movement)
            self.db.flush()

        movement.batch_number = data.batch_number
        movement.expiry_date = data.expiry_date
        movement.unit_cost = data.unit_cost

        cache_delete_pattern(f"inventory:{tenant_id}:*")

        return movement

    def stock_out(self, tenant_id: int, data: StockOutRequest, commit: bool = True) -> StockMovement:
        self._get_product(tenant_id, data.product_id)
        self._get_store(tenant_id, data.store_id)

        if data.quantity <= 0:
            raise AppException("quantity must be greater than 0")

        inv_rows = (
            self.db.query(Inventory)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == data.store_id,
                Inventory.product_id == data.product_id,
            )
            .order_by(Inventory.id.asc())
            .all()
        )

        if not inv_rows:
            raise NotFoundException(
                f"Inventory record for product with ID {data.product_id} in store with ID {data.store_id} not found"
            )

        total_available = sum((Decimal(str(r.quantity or 0)) for r in inv_rows), Decimal("0.0000"))
        if total_available < Decimal(str(data.quantity)):
            raise AppException(
                f"Insufficient stock. Available: {total_available}, requested: {data.quantity}"
            )

        previous_stock = total_available
        remaining_to_deduct = Decimal(str(data.quantity))
        primary_batch_id = None
        for inv_row in inv_rows:
            if remaining_to_deduct <= Decimal("0.0000"):
                break
            row_qty = Decimal(str(inv_row.quantity or 0))
            if row_qty <= Decimal("0.0000"):
                continue
            take = min(row_qty, remaining_to_deduct)
            inv_row.quantity = row_qty - take
            remaining_to_deduct -= take
            if inv_row.batch_id:
                primary_batch_id = primary_batch_id or inv_row.batch_id
                batch_obj = self.db.query(ProductBatch).filter(ProductBatch.id == inv_row.batch_id).first()
                if batch_obj:
                    batch_obj.remaining_quantity = max(Decimal("0.0000"), Decimal(str(batch_obj.remaining_quantity or 0)) - take)

        new_stock = total_available - Decimal(str(data.quantity))

        ref_id, ref_str = self._generate_movement_reference(tenant_id, "OUT")

        movement = StockMovement(
            tenant_id=tenant_id,
            store_id=data.store_id,
            product_id=data.product_id,
            batch_id=primary_batch_id,
            movement_type=StockMovementType.STOCK_OUT.value,
            quantity=data.quantity,
            previous_stock=previous_stock,
            new_stock=new_stock,
            reference_id=ref_id,
            reference_type=ref_str,
            notes=data.notes,
        )

        if commit:
            try:
                self.db.add(movement)
                self.db.commit()
                self.db.refresh(movement)
            except Exception:
                self.db.rollback()
                raise
        else:
            self.db.add(movement)
            self.db.flush()

        cache_delete_pattern(f"inventory:{tenant_id}:*")

        return movement

    def transfer_stock(self, tenant_id: int, data: StockTransferRequest) -> StockMovement:
        if data.from_store_id == data.to_store_id:
            raise AppException("from_store_id and to_store_id must be different")

        if data.quantity <= 0:
            raise AppException("quantity must be greater than 0")

        self._get_product(tenant_id, data.product_id)

        self._get_store(
            tenant_id, data.from_store_id, f"Source store with ID {data.from_store_id} not found"
        )
        self._get_store(
            tenant_id, data.to_store_id, f"Destination store with ID {data.to_store_id} not found"
        )

        from_inventory = (
            self.db.query(Inventory)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == data.from_store_id,
                Inventory.product_id == data.product_id,
            )
            .first()
        )

        if not from_inventory:
            raise NotFoundException(
                f"Source inventory not found for product with ID {data.product_id} in store with ID {data.from_store_id}"
            )

        if from_inventory.quantity < data.quantity:
            raise AppException(
                f"Insufficient stock in source store. Available: {from_inventory.quantity}, requested: {data.quantity}"
            )

        to_inventory = self._get_or_create_inventory(
            tenant_id,
            data.to_store_id,
            data.product_id,
        )

        previous_stock = from_inventory.quantity
        from_inventory.quantity -= data.quantity
        new_stock = from_inventory.quantity

        if from_inventory.batch_id:
            src_batch = self.db.query(ProductBatch).filter(ProductBatch.id == from_inventory.batch_id).first()
            if src_batch:
                src_batch.remaining_quantity = max(Decimal("0.0000"), src_batch.remaining_quantity - data.quantity)

        dest_previous_stock = to_inventory.quantity
        to_inventory.quantity += data.quantity

        if from_inventory.expiry_date and not to_inventory.expiry_date:
            to_inventory.expiry_date = from_inventory.expiry_date

        prod_obj = self._get_product(tenant_id, data.product_id)
        if getattr(prod_obj, "track_batch", False) or from_inventory.batch_id:
            sku_token = (getattr(prod_obj, "sku", None) or f"PRD{prod_obj.id}")[:20]
            dest_bn = (
                from_inventory.batch.batch_number
                if getattr(from_inventory, "batch", None)
                else f"TRF-{sku_token}-S{data.to_store_id}"
            )
            dest_batch = (
                self.db.query(ProductBatch)
                .filter(
                    ProductBatch.tenant_id == tenant_id,
                    ProductBatch.store_id == data.to_store_id,
                    ProductBatch.product_id == data.product_id,
                    ProductBatch.batch_number == dest_bn,
                )
                .first()
            )
            if not dest_batch:
                dest_batch = ProductBatch(
                    tenant_id=tenant_id,
                    store_id=data.to_store_id,
                    product_id=data.product_id,
                    batch_number=dest_bn,
                    expiry_date=to_inventory.expiry_date or getattr(prod_obj, "expiry_date", None),
                    unit_cost=getattr(prod_obj, "cost_price", None) or Decimal("0.00"),
                    quantity=data.quantity,
                    remaining_quantity=data.quantity,
                    is_active=True,
                )
                self.db.add(dest_batch)
                self.db.flush()
            else:
                dest_batch.quantity += data.quantity
                dest_batch.remaining_quantity += data.quantity
            if to_inventory.batch_id is None:
                to_inventory.batch_id = dest_batch.id

        ref_id, ref_str = self._generate_movement_reference(tenant_id, "TR")

        movement = StockMovement(
            tenant_id=tenant_id,
            store_id=data.from_store_id,
            product_id=data.product_id,
            batch_id=from_inventory.batch_id,
            movement_type=StockMovementType.TRANSFER.value,
            quantity=data.quantity,
            previous_stock=previous_stock,
            new_stock=new_stock,
            reference_id=ref_id,
            reference_type=ref_str,
            from_store_id=data.from_store_id,
            to_store_id=data.to_store_id,
            notes=data.notes,
        )
        dest_movement = StockMovement(
            tenant_id=tenant_id,
            store_id=data.to_store_id,
            product_id=data.product_id,
            movement_type=StockMovementType.TRANSFER.value,
            quantity=data.quantity,
            previous_stock=dest_previous_stock,
            new_stock=to_inventory.quantity,
            reference_id=ref_id,
            reference_type=ref_str,
            from_store_id=data.from_store_id,
            to_store_id=data.to_store_id,
            notes=data.notes,
        )

        try:
            self.db.add(movement)
            self.db.add(dest_movement)
            self.db.commit()
            self.db.refresh(movement)
        except Exception:
            self.db.rollback()
            raise

        cache_delete_pattern(f"inventory:{tenant_id}:*")

        return movement

    def get_low_stock(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ):
        if store_id is not None:
            self._get_store(
                tenant_id,
                store_id,
                f"Store with ID {store_id} not found",
            )

        threshold_expr = func.coalesce(
            func.nullif(Inventory.min_stock_level, 0),
            func.nullif(Inventory.reorder_point, 0),
            Product.min_stock_alert,
            5,
        )

        query = (
            self.db.query(Inventory)
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.quantity <= threshold_expr,
            )
        )

        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)

        inventories = query.all()

        if not inventories:
            return {
                "success": True,
                "message": "No low-stock items found",
                "count": 0,
                "data": [],
            }

        return {
            "success": True,
            "message": "Low-stock items fetched successfully",
            "count": len(inventories),
            "data": inventories,
        }

    def _resolve_po_supplier_map(self, tenant_id: int, product_ids: set[int]) -> dict[tuple[Optional[int], int], tuple[int, str]]:
        """Build a lookup map of (store_id, product_id) and (None, product_id) -> (supplier_id, supplier_name)
        from non-cancelled Purchase Orders for inventory rows without a direct supplier_id."""
        if not product_ids:
            return {}
        rows = (
            self.db.query(PurchaseOrder.store_id, PurchaseOrderItem.product_id, Supplier.id, Supplier.name)
            .join(PurchaseOrderItem, PurchaseOrderItem.po_id == PurchaseOrder.id)
            .join(Supplier, Supplier.id == PurchaseOrder.supplier_id)
            .filter(
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrderItem.product_id.in_(product_ids),
                PurchaseOrder.status != "cancelled",
            )
            .order_by(PurchaseOrder.id.desc())
            .all()
        )
        mapping: dict[tuple[Optional[int], int], tuple[int, str]] = {}
        for po_store_id, prod_id, sup_id, sup_name in rows:
            if (po_store_id, prod_id) not in mapping:
                mapping[(po_store_id, prod_id)] = (sup_id, sup_name)
            if (None, prod_id) not in mapping:
                mapping[(None, prod_id)] = (sup_id, sup_name)
        return mapping

    def list_inventory(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        product_id: Optional[int] = None,
        category_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        search: Optional[str] = None,
        low_stock_only: bool = False,
        stock_status: Optional[str] = None,
        group_by_status: bool = False,
    ):
        if store_id is not None:
            self._get_store(
                tenant_id,
                store_id,
                f"Store with ID {store_id} not found",
            )

        if supplier_id is not None:
            supplier_obj = (
                self.db.query(Supplier)
                .filter(
                    Supplier.id == supplier_id,
                    Supplier.tenant_id == tenant_id,
                )
                .first()
            )
            if not supplier_obj:
                raise NotFoundException(f"Supplier with ID {supplier_id} not found")

        if search is not None:
            search_clean = search.strip()
            if not search_clean:
                raise AppException("Search query cannot be empty or whitespace", status_code=422)
            search = search_clean

        if stock_status is not None:
            stock_status = stock_status.strip().lower()
            if stock_status not in ("in_stock", "low_stock", "out_of_stock"):
                raise AppException(
                    "stock_status must be one of: in_stock, low_stock, out_of_stock",
                    status_code=422,
                )

        query = (
            self.db.query(Inventory)
            .options(
                joinedload(Inventory.product),
                joinedload(Inventory.store),
                joinedload(Inventory.supplier),
            )
            .filter(Inventory.tenant_id == tenant_id)
        )

        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)

        if product_id is not None:
            query = query.filter(Inventory.product_id == product_id)

        product_joined = False
        if category_id is not None or search:
            query = query.join(Product, Inventory.product_id == Product.id)
            product_joined = True
            if category_id is not None:
                query = query.filter(Product.category_id == category_id)
            if search:
                s = f"%{search}%"
                query = query.filter(
                    Product.name.ilike(s) | Product.sku.ilike(s)
                )

        if low_stock_only:
            if not product_joined:
                query = query.join(Product, Inventory.product_id == Product.id)
            threshold_expr = func.coalesce(
                func.nullif(Inventory.min_stock_level, 0),
                func.nullif(Inventory.reorder_point, 0),
                Product.min_stock_alert,
                5,
            )
            query = query.filter(Inventory.quantity <= threshold_expr)

        items = query.all()
        if not items:
            if group_by_status:
                return {
                    "success": True,
                    "message": "No inventory found",
                    "summary": {
                        "total_items": 0,
                        "in_stock_count": 0,
                        "low_stock_count": 0,
                        "out_of_stock_count": 0,
                    },
                    "in_stock": [],
                    "low_stock": [],
                    "out_of_stock": [],
                }
            return {
                "success": True,
                "message": "No inventory found",
                "data": [],
            }

        missing_supplier_product_ids = {
            item.product_id for item in items if item.supplier_id is None
        }
        po_supplier_map = self._resolve_po_supplier_map(tenant_id, missing_supplier_product_ids)

        results: list[InventoryResponse] = []
        for item in items:
            resp = InventoryResponse.model_validate(item)
            if resp.supplier_id is None:
                fallback = po_supplier_map.get((item.store_id, item.product_id)) or po_supplier_map.get((None, item.product_id))
                if fallback:
                    resp.supplier_id, resp.supplier_name = fallback
            if supplier_id is not None and resp.supplier_id != supplier_id:
                continue
            if stock_status is not None and resp.stock_status != stock_status:
                continue
            results.append(resp)

        if group_by_status:
            in_stock_list = [r for r in results if r.stock_status == "in_stock"]
            low_stock_list = [r for r in results if r.stock_status == "low_stock"]
            out_of_stock_list = [r for r in results if r.stock_status == "out_of_stock"]
            return {
                "success": True,
                "message": "Inventory retrieved successfully" if results else "No inventory found",
                "summary": {
                    "total_items": len(results),
                    "in_stock_count": len(in_stock_list),
                    "low_stock_count": len(low_stock_list),
                    "out_of_stock_count": len(out_of_stock_list),
                },
                "in_stock": in_stock_list,
                "low_stock": low_stock_list,
                "out_of_stock": out_of_stock_list,
            }

        if not results:
            return {
                "success": True,
                "message": "No inventory found",
                "data": [],
            }
        return results

    def get_inventory_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict[str, int]:
        """Return inventory stock health counts in one query."""
        threshold_expr = func.coalesce(
            func.nullif(Inventory.min_stock_level, 0),
            func.nullif(Inventory.reorder_point, 0),
            Product.min_stock_alert,
            5,
        )
        query = (
            self.db.query(
                func.count(Inventory.id).label("total"),
                func.count(case((Inventory.quantity <= 0, 1))).label("out_of_stock"),
                func.count(case(((Inventory.quantity > 0) & (Inventory.quantity <= threshold_expr), 1))).label("low_stock"),
                func.count(case((Inventory.quantity > threshold_expr, 1))).label("in_stock"),
            )
            .join(Product, Inventory.product_id == Product.id)
            .filter(Inventory.tenant_id == tenant_id)
        )
        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)
        row = query.one()
        return {
            "total": int(row.total or 0),
            "in_stock": int(row.in_stock or 0),
            "low_stock": int(row.low_stock or 0),
            "out_of_stock": int(row.out_of_stock or 0),
        }

    def list_inventory_with_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        product_id: Optional[int] = None,
        category_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        search: Optional[str] = None,
        low_stock_only: bool = False,
        stock_status: Optional[str] = None,
        group_by_status: bool = False,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> dict:
        from app.utils.pagination import paginate_query, compute_total_pages
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")

        if supplier_id is not None:
            supplier_obj = (
                self.db.query(Supplier)
                .filter(Supplier.id == supplier_id, Supplier.tenant_id == tenant_id)
                .first()
            )
            if not supplier_obj:
                raise NotFoundException(f"Supplier with ID {supplier_id} not found")

        if search is not None:
            search_clean = search.strip()
            if not search_clean:
                raise AppException("Search query cannot be empty or whitespace", status_code=422)
            search = search_clean

        if stock_status is not None:
            stock_status = stock_status.strip().lower()
            if stock_status not in ("in_stock", "low_stock", "out_of_stock"):
                raise AppException(
                    "stock_status must be one of: in_stock, low_stock, out_of_stock",
                    status_code=422,
                )

        query = (
            self.db.query(Inventory)
            .options(
                joinedload(Inventory.product),
                joinedload(Inventory.store),
                joinedload(Inventory.supplier),
            )
            .filter(Inventory.tenant_id == tenant_id)
        )
        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)
        if product_id is not None:
            query = query.filter(Inventory.product_id == product_id)

        product_joined = False
        if category_id is not None or search:
            query = query.join(Product, Inventory.product_id == Product.id)
            product_joined = True
            if category_id is not None:
                query = query.filter(Product.category_id == category_id)
            if search:
                s = f"%{search}%"
                query = query.filter(Product.name.ilike(s) | Product.sku.ilike(s))

        if low_stock_only or stock_status is not None:
            if not product_joined:
                query = query.join(Product, Inventory.product_id == Product.id)
            threshold_expr = func.coalesce(
                func.nullif(Inventory.min_stock_level, 0),
                func.nullif(Inventory.reorder_point, 0),
                Product.min_stock_alert,
                5,
            )
            if low_stock_only:
                query = query.filter(Inventory.quantity <= threshold_expr)
            if stock_status == "out_of_stock":
                query = query.filter(Inventory.quantity <= 0)
            elif stock_status == "low_stock":
                query = query.filter((Inventory.quantity > 0) & (Inventory.quantity <= threshold_expr))
            elif stock_status == "in_stock":
                query = query.filter(Inventory.quantity > threshold_expr)

        # Resolve supplier fallback across matching rows when filtering by supplier_id, else paginate first
        if supplier_id is not None or group_by_status:
            raw_items = query.all()
            missing_pids = {item.product_id for item in raw_items if item.supplier_id is None}
            po_supplier_map = self._resolve_po_supplier_map(tenant_id, missing_pids)
            all_resps: list[InventoryResponse] = []
            for item in raw_items:
                resp = InventoryResponse.model_validate(item)
                if resp.supplier_id is None:
                    fallback = po_supplier_map.get((item.store_id, item.product_id)) or po_supplier_map.get((None, item.product_id))
                    if fallback:
                        resp.supplier_id, resp.supplier_name = fallback
                if supplier_id is not None and resp.supplier_id != supplier_id:
                    continue
                all_resps.append(resp)

            if group_by_status:
                in_stock_list = [r for r in all_resps if r.stock_status == "in_stock"]
                low_stock_list = [r for r in all_resps if r.stock_status == "low_stock"]
                out_of_stock_list = [r for r in all_resps if r.stock_status == "out_of_stock"]
                return {
                    "success": True,
                    "message": "Inventory retrieved successfully" if all_resps else "No inventory found",
                    "summary": {
                        "total_items": len(all_resps),
                        "in_stock_count": len(in_stock_list),
                        "low_stock_count": len(low_stock_list),
                        "out_of_stock_count": len(out_of_stock_list),
                    },
                    "in_stock": in_stock_list,
                    "low_stock": low_stock_list,
                    "out_of_stock": out_of_stock_list,
                }

            total = len(all_resps)
            eff_page = page or 1
            eff_size = page_size or (total if total > 0 else 20)
            start = (eff_page - 1) * eff_size
            paged_resps = all_resps[start:start + eff_size] if page is not None or page_size is not None else all_resps
            counts = self.get_inventory_counts(tenant_id, store_id=store_id)
            return {
                "success": True,
                "message": "Inventory retrieved successfully" if paged_resps else "No inventory found",
                "items": paged_resps,
                "total": total,
                "page": eff_page,
                "page_size": eff_size,
                "total_pages": compute_total_pages(total, eff_size),
                "counts": counts,
            }

        raw_items, total, eff_page, eff_size, total_pages = paginate_query(
            query, page=page, page_size=page_size
        )
        missing_pids = {item.product_id for item in raw_items if item.supplier_id is None}
        po_supplier_map = self._resolve_po_supplier_map(tenant_id, missing_pids)
        resps: list[InventoryResponse] = []
        for item in raw_items:
            resp = InventoryResponse.model_validate(item)
            if resp.supplier_id is None:
                fallback = po_supplier_map.get((item.store_id, item.product_id)) or po_supplier_map.get((None, item.product_id))
                if fallback:
                    resp.supplier_id, resp.supplier_name = fallback
            resps.append(resp)

        counts = self.get_inventory_counts(tenant_id, store_id=store_id)
        return {
            "success": True,
            "message": "Inventory retrieved successfully" if resps else "No inventory found",
            "items": resps,
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": counts,
        }

    def get_inventory_by_product(
        self,
        tenant_id: int,
        product_id: int,
        store_id: Optional[int] = None,
    ):
        product = self._get_product(tenant_id, product_id)

        query = self.db.query(Inventory).filter(
            Inventory.tenant_id == tenant_id,
            Inventory.product_id == product_id,
        )
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")
            query = query.filter(Inventory.store_id == store_id)

        inventory = query.first()

        if not inventory:
            raise NotFoundException(
                f"Inventory record for product with ID {product_id} not found"
            )

        updated = False
        default_min = getattr(product, "min_stock_alert", None) or 5
        if not inventory.min_stock_level:
            inventory.min_stock_level = default_min
            updated = True
        if not inventory.reorder_point:
            inventory.reorder_point = default_min
            updated = True
        if not inventory.max_stock_level:
            inventory.max_stock_level = max(default_min * 20, 100)
            updated = True

        if updated:
            try:
                self.db.commit()
                self.db.refresh(inventory)
            except Exception:
                self.db.rollback()

        return inventory

    def get_sellable_stock(
        self,
        tenant_id: int,
        store_id: int,
        product_id: int,
        variant_id: Optional[int] = None,
    ) -> Decimal:
        """
        Return the exact sellable stock quantity for (tenant_id, store_id, product_id[, variant_id])
        that both POS / Inventory displays and Order / Invoice confirmation permit.
        Combines active non-expired ProductBatch rows with any non-expired unbatched Inventory rows.
        """
        product = (
            self.db.query(Product)
            .filter(Product.id == product_id, Product.tenant_id == tenant_id)
            .first()
        )
        if not product or (hasattr(product, "is_active") and not product.is_active):
            return Decimal("0.0000")

        today = date.today()
        if getattr(product, "expiry_date", None) and product.expiry_date < today:
            return Decimal("0.0000")

        # 1. Active non-expired batch stock matching strict variant isolation
        batch_query = self.db.query(
            func.coalesce(func.sum(ProductBatch.remaining_quantity), Decimal("0.0000"))
        ).filter(
            ProductBatch.tenant_id == tenant_id,
            ProductBatch.store_id == store_id,
            ProductBatch.product_id == product_id,
            ProductBatch.is_active.is_(True),
            ProductBatch.remaining_quantity > 0,
            or_(ProductBatch.expiry_date.is_(None), ProductBatch.expiry_date >= today),
        )
        if variant_id is not None:
            batch_query = batch_query.filter(ProductBatch.variant_id == variant_id)
        else:
            batch_query = batch_query.filter(ProductBatch.variant_id.is_(None))

        batch_avail = Decimal(str(batch_query.scalar() or Decimal("0.0000")))

        # Variant-specific requests must not borrow unbatched product-level Inventory
        if variant_id is not None:
            return batch_avail

        # 2. Unbatched non-expired Inventory rows (batch_id IS NULL)
        unbatched_avail = Decimal(
            str(
                self.db.query(
                    func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000"))
                )
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store_id,
                    Inventory.product_id == product_id,
                    Inventory.batch_id.is_(None),
                    Inventory.quantity > 0,
                    or_(Inventory.expiry_date.is_(None), Inventory.expiry_date >= today),
                )
                .scalar()
                or Decimal("0.0000")
            )
        )

        # 3. For batched Inventory rows that lack a valid batch link or non-batch products:
        total = batch_avail + unbatched_avail
        if not getattr(product, "track_batch", False) and batch_avail == Decimal("0.0000"):
            raw_sum = Decimal(
                str(
                    self.db.query(
                        func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000"))
                    )
                    .filter(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == store_id,
                        Inventory.product_id == product_id,
                        Inventory.quantity > 0,
                    )
                    .scalar()
                    or Decimal("0.0000")
                )
            )
            return max(total, raw_sum)

        return total

    def reconcile_unbatched_inventory_for_sale(
        self,
        tenant_id: int,
        store_id: int,
        product_id: int,
    ) -> list[ProductBatch]:
        """
        Materialize any non-expired unbatched Inventory rows (batch_id IS NULL, quantity > 0)
        into active ProductBatch records so batch allocation on Order/Invoice confirmation
        honors all valid stock visible in GET /inventory without drift.
        """
        product = (
            self.db.query(Product)
            .filter(Product.id == product_id, Product.tenant_id == tenant_id)
            .first()
        )
        if not product:
            return []

        today = date.today()
        unbatched_rows = (
            self.db.query(Inventory)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == store_id,
                Inventory.product_id == product_id,
                Inventory.batch_id.is_(None),
                Inventory.quantity > 0,
                or_(Inventory.expiry_date.is_(None), Inventory.expiry_date >= today),
            )
            .order_by(Inventory.id.asc())
            .all()
        )
        if not unbatched_rows:
            return []

        created_batches: list[ProductBatch] = []
        sku_token = (getattr(product, "sku", None) or f"PRD{product.id}")[:20]

        for inv in unbatched_rows:
            qty = Decimal(str(inv.quantity or Decimal("0.0000")))
            if qty <= Decimal("0.0000"):
                continue

            base_bn = (getattr(product, "batch_number", None) or "").strip() or f"AUTO-{sku_token}-S{store_id}"
            candidate_bn = base_bn
            existing_bn = (
                self.db.query(ProductBatch)
                .filter(
                    ProductBatch.tenant_id == tenant_id,
                    ProductBatch.store_id == store_id,
                    ProductBatch.product_id == product_id,
                    ProductBatch.batch_number == candidate_bn,
                )
                .first()
            )
            eff_expiry = inv.expiry_date or getattr(product, "expiry_date", None)
            if existing_bn and (existing_bn.variant_id is not None or not existing_bn.is_active):
                candidate_bn = f"AUTO-{sku_token}-I{inv.id}"
                existing_bn = None

            if existing_bn:
                existing_bn.quantity += qty
                existing_bn.remaining_quantity += qty
                if eff_expiry and not existing_bn.expiry_date:
                    existing_bn.expiry_date = eff_expiry
                batch = existing_bn
            else:
                batch = ProductBatch(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    product_id=product_id,
                    variant_id=None,
                    batch_number=candidate_bn,
                    expiry_date=eff_expiry,
                    unit_cost=getattr(product, "cost_price", None) or Decimal("0.00"),
                    quantity=qty,
                    remaining_quantity=qty,
                    is_active=True,
                )
                self.db.add(batch)
                self.db.flush()

            inv.batch_id = batch.id
            created_batches.append(batch)

        self.db.flush()
        return created_batches

    def inventory_valuation(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ):
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")

        query = (
            self.db.query(Inventory)
            .join(Product, Inventory.product_id == Product.id)
            .filter(Inventory.tenant_id == tenant_id)
        )
        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)

        inventories = query.all()

        total_value = Decimal("0.00")

        for inventory in inventories:
            unit_val = (
                inventory.product.cost_price
                if inventory.product.cost_price > Decimal("0.00")
                else (
                    inventory.product.mrp
                    if inventory.product.mrp > Decimal("0.00")
                    else inventory.product.selling_price
                )
            )
            total_value += inventory.quantity * unit_val

        return {"total_inventory_value": total_value}

    def expiry_inventory(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ):
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")
        query = self.db.query(Inventory).filter(Inventory.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)
        inventories = query.all()
        today = date.today()
        def _is_expired(inv):
            exp = inv.expiry_date
            if isinstance(exp, str):
                try:
                    exp = date.fromisoformat(exp)
                except (ValueError, TypeError):
                    return False
            return exp is not None and exp < today

        expired = [
            inv
            for inv in inventories
            if _is_expired(inv)
        ]
        if not expired:
            return {
                "success": True,
                "message": "No expired inventory found",
                "data": [],
            }
        return expired

    def list_movements(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        product_id: Optional[int] = None,
        movement_type: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ):
        if store_id is not None:
            self._get_store(
                tenant_id,
                store_id,
                f"Store with ID {store_id} not found",
            )

        query = self.db.query(StockMovement).filter(StockMovement.tenant_id == tenant_id)

        if store_id is not None:
            query = query.filter(StockMovement.store_id == store_id)

        if product_id is not None:
            self._get_product(tenant_id, product_id)
            query = query.filter(StockMovement.product_id == product_id)

        if movement_type:
            query = query.filter(func.lower(StockMovement.movement_type) == movement_type.lower().strip())

        query = query.order_by(StockMovement.created_at.desc())

        if page is not None and page_size is not None:
            offset = (page - 1) * page_size
            movements = query.offset(offset).limit(page_size).all()
        else:
            movements = query.limit(100).all()

        if not movements:
            return {
                "success": True,
                "message": "No inventory movements found",
                "data": [],
            }
        return movements

    def adjust_inventory(
        self,
        tenant_id: int,
        data: InventoryAdjustmentRequest,
    ):
        self._get_product(tenant_id, data.product_id)
        self._get_store(tenant_id, data.store_id)

        if data.quantity <= 0:
            raise AppException("quantity must be greater than 0")

        inventory = self._get_or_create_inventory(
            tenant_id,
            data.store_id,
            data.product_id,
        )

        previous_stock = inventory.quantity

        prod_obj = self._get_product(tenant_id, data.product_id)
        if data.adjustment_type == "increase":
            inventory.quantity += data.quantity
            new_stock = inventory.quantity
            if inventory.batch_id:
                b = self.db.query(ProductBatch).filter(ProductBatch.id == inventory.batch_id).first()
                if b:
                    b.quantity += data.quantity
                    b.remaining_quantity += data.quantity
            elif getattr(prod_obj, "track_batch", False):
                sku_token = (getattr(prod_obj, "sku", None) or f"PRD{prod_obj.id}")[:20]
                adj_bn = f"ADJ-{sku_token}-S{data.store_id}"
                b = (
                    self.db.query(ProductBatch)
                    .filter(
                        ProductBatch.tenant_id == tenant_id,
                        ProductBatch.store_id == data.store_id,
                        ProductBatch.product_id == data.product_id,
                        ProductBatch.batch_number == adj_bn,
                    )
                    .first()
                )
                if not b:
                    b = ProductBatch(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product_id=data.product_id,
                        batch_number=adj_bn,
                        expiry_date=inventory.expiry_date or getattr(prod_obj, "expiry_date", None),
                        unit_cost=getattr(prod_obj, "cost_price", None) or Decimal("0.00"),
                        quantity=inventory.quantity,
                        remaining_quantity=inventory.quantity,
                        is_active=True,
                    )
                    self.db.add(b)
                    self.db.flush()
                else:
                    b.quantity += data.quantity
                    b.remaining_quantity += data.quantity
                inventory.batch_id = b.id
        elif data.adjustment_type == "decrease":
            if inventory.quantity < data.quantity:
                raise AppException(
                    f"Insufficient stock for adjustment decrease. Available: {inventory.quantity}, requested: {data.quantity}"
                )
            inventory.quantity -= data.quantity
            new_stock = inventory.quantity
            if inventory.batch_id:
                b = self.db.query(ProductBatch).filter(ProductBatch.id == inventory.batch_id).first()
                if b:
                    b.remaining_quantity = max(Decimal("0.0000"), b.remaining_quantity - data.quantity)
        else:
            raise AppException("Adjustment type must be increase or decrease")

        ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")

        movement = StockMovement(
            tenant_id=tenant_id,
            store_id=data.store_id,
            product_id=data.product_id,
            movement_type=StockMovementType.ADJUSTMENT.value,
            quantity=data.quantity,
            previous_stock=previous_stock,
            new_stock=new_stock,
            reference_id=ref_id,
            reference_type=ref_str,
            notes=data.reason,
        )

        try:
            self.db.add(movement)
            self.db.commit()
            self.db.refresh(movement)
        except Exception:
            self.db.rollback()
            raise

        cache_delete_pattern(f"inventory:{tenant_id}:*")

        return movement

    def get_dashboard(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ):
        from sqlalchemy import or_

        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")

        today = date.today()
        active_non_expired_product_filter = (
            (Product.tenant_id == tenant_id)
            & Product.is_active.is_(True)
            & or_(Product.expiry_date.is_(None), Product.expiry_date >= today)
        )

        inv_query = (
            self.db.query(Inventory)
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
            )
        )
        if store_id is not None:
            inv_query = inv_query.filter(Inventory.store_id == store_id)

        inventories = inv_query.all()

        prod_query = (
            self.db.query(func.count(distinct(Inventory.product_id)))
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                active_non_expired_product_filter,
            )
        )
        if store_id is not None:
            prod_query = prod_query.filter(Inventory.store_id == store_id)
        total_products = int(prod_query.scalar() or 0)

        total_catalog_products = int(
            self.db.query(func.count(Product.id))
            .filter(active_non_expired_product_filter)
            .scalar()
            or 0
        )

        stock_query = (
            self.db.query(func.coalesce(func.sum(Inventory.quantity), 0))
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                active_non_expired_product_filter,
            )
        )
        if store_id is not None:
            stock_query = stock_query.filter(Inventory.store_id == store_id)
        total_stock = int(stock_query.scalar() or 0)

        low_stock_threshold_expr = func.coalesce(
            func.nullif(Inventory.min_stock_level, 0),
            func.nullif(Inventory.reorder_point, 0),
            Product.min_stock_alert,
            5,
        )
        low_stock_query = (
            self.db.query(func.count(distinct(Inventory.product_id)))
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                active_non_expired_product_filter,
                Inventory.quantity <= low_stock_threshold_expr,
            )
        )
        if store_id is not None:
            low_stock_query = low_stock_query.filter(Inventory.store_id == store_id)
        low_stock = int(low_stock_query.scalar() or 0)

        inventory_value = Decimal("0.00")
        expired_product_ids: set[int] = set()

        for inv in inventories:
            prod_exp = getattr(inv.product, "expiry_date", None)
            if isinstance(prod_exp, str):
                try:
                    prod_exp = date.fromisoformat(prod_exp)
                except (ValueError, TypeError):
                    prod_exp = None

            exp_date = inv.expiry_date
            if isinstance(exp_date, str):
                try:
                    exp_date = date.fromisoformat(exp_date)
                except (ValueError, TypeError):
                    exp_date = None

            is_expired = (exp_date is not None and exp_date < today) or (
                prod_exp is not None and prod_exp < today
            )
            if is_expired:
                expired_product_ids.add(inv.product_id)
                continue

            unit_val = (
                inv.product.cost_price
                if inv.product.cost_price > Decimal("0.00")
                else (
                    inv.product.mrp
                    if inv.product.mrp > Decimal("0.00")
                    else inv.product.selling_price
                )
            )
            inventory_value += inv.quantity * unit_val

        expired_products = len(expired_product_ids)

        transfer_query = (
            self.db.query(func.count(StoreTransfer.id))
            .join(Store, StoreTransfer.source_store_id == Store.id)
            .filter(
                Store.tenant_id == tenant_id,
                StoreTransfer.status.in_(["pending", "Pending", "draft", "Draft"]),
            )
        )
        if store_id is not None:
            transfer_query = transfer_query.filter(
                (StoreTransfer.source_store_id == store_id) | (StoreTransfer.destination_store_id == store_id)
            )
        pending_transfers = transfer_query.scalar() or 0

        po_query = (
            self.db.query(func.count(PurchaseOrder.id))
            .filter(
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.status.in_(["pending", "draft", "ordered"]),
            )
        )
        if store_id is not None:
            po_query = po_query.filter(PurchaseOrder.store_id == store_id)
        pending_purchase_orders = po_query.scalar() or 0

        return {
            "total_products": total_products,
            "total_catalog_products": total_catalog_products,
            "total_stock": total_stock,
            "total_stock_value": inventory_value,
            "low_stock_items": low_stock,
            "expired_products": expired_products,
            "pending_transfers": pending_transfers,
            "pending_purchase_orders": pending_purchase_orders,
        }

    def get_near_expiry_inventory(
        self,
        tenant_id: int,
        days: int = 30,
        store_id: Optional[int] = None,
    ) -> dict:
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")

        today = date.today()
        target_date = today + timedelta(days=days)

        query = (
            self.db.query(Inventory)
            .join(Product, Inventory.product_id == Product.id)
            .join(Store, Inventory.store_id == Store.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.expiry_date.isnot(None),
                Inventory.expiry_date >= today,
                Inventory.expiry_date <= target_date,
                Inventory.quantity > 0,
            )
        )
        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)

        query = query.order_by(Inventory.expiry_date.asc())
        items = query.all()

        data = []
        for inv in items:
            exp = inv.expiry_date
            if isinstance(exp, str):
                try:
                    exp = date.fromisoformat(exp)
                except (ValueError, TypeError):
                    continue
            days_left = (exp - today).days if exp else 0
            data.append({
                "inventory_id": inv.id,
                "store_id": inv.store_id,
                "store_name": inv.store.name if inv.store else None,
                "product_id": inv.product_id,
                "product_name": inv.product.name if inv.product else None,
                "product_sku": inv.product.sku if inv.product else None,
                "batch_number": inv.batch_number,
                "expiry_date": exp,
                "days_until_expiry": days_left,
                "quantity": int(inv.quantity),
                "min_stock_level": inv.min_stock_level,
            })

        return {
            "success": True,
            "message": (
                "Near-expiry inventory retrieved successfully"
                if data
                else "No near-expiry inventory found"
            ),
            "count": len(data),
            "threshold_days": days,
            "data": data,
        }

    def get_product_availability_across_stores(
        self,
        tenant_id: int,
        product_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        product = self._get_product(tenant_id, product_id)
        if store_id is not None:
            from app.services.product_service import ProductService

            ProductService(self.db)._enforce_store_product_access(
                tenant_id,
                product_id,
                store_id=store_id,
                user=user,
                cross_store_msg="Access denied: cannot view other stores' availability",
                not_found_msg=f"Inventory record for product with ID {product_id} not found",
            )

        store_query = self.db.query(Store).filter(
            Store.tenant_id == tenant_id,
            Store.is_active.is_(True),
        )
        if store_id is not None:
            store_query = store_query.filter(Store.id == store_id)
        stores = store_query.order_by(Store.name.asc()).all()

        inv_query = self.db.query(Inventory).filter(
            Inventory.tenant_id == tenant_id,
            Inventory.product_id == product_id,
        )
        if store_id is not None:
            inv_query = inv_query.filter(Inventory.store_id == store_id)
        inventories = inv_query.all()
        inv_map = {inv.store_id: inv for inv in inventories}

        store_positions = []
        total_stock = 0

        for st in stores:
            inv = inv_map.get(st.id)
            qty = int(inv.quantity) if inv else 0
            min_stock = inv.min_stock_level if inv else 0
            max_stock = inv.max_stock_level if inv else 0
            reorder = inv.reorder_point if inv else 0
            is_low = (qty <= min_stock) if min_stock > 0 else False
            total_stock += qty

            store_positions.append({
                "store_id": st.id,
                "store_name": st.name,
                "store_code": getattr(st, "code", None),
                "quantity": qty,
                "min_stock_level": min_stock,
                "max_stock_level": max_stock,
                "reorder_point": reorder,
                "is_low_stock": is_low,
            })

        return {
            "success": True,
            "message": "Product stock availability across stores retrieved successfully",
            "product_id": product.id,
            "product_name": product.name,
            "product_sku": product.sku,
            "total_stock": total_stock,
            "stores_count": len(stores),
            "data": store_positions,
        }

    def get_valuation_breakdown(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict:
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")

        query = (
            self.db.query(Inventory)
            .join(Product, Inventory.product_id == Product.id)
            .join(Store, Inventory.store_id == Store.id)
            .filter(Inventory.tenant_id == tenant_id)
        )
        if store_id is not None:
            query = query.filter(Inventory.store_id == store_id)

        inventories = query.all()

        total_items = len(inventories)
        total_quantity = 0
        total_cost_val = Decimal("0.00")
        total_retail_val = Decimal("0.00")

        store_stats = {}
        cat_stats = {}

        categories = {c.id: c.name for c in self.db.query(Category).filter(Category.tenant_id == tenant_id).all()}

        for inv in inventories:
            prod = inv.product
            qty = int(inv.quantity)
            total_quantity += qty

            cost = prod.cost_price if prod.cost_price and prod.cost_price > Decimal("0.00") else Decimal("0.00")
            retail = prod.mrp if prod.mrp and prod.mrp > Decimal("0.00") else (prod.selling_price if prod.selling_price and prod.selling_price > Decimal("0.00") else cost)

            item_cost = qty * cost
            item_retail = qty * retail

            total_cost_val += item_cost
            total_retail_val += item_retail

            # Store stats
            s_id = inv.store_id
            s_name = inv.store.name
            if s_id not in store_stats:
                store_stats[s_id] = {
                    "store_id": s_id,
                    "store_name": s_name,
                    "item_count": 0,
                    "total_quantity": 0,
                    "total_cost_value": Decimal("0.00"),
                    "total_retail_value": Decimal("0.00"),
                }
            store_stats[s_id]["item_count"] += 1
            store_stats[s_id]["total_quantity"] += qty
            store_stats[s_id]["total_cost_value"] += item_cost
            store_stats[s_id]["total_retail_value"] += item_retail

            # Category stats
            c_id = prod.category_id
            c_name = categories.get(c_id, "Uncategorized") if c_id else "Uncategorized"
            if c_id not in cat_stats:
                cat_stats[c_id] = {
                    "category_id": c_id,
                    "category_name": c_name,
                    "item_count": 0,
                    "total_quantity": 0,
                    "total_cost_value": Decimal("0.00"),
                    "total_retail_value": Decimal("0.00"),
                }
            cat_stats[c_id]["item_count"] += 1
            cat_stats[c_id]["total_quantity"] += qty
            cat_stats[c_id]["total_cost_value"] += item_cost
            cat_stats[c_id]["total_retail_value"] += item_retail

        potential_profit = total_retail_val - total_cost_val
        margin_pct = float(round((potential_profit / total_retail_val) * 100, 2)) if total_retail_val > 0 else 0.0

        stores_breakdown = []
        for s in store_stats.values():
            profit = s["total_retail_value"] - s["total_cost_value"]
            margin = float(round((profit / s["total_retail_value"]) * 100, 2)) if s["total_retail_value"] > 0 else 0.0
            stores_breakdown.append({
                **s,
                "potential_gross_profit": profit,
                "potential_margin_percentage": margin,
            })

        categories_breakdown = list(cat_stats.values())

        return {
            "success": True,
            "message": "Inventory valuation breakdown retrieved successfully",
            "summary": {
                "total_items": total_items,
                "total_quantity": total_quantity,
                "total_cost_value": total_cost_val,
                "total_retail_value": total_retail_val,
                "potential_gross_profit": potential_profit,
                "potential_margin_percentage": margin_pct,
            },
            "stores_breakdown": stores_breakdown,
            "categories_breakdown": categories_breakdown,
        }

    def bulk_adjust_inventory(
        self,
        tenant_id: int,
        data: BulkInventoryAdjustmentRequest,
    ) -> dict:
        store = self._get_store(tenant_id, data.store_id)

        processed_items = []
        adjusted_count = 0
        unchanged_count = 0
        net_quantity_change = 0

        for item in data.items:
            product = self._get_product(tenant_id, item.product_id)
            inventory = self._get_or_create_inventory(tenant_id, data.store_id, item.product_id)

            prev_stock = int(inventory.quantity)
            counted = item.counted_quantity
            if counted < 0:
                raise AppException("Counted quantity cannot be negative")
            if counted > 10000:
                raise AppException("Counted quantity cannot exceed 10,000 (extremely high stock quantity)")
            diff = counted - prev_stock

            if diff == 0:
                unchanged_count += 1
                processed_items.append({
                    "product_id": product.id,
                    "product_name": product.name,
                    "product_sku": product.sku,
                    "previous_stock": prev_stock,
                    "counted_stock": counted,
                    "difference": 0,
                    "movement_type": None,
                    "movement_reference": None,
                })
                continue

            adjusted_count += 1
            net_quantity_change += diff
            inventory.quantity = Decimal(str(counted))

            ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
            m_type = "increase" if diff > 0 else "decrease"
            reason_str = item.reason or f"Bulk stocktaking adjustment ({m_type})"
            if data.audit_reference:
                reason_str = f"[{data.audit_reference}] {reason_str}"

            movement = StockMovement(
                tenant_id=tenant_id,
                store_id=data.store_id,
                product_id=product.id,
                movement_type=StockMovementType.ADJUSTMENT.value,
                quantity=abs(diff),
                previous_stock=prev_stock,
                new_stock=counted,
                reference_id=ref_id,
                reference_type=ref_str,
                notes=reason_str[:255],
            )
            self.db.add(movement)

            processed_items.append({
                "product_id": product.id,
                "product_name": product.name,
                "product_sku": product.sku,
                "previous_stock": prev_stock,
                "counted_stock": counted,
                "difference": diff,
                "movement_type": m_type,
                "movement_reference": ref_str,
            })

        try:
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        cache_delete_pattern(f"inventory:{tenant_id}:*")

        return {
            "success": True,
            "message": "Bulk inventory adjustment completed successfully",
            "store_id": store.id,
            "store_name": store.name,
            "total_items_processed": len(data.items),
            "adjusted_items_count": adjusted_count,
            "unchanged_items_count": unchanged_count,
            "net_quantity_change": net_quantity_change,
            "audit_reference": data.audit_reference,
            "adjustments": processed_items,
        }

