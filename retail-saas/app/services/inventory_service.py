from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from typing import Any, Optional

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import case, distinct, func, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.core.logger import logger
from app.models.category import Category
from app.models.document_sequence import DocumentSequence
from app.models.inventory import Inventory, InventoryIdempotencyRecord, StockMovement
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.models.store import Store
from app.models.store_transfer import StoreTransfer
from app.models.supplier import Supplier
from app.repositories.purchase_order_repo import PurchaseOrderRepository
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
from app.utils.validators import validate_quantity_for_uom


class InventoryService:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _extract_mysql_errno(exc: BaseException) -> Optional[int]:
        orig = getattr(exc, "orig", exc)
        errno = getattr(orig, "errno", None)
        if isinstance(errno, int):
            return errno
        args = getattr(orig, "args", None)
        if args and isinstance(args[0], int):
            return args[0]
        return None

    @classmethod
    def _raise_if_mysql_lock_conflict(cls, exc: BaseException) -> None:
        seen: set[int] = set()
        queue: list[Optional[BaseException]] = [exc]
        while queue:
            curr = queue.pop(0)
            if curr is None or id(curr) in seen:
                continue
            seen.add(id(curr))
            if isinstance(curr, OperationalError) and cls._extract_mysql_errno(curr) in (1205, 1213):
                raise ConflictException(
                    "Concurrent inventory lock conflict detected; please retry the operation."
                ) from exc
            queue.extend([getattr(curr, "__cause__", None), getattr(curr, "__context__", None)])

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

    def _get_product(self, tenant_id: int, product_id: int, *, for_update: bool = False) -> Product:
        query = self.db.query(Product).filter(
            Product.id == product_id,
            Product.tenant_id == tenant_id,
        )
        if for_update:
            query = query.with_for_update()
        product = query.first()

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

    def _get_aggregate_inventory_query(
        self,
        tenant_id: int,
        store_id: int,
        product_id: int,
        *,
        for_update: bool = False,
    ):
        query = (
            self.db.query(Inventory)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == store_id,
                Inventory.product_id == product_id,
                Inventory.batch_id.is_(None),
            )
            .order_by(Inventory.id.asc())
        )
        if for_update:
            query = query.with_for_update()
        return query

    def _get_or_create_inventory(
        self,
        tenant_id: int,
        store_id: int,
        product_id: int,
        *,
        for_update: bool = True,
    ) -> Inventory:
        # Strict global lock hierarchy: Product -> canonical Inventory (batch_id IS NULL)
        # Locking Product BEFORE querying/creating Inventory prevents InnoDB gap-lock deadlocks (1213).
        product_q = self.db.query(Product).filter(
            Product.id == product_id,
            Product.tenant_id == tenant_id,
        )
        if for_update:
            product_q = product_q.with_for_update()
        product = product_q.first()

        inventory = self._get_aggregate_inventory_query(
            tenant_id, store_id, product_id, for_update=for_update
        ).first()

        if not inventory:
            min_alert = getattr(product, "min_stock_alert", None) or 5
            inventory = Inventory(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product_id,
                batch_id=None,
                quantity=Decimal("0.0000"),
                min_stock_level=min_alert,
                reorder_point=min_alert,
                max_stock_level=max(min_alert * 20, 100),
            )
            self.db.add(inventory)
            self.db.flush()

        return inventory

    def _acquire_or_create_product_batch(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product: Product,
        effective_batch_number: str,
        expiry_date: Optional[date],
        unit_cost: Optional[Decimal],
        qty_dec: Decimal,
    ):
        from app.models.product_batch import ProductBatch

        def _apply_to_existing_batch(existing_batch: ProductBatch) -> None:
            if not getattr(existing_batch, "is_active", True):
                raise ConflictException(
                    f"Batch '{effective_batch_number}' is inactive and cannot receive stock"
                )
            if existing_batch.variant_id is not None:
                raise ConflictException(
                    f"Batch '{effective_batch_number}' is bound to a specific product variant"
                )
            if (
                existing_batch.expiry_date is not None
                and expiry_date is not None
                and existing_batch.expiry_date != expiry_date
            ):
                raise ConflictException(
                    f"Conflicting expiry date for existing batch '{effective_batch_number}' "
                    f"(existing: {existing_batch.expiry_date}, incoming: {expiry_date})"
                )
            if (
                existing_batch.unit_cost is not None
                and Decimal(str(existing_batch.unit_cost)) > Decimal("0")
                and unit_cost is not None
                and Decimal(str(existing_batch.unit_cost)).quantize(Decimal("0.01"))
                != Decimal(str(unit_cost)).quantize(Decimal("0.01"))
            ):
                raise ConflictException(
                    f"Conflicting unit cost for existing batch '{effective_batch_number}' "
                    f"(existing: {existing_batch.unit_cost}, incoming: {unit_cost})"
                )

            existing_batch.quantity += qty_dec
            existing_batch.remaining_quantity += qty_dec
            if existing_batch.expiry_date is None and expiry_date is not None:
                existing_batch.expiry_date = expiry_date
            self.db.flush()

        resolved_cost = (
            unit_cost
            if unit_cost is not None
            else (getattr(product, "cost_price", None) or Decimal("0.00"))
        )
        bind = self.db.get_bind()
        if bind is not None and bind.dialect.name == "mysql":
            # Avoid InnoDB REPEATABLE READ gap-lock deadlock (1213) by seeding before FOR UPDATE
            for _attempt in range(3):
                self.db.execute(
                    text(
                        "INSERT INTO product_batches "
                        "(tenant_id, store_id, product_id, variant_id, batch_number, "
                        "expiry_date, unit_cost, quantity, remaining_quantity, is_active, created_at, updated_at) "
                        "VALUES (:tenant_id, :store_id, :product_id, NULL, :batch_number, "
                        ":expiry_date, :unit_cost, 0.0000, 0.0000, 1, UTC_TIMESTAMP(), UTC_TIMESTAMP()) "
                        "ON DUPLICATE KEY UPDATE id = id"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "store_id": store_id,
                        "product_id": product.id,
                        "batch_number": effective_batch_number,
                        "expiry_date": expiry_date,
                        "unit_cost": resolved_cost,
                    },
                )
                self.db.flush()

                batch = (
                    self.db.query(ProductBatch)
                    .populate_existing()
                    .filter(
                        ProductBatch.tenant_id == tenant_id,
                        ProductBatch.store_id == store_id,
                        ProductBatch.product_id == product.id,
                        ProductBatch.batch_number == effective_batch_number,
                    )
                    .with_for_update()
                    .first()
                )
                if batch is not None:
                    _apply_to_existing_batch(batch)
                    return batch

            raise ConflictException(
                f"Concurrent batch creation conflict for '{effective_batch_number}'; please retry."
            )

        batch = (
            self.db.query(ProductBatch)
            .populate_existing()
            .filter(
                ProductBatch.tenant_id == tenant_id,
                ProductBatch.store_id == store_id,
                ProductBatch.product_id == product.id,
                ProductBatch.batch_number == effective_batch_number,
            )
            .with_for_update()
            .first()
        )
        if not batch:
            candidate = ProductBatch(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product.id,
                batch_number=effective_batch_number,
                expiry_date=expiry_date,
                unit_cost=resolved_cost,
                quantity=qty_dec,
                remaining_quantity=qty_dec,
                is_active=True,
            )
            try:
                with self.db.begin_nested():
                    self.db.add(candidate)
                    self.db.flush()
                return candidate
            except IntegrityError:
                batch = (
                    self.db.query(ProductBatch)
                    .populate_existing()
                    .filter(
                        ProductBatch.tenant_id == tenant_id,
                        ProductBatch.store_id == store_id,
                        ProductBatch.product_id == product.id,
                        ProductBatch.batch_number == effective_batch_number,
                    )
                    .with_for_update()
                    .first()
                )
                if not batch:
                    raise
                _apply_to_existing_batch(batch)
                return batch

        _apply_to_existing_batch(batch)
        return batch

    def _sync_batch_mirror(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        batch,
    ):
        from app.services.batch_allocation_service import BatchAllocationService

        return BatchAllocationService(self.db)._sync_inventory_batch_mirror(
            tenant_id=tenant_id,
            store_id=store_id,
            product_id=product_id,
            batch=batch,
            for_update=True,
        )

    def _assert_no_residual_active_batches(
        self,
        tenant_id: int,
        store_id: int,
        product: Product,
    ) -> None:
        """
        Fail closed when a non-batch-tracked product (track_batch=False) still has
        active ProductBatch rows with remaining_quantity > 0, preventing silent
        divergence between canonical Inventory and ProductBatch records.
        Caller must already hold Product -> Canonical Inventory row locks.
        """
        if getattr(product, "track_batch", False):
            return
        from app.models.product_batch import ProductBatch

        residual_batches = (
            self.db.query(ProductBatch)
            .filter(
                ProductBatch.tenant_id == tenant_id,
                ProductBatch.store_id == store_id,
                ProductBatch.product_id == product.id,
                ProductBatch.is_active.is_(True),
                ProductBatch.remaining_quantity > 0,
            )
            .order_by(ProductBatch.id.asc())
            .with_for_update()
            .all()
        )
        if residual_batches:
            residual_total = sum(
                (Decimal(str(b.remaining_quantity or 0)) for b in residual_batches),
                Decimal("0"),
            )
            raise ConflictException(
                f"Product '{product.name}' has track_batch=False but {len(residual_batches)} residual active "
                f"ProductBatch record(s) with remaining quantity {residual_total} in store #{store_id}. "
                "Reconcile or promote legacy batch state before performing stock operations."
            )

    def _deduct_product_batches(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product: Product,
        qty_dec: Decimal,
        batch_id: Optional[int] = None,
        batch_number: Optional[str] = None,
        allow_expired: bool = False,
    ) -> list[tuple]:
        """
        Deduct `qty_dec` from an explicit batch (`batch_id`/`batch_number`) or via FEFO/FIFO,
        synchronizing batch mirror Inventory rows inside the active transaction.
        Caller must already hold `Product -> Canonical Inventory (batch_id IS NULL)` row locks.
        """
        from app.models.product_batch import ProductBatch

        cleaned_bn = (
            batch_number.strip()
            if isinstance(batch_number, str) and batch_number.strip()
            else None
        )
        today = date.today()

        if batch_id is not None or cleaned_bn is not None:
            q = self.db.query(ProductBatch).populate_existing().filter(
                ProductBatch.tenant_id == tenant_id,
                ProductBatch.store_id == store_id,
                ProductBatch.product_id == product.id,
                ProductBatch.variant_id.is_(None),
            )
            if batch_id is not None:
                q = q.filter(ProductBatch.id == batch_id)
            if cleaned_bn is not None:
                q = q.filter(ProductBatch.batch_number == cleaned_bn)

            batch = q.with_for_update().first()
            if not batch:
                target_label = f"id={batch_id}" if batch_id is not None else f"'{cleaned_bn}'"
                raise NotFoundException(
                    f"Batch {target_label} not found for product '{product.name}' in store #{store_id}"
                )
            if not getattr(batch, "is_active", True):
                raise AppException(
                    f"Batch '{batch.batch_number}' is inactive and cannot be deducted.",
                    status_code=422,
                )
            if (not allow_expired) and batch.expiry_date is not None and batch.expiry_date < today:
                raise AppException(
                    f"Batch '{batch.batch_number}' expired on {batch.expiry_date} and cannot be deducted.",
                    status_code=422,
                )
            if batch.remaining_quantity < qty_dec:
                raise AppException(
                    f"Insufficient stock in batch '{batch.batch_number}'. "
                    f"Available: {batch.remaining_quantity}, requested: {qty_dec}"
                )
            prev_rem = batch.remaining_quantity
            batch.remaining_quantity = prev_rem - qty_dec
            self.db.flush()
            self._sync_batch_mirror(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product.id,
                batch=batch,
            )
            return [(batch, qty_dec, prev_rem, batch.remaining_quantity)]

        # Automatic policy: FEFO when track_expiry is enabled, otherwise FIFO
        q = self.db.query(ProductBatch).populate_existing().filter(
            ProductBatch.tenant_id == tenant_id,
            ProductBatch.store_id == store_id,
            ProductBatch.product_id == product.id,
            ProductBatch.variant_id.is_(None),
            ProductBatch.is_active.is_(True),
            ProductBatch.remaining_quantity > 0,
            or_(ProductBatch.expiry_date.is_(None), ProductBatch.expiry_date >= today),
        )
        if getattr(product, "track_expiry", False):
            q = q.order_by(
                case((ProductBatch.expiry_date.is_(None), 1), else_=0).asc(),
                ProductBatch.expiry_date.asc(),
                ProductBatch.created_at.asc(),
                ProductBatch.id.asc(),
            )
        else:
            q = q.order_by(ProductBatch.created_at.asc(), ProductBatch.id.asc())

        batches = q.with_for_update().all()
        total_avail = sum((b.remaining_quantity for b in batches), Decimal("0"))
        if total_avail < qty_dec:
            raise AppException(
                f"Insufficient active unexpired batch stock for product '{product.name}'. "
                f"Available: {total_avail}, requested: {qty_dec}"
            )

        deductions = []
        remaining_needed = qty_dec
        for batch in batches:
            if remaining_needed <= Decimal("0"):
                break
            take = min(batch.remaining_quantity, remaining_needed)
            if take <= Decimal("0"):
                continue
            prev_rem = batch.remaining_quantity
            batch.remaining_quantity = prev_rem - take
            remaining_needed -= take
            self.db.flush()
            self._sync_batch_mirror(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product.id,
                batch=batch,
            )
            deductions.append((batch, take, prev_rem, batch.remaining_quantity))

        return deductions

    def _increase_or_create_batch_for_adjustment(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product: Product,
        qty_dec: Decimal,
        batch_id: Optional[int] = None,
        batch_number: Optional[str] = None,
        expiry_date: Optional[date] = None,
        unit_cost: Optional[Decimal] = None,
    ):
        """
        Lock & increment an existing batch or create a validated real batch during positive adjustment.
        Never synthesizes fake batch numbers or ignores expiry/cost requirements.
        """
        from app.models.product_batch import ProductBatch

        cleaned_bn = (
            batch_number.strip()
            if isinstance(batch_number, str) and batch_number.strip()
            else None
        )
        if batch_id is None and cleaned_bn is None:
            raise AppException(
                f"batch_id or batch_number is required for positive stock adjustment of batch-tracked product '{product.name}'.",
                status_code=422,
            )

        today = date.today()
        is_expiry_tracked = bool(getattr(product, "track_expiry", False))
        effective_expiry_date = expiry_date if is_expiry_tracked else None
        if batch_id is not None:
            batch = (
                self.db.query(ProductBatch)
                .populate_existing()
                .filter(
                    ProductBatch.id == batch_id,
                    ProductBatch.tenant_id == tenant_id,
                    ProductBatch.store_id == store_id,
                    ProductBatch.product_id == product.id,
                )
                .with_for_update()
                .first()
            )
            if not batch:
                raise NotFoundException(
                    f"Batch id={batch_id} not found for product '{product.name}' in store #{store_id}"
                )
            if cleaned_bn is not None and batch.batch_number != cleaned_bn:
                raise AppException(
                    f"Provided batch_number '{cleaned_bn}' does not match batch id={batch_id} ('{batch.batch_number}').",
                    status_code=422,
                )
            if not getattr(batch, "is_active", True):
                raise AppException(
                    f"Batch '{batch.batch_number}' is inactive and cannot receive positive stock adjustment.",
                    status_code=422,
                )
            if batch.variant_id is not None:
                raise ConflictException(
                    f"Batch '{batch.batch_number}' is bound to a specific product variant."
                )
            if batch.expiry_date is not None and batch.expiry_date < today:
                raise AppException(
                    f"Batch '{batch.batch_number}' is expired and cannot receive positive stock adjustment.",
                    status_code=422,
                )
            if effective_expiry_date is not None and batch.expiry_date is not None and batch.expiry_date != effective_expiry_date:
                raise ConflictException(
                    f"Conflicting expiry date for batch '{batch.batch_number}' (existing: {batch.expiry_date}, incoming: {effective_expiry_date})"
                )
            if (
                unit_cost is not None
                and batch.unit_cost is not None
                and Decimal(str(batch.unit_cost)) > Decimal("0")
                and Decimal(str(batch.unit_cost)).quantize(Decimal("0.01"))
                != Decimal(str(unit_cost)).quantize(Decimal("0.01"))
            ):
                raise ConflictException(
                    f"Conflicting unit cost for batch '{batch.batch_number}' (existing: {batch.unit_cost}, incoming: {unit_cost})"
                )
            batch.quantity += qty_dec
            batch.remaining_quantity += qty_dec
            if is_expiry_tracked and batch.expiry_date is None and effective_expiry_date is not None:
                batch.expiry_date = effective_expiry_date
            self.db.flush()
            self._sync_batch_mirror(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product.id,
                batch=batch,
            )
            return batch

        existing_batch = (
            self.db.query(ProductBatch)
            .populate_existing()
            .filter(
                ProductBatch.tenant_id == tenant_id,
                ProductBatch.store_id == store_id,
                ProductBatch.product_id == product.id,
                ProductBatch.batch_number == cleaned_bn,
            )
            .with_for_update()
            .first()
        )
        if existing_batch is not None:
            if not getattr(existing_batch, "is_active", True):
                raise AppException(
                    f"Batch '{cleaned_bn}' is inactive and cannot receive positive stock adjustment.",
                    status_code=422,
                )
            if existing_batch.expiry_date is not None and existing_batch.expiry_date < today:
                raise AppException(
                    f"Batch '{cleaned_bn}' is expired and cannot receive positive stock adjustment.",
                    status_code=422,
                )
            batch = self._acquire_or_create_product_batch(
                tenant_id=tenant_id,
                store_id=store_id,
                product=product,
                effective_batch_number=cleaned_bn,
                expiry_date=effective_expiry_date,
                unit_cost=unit_cost,
                qty_dec=qty_dec,
            )
        else:
            if is_expiry_tracked and effective_expiry_date is None:
                raise AppException(
                    f"Expiry date is required when creating batch '{cleaned_bn}' for expiry-tracked product '{product.name}'.",
                    status_code=422,
                )
            if expiry_date is not None and expiry_date <= today:
                raise AppException(
                    "Expiry date cannot be in the past or today (must be a future date).",
                    status_code=422,
                )
            resolved_cost = (
                unit_cost
                if unit_cost is not None
                else getattr(product, "cost_price", None)
            )
            if resolved_cost is None or Decimal(str(resolved_cost)) < Decimal("1.00"):
                raise AppException(
                    f"Valid unit_cost (>= 1.00) is required when creating new batch '{cleaned_bn}' for product '{product.name}'.",
                    status_code=422,
                )
            batch = self._acquire_or_create_product_batch(
                tenant_id=tenant_id,
                store_id=store_id,
                product=product,
                effective_batch_number=cleaned_bn,
                expiry_date=effective_expiry_date,
                unit_cost=Decimal(str(resolved_cost)),
                qty_dec=qty_dec,
            )

        self._sync_batch_mirror(
            tenant_id=tenant_id,
            store_id=store_id,
            product_id=product.id,
            batch=batch,
        )
        return batch

    def stock_in(
        self,
        tenant_id: int,
        data: StockInRequest,
        commit: bool = True,
        movement_type: Optional[str] = None,
        reference_id: Optional[int] = None,
        reference_type: Optional[str] = None,
        created_by: Optional[int] = None,
        allow_historical_unbatched_return: bool = False,
        quantity_override: Optional[Decimal] = None,
    ) -> StockMovement:
        product = self._get_product(tenant_id, data.product_id)
        self._get_store(tenant_id, data.store_id)

        qty_dec = (
            Decimal(str(quantity_override))
            if quantity_override is not None
            else Decimal(str(data.quantity))
        )
        if quantity_override is None:
            try:
                qty_dec = validate_quantity_for_uom(
                    qty_dec,
                    unit=getattr(product, "unit", "pcs"),
                    field_name="Quantity",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("100000"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc
        elif qty_dec <= Decimal("0"):
            raise AppException("quantity must be greater than 0")

        if data.unit_cost is not None and data.unit_cost < Decimal("1.00"):
            raise AppException("unit_cost must be at least 1.00")

        if data.expiry_date and data.expiry_date <= date.today():
            raise AppException("Expiry date cannot be in the past or today (must be a future date)")

        is_batch_tracked = bool(getattr(product, "track_batch", False))
        is_expiry_tracked = bool(getattr(product, "track_expiry", False))
        cleaned_batch_number = (
            data.batch_number.strip()
            if isinstance(data.batch_number, str) and data.batch_number.strip()
            else None
        )
        if not is_batch_tracked and cleaned_batch_number is not None:
            raise AppException(
                f"Batch number cannot be provided for non-batch-tracked product '{product.name}' (track_batch=false).",
                status_code=422,
            )
        if not is_expiry_tracked and data.expiry_date is not None:
            raise AppException(
                f"Expiry date cannot be provided for product '{product.name}' because expiry tracking is disabled (track_expiry=false).",
                status_code=422,
            )
        effective_expiry_date = data.expiry_date if is_expiry_tracked else None
        if is_batch_tracked and not cleaned_batch_number:
            if allow_historical_unbatched_return:
                raise ConflictException(
                    f"Cannot add unbatched return stock for batch-tracked product '{product.name}' "
                    "without batch allocation or batch number."
                )
            raise AppException(
                f"Batch number is required when adding stock for batch-tracked product '{product.name}'.",
                status_code=422,
            )
        if (
            is_expiry_tracked
            and data.expiry_date is None
            and not allow_historical_unbatched_return
        ):
            raise AppException(
                f"Expiry date is required when adding stock for expiry-tracked product '{product.name}'.",
                status_code=422,
            )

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

        try:
            inventory = self._get_or_create_inventory(
                tenant_id,
                data.store_id,
                data.product_id,
                for_update=True,
            )
            if not is_batch_tracked:
                self._assert_no_residual_active_batches(tenant_id, data.store_id, product)
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

        if supplier is not None:
            inventory.supplier_id = supplier.id

        batch = None
        if is_batch_tracked and cleaned_batch_number:
            try:
                batch = self._acquire_or_create_product_batch(
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    product=product,
                    effective_batch_number=cleaned_batch_number,
                    expiry_date=effective_expiry_date,
                    unit_cost=data.unit_cost,
                    qty_dec=qty_dec,
                )
            except OperationalError as exc:
                self._raise_if_mysql_lock_conflict(exc)
                raise

            # Keep canonical aggregate Inventory.batch_id as None (transient label only),
            # and sync any existing batch mirror row if one is already present.
            inventory.batch_number = cleaned_batch_number
            existing_mirror = (
                self.db.query(Inventory)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == data.store_id,
                    Inventory.product_id == data.product_id,
                    Inventory.batch_id == batch.id,
                )
                .with_for_update()
                .first()
            )
            if existing_mirror is not None:
                existing_mirror.quantity = batch.remaining_quantity
                self.db.flush()

        previous_stock = Decimal(str(inventory.quantity or 0))
        inventory.quantity = previous_stock + qty_dec
        new_stock = inventory.quantity

        if data.unit_cost is not None and data.unit_cost > Decimal("0.00"):
            product.cost_price = data.unit_cost

        if is_expiry_tracked and effective_expiry_date:
            inventory.expiry_date = effective_expiry_date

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
            quantity=qty_dec,
            previous_stock=previous_stock,
            new_stock=new_stock,
            reference_id=ref_id,
            reference_type=ref_str,
            supplier_id=data.supplier_id if supplier else None,
            unit_cost=data.unit_cost,
            notes=data.notes,
            created_by=created_by,
        )

        if commit:
            try:
                self.db.add(movement)
                self.db.commit()
                self.db.refresh(movement)
            except OperationalError as exc:
                self.db.rollback()
                self._raise_if_mysql_lock_conflict(exc)
                raise
            except Exception:
                self.db.rollback()
                raise
        else:
            self.db.add(movement)
            self.db.flush()

        movement.batch_number = batch.batch_number if batch else None
        movement.expiry_date = effective_expiry_date
        movement.unit_cost = data.unit_cost

        if commit:
            cache_delete_pattern(f"inventory:{tenant_id}:*")

        return movement

    def stock_out(
        self,
        tenant_id: int,
        data: StockOutRequest,
        commit: bool = True,
        created_by: Optional[int] = None,
    ) -> StockMovement:
        product = self._get_product(tenant_id, data.product_id)
        self._get_store(tenant_id, data.store_id)

        try:
            qty_dec = validate_quantity_for_uom(
                data.quantity,
                unit=getattr(product, "unit", "pcs"),
                field_name="Quantity",
                allow_zero=False,
                max_decimal_places=3,
                max_value=Decimal("100000"),
            )
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc

        try:
            product = self._get_product(tenant_id, data.product_id, for_update=True)
            inventory = self._get_aggregate_inventory_query(
                tenant_id, data.store_id, data.product_id, for_update=True
            ).first()
        except OperationalError as exc:
            self._raise_if_mysql_lock_conflict(exc)
            raise

        if not inventory:
            raise NotFoundException(
                f"Inventory record for product with ID {data.product_id} in store with ID {data.store_id} not found"
            )

        if inventory.quantity < qty_dec:
            raise AppException(
                f"Insufficient stock. Available: {inventory.quantity}, requested: {data.quantity}"
            )

        previous_stock = inventory.quantity
        is_batch_tracked = bool(getattr(product, "track_batch", False))
        movements_to_add: list[StockMovement] = []

        try:
            if is_batch_tracked:
                batch_deductions = self._deduct_product_batches(
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    product=product,
                    qty_dec=qty_dec,
                    batch_id=getattr(data, "batch_id", None),
                    batch_number=getattr(data, "batch_number", None),
                    allow_expired=False,
                )
                updated = (
                    self.db.query(Inventory)
                    .filter(
                        Inventory.id == inventory.id,
                        Inventory.quantity >= qty_dec,
                    )
                    .update(
                        {Inventory.quantity: Inventory.quantity - qty_dec},
                        synchronize_session=False,
                    )
                )
                if updated == 0:
                    raise AppException(
                        f"Insufficient stock. Available: {inventory.quantity}, requested: {data.quantity}"
                    )
                self.db.expire(inventory, ["quantity"])
                self.db.refresh(inventory)

                running_prev = previous_stock
                for batch, take, _prev_rem, _new_rem in batch_deductions:
                    ref_id, ref_str = self._generate_movement_reference(tenant_id, "OUT")
                    running_new = running_prev - take
                    mv = StockMovement(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product_id=data.product_id,
                        batch_id=batch.id,
                        movement_type=StockMovementType.STOCK_OUT.value,
                        quantity=take,
                        previous_stock=running_prev,
                        new_stock=running_new,
                        reference_id=ref_id,
                        reference_type=ref_str,
                        notes=data.notes,
                        created_by=created_by,
                    )
                    mv.batch_number = batch.batch_number
                    movements_to_add.append(mv)
                    running_prev = running_new
            else:
                self._assert_no_residual_active_batches(tenant_id, data.store_id, product)
                updated = (
                    self.db.query(Inventory)
                    .filter(
                        Inventory.id == inventory.id,
                        Inventory.quantity >= qty_dec,
                    )
                    .update(
                        {Inventory.quantity: Inventory.quantity - qty_dec},
                        synchronize_session=False,
                    )
                )
                if updated == 0:
                    raise AppException(
                        f"Insufficient stock. Available: {inventory.quantity}, requested: {data.quantity}"
                    )
                self.db.expire(inventory, ["quantity"])
                self.db.refresh(inventory)
                new_stock = inventory.quantity

                ref_id, ref_str = self._generate_movement_reference(tenant_id, "OUT")
                movements_to_add.append(
                    StockMovement(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product_id=data.product_id,
                        movement_type=StockMovementType.STOCK_OUT.value,
                        quantity=qty_dec,
                        previous_stock=previous_stock,
                        new_stock=new_stock,
                        reference_id=ref_id,
                        reference_type=ref_str,
                        notes=data.notes,
                        created_by=created_by,
                    )
                )

            for mv in movements_to_add:
                self.db.add(mv)

            if commit:
                self.db.commit()
                for mv in movements_to_add:
                    self.db.refresh(mv)
                cache_delete_pattern(f"inventory:{tenant_id}:*")
                try:
                    threshold = Decimal(
                        str(
                            getattr(inventory, "reorder_point", None)
                            or getattr(inventory, "min_stock_level", None)
                            or getattr(product, "min_stock_alert", None)
                            or 5
                        )
                    )
                    final_stock = Decimal(str(movements_to_add[-1].new_stock))
                    if final_stock <= threshold:
                        from app.services.notification_events import emit_low_stock_alert
                        emit_low_stock_alert(
                            self.db,
                            tenant_id=tenant_id,
                            store_id=data.store_id,
                            product=product,
                            previous_stock=Decimal(str(previous_stock)),
                            new_stock=final_stock,
                            threshold=threshold,
                            actor_user_id=created_by,
                        )
                except Exception:
                    pass
            else:
                self.db.flush()
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

        return movements_to_add[-1]

    def transfer_stock(
        self,
        tenant_id: int,
        data: StockTransferRequest,
        commit: bool = True,
        created_by: Optional[int] = None,
    ) -> StockMovement:
        if data.from_store_id == data.to_store_id:
            raise AppException("from_store_id and to_store_id must be different")

        product = self._get_product(tenant_id, data.product_id)
        try:
            qty_dec = validate_quantity_for_uom(
                data.quantity,
                unit=getattr(product, "unit", "pcs"),
                field_name="Quantity",
                allow_zero=False,
                max_decimal_places=3,
                max_value=Decimal("100000"),
            )
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc

        self._get_store(
            tenant_id, data.from_store_id, f"Source store with ID {data.from_store_id} not found"
        )
        self._get_store(
            tenant_id, data.to_store_id, f"Destination store with ID {data.to_store_id} not found"
        )

        try:
            # Lock Product first to keep global lock order (Product -> Inventory) consistent with stock_in
            product = self._get_product(tenant_id, data.product_id, for_update=True)
            # Lock both canonical store inventory rows in deterministic store_id order
            if data.from_store_id < data.to_store_id:
                from_inventory = self._get_aggregate_inventory_query(
                    tenant_id, data.from_store_id, data.product_id, for_update=True
                ).first()
                to_inventory = self._get_or_create_inventory(
                    tenant_id, data.to_store_id, data.product_id, for_update=True
                )
            else:
                to_inventory = self._get_or_create_inventory(
                    tenant_id, data.to_store_id, data.product_id, for_update=True
                )
                from_inventory = self._get_aggregate_inventory_query(
                    tenant_id, data.from_store_id, data.product_id, for_update=True
                ).first()
        except OperationalError as exc:
            self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise

        if not from_inventory:
            raise NotFoundException(
                f"Source inventory not found for product with ID {data.product_id} in store with ID {data.from_store_id}"
            )

        if from_inventory.quantity < qty_dec:
            raise AppException(
                f"Insufficient stock in source store. Available: {from_inventory.quantity}, requested: {data.quantity}"
            )

        previous_from_stock = from_inventory.quantity
        previous_to_stock = to_inventory.quantity
        is_batch_tracked = bool(getattr(product, "track_batch", False))
        is_expiry_tracked = bool(getattr(product, "track_expiry", False))
        movements_to_add: list[StockMovement] = []

        try:
            if not is_batch_tracked:
                self._assert_no_residual_active_batches(tenant_id, data.from_store_id, product)
                self._assert_no_residual_active_batches(tenant_id, data.to_store_id, product)
            if is_batch_tracked:
                batch_chunks = self._deduct_product_batches(
                    tenant_id=tenant_id,
                    store_id=data.from_store_id,
                    product=product,
                    qty_dec=qty_dec,
                    batch_id=getattr(data, "batch_id", None),
                    batch_number=getattr(data, "batch_number", None),
                    allow_expired=False,
                )
                from_inventory.quantity -= qty_dec
                to_inventory.quantity += qty_dec

                running_from = previous_from_stock
                running_to = previous_to_stock
                for src_batch, take, _prev_rem, _new_rem in batch_chunks:
                    dst_batch = self._acquire_or_create_product_batch(
                        tenant_id=tenant_id,
                        store_id=data.to_store_id,
                        product=product,
                        effective_batch_number=src_batch.batch_number,
                        expiry_date=src_batch.expiry_date,
                        unit_cost=src_batch.unit_cost,
                        qty_dec=take,
                    )
                    self._sync_batch_mirror(
                        tenant_id=tenant_id,
                        store_id=data.to_store_id,
                        product_id=data.product_id,
                        batch=dst_batch,
                    )

                    ref_id_out, ref_str_out = self._generate_movement_reference(tenant_id, "TR")
                    next_from = running_from - take
                    mv_out = StockMovement(
                        tenant_id=tenant_id,
                        store_id=data.from_store_id,
                        product_id=data.product_id,
                        batch_id=src_batch.id,
                        movement_type=StockMovementType.TRANSFER.value,
                        quantity=take,
                        previous_stock=running_from,
                        new_stock=next_from,
                        reference_id=ref_id_out,
                        reference_type=ref_str_out,
                        notes=data.notes or f"Transferred to store {data.to_store_id}",
                        created_by=created_by,
                    )
                    mv_out.batch_number = src_batch.batch_number
                    movements_to_add.append(mv_out)
                    running_from = next_from

                    ref_id_in, ref_str_in = self._generate_movement_reference(tenant_id, "TR")
                    next_to = running_to + take
                    mv_in = StockMovement(
                        tenant_id=tenant_id,
                        store_id=data.to_store_id,
                        product_id=data.product_id,
                        batch_id=dst_batch.id,
                        movement_type="transfer_in",
                        quantity=take,
                        previous_stock=running_to,
                        new_stock=next_to,
                        reference_id=ref_id_in,
                        reference_type=ref_str_in,
                        notes=data.notes or f"Transferred from store {data.from_store_id}",
                        created_by=created_by,
                    )
                    mv_in.batch_number = dst_batch.batch_number
                    movements_to_add.append(mv_in)
                    running_to = next_to

                primary_movement = next(
                    mv for mv in reversed(movements_to_add)
                    if mv.movement_type == StockMovementType.TRANSFER.value
                )
            else:
                from_inventory.quantity -= qty_dec
                new_stock = from_inventory.quantity
                to_inventory.quantity += qty_dec

                if is_expiry_tracked and from_inventory.expiry_date and not to_inventory.expiry_date:
                    to_inventory.expiry_date = from_inventory.expiry_date

                ref_id, ref_str = self._generate_movement_reference(tenant_id, "TR")
                mv_out = StockMovement(
                    tenant_id=tenant_id,
                    store_id=data.from_store_id,
                    product_id=data.product_id,
                    batch_id=None,
                    movement_type=StockMovementType.TRANSFER.value,
                    quantity=qty_dec,
                    previous_stock=previous_from_stock,
                    new_stock=new_stock,
                    reference_id=ref_id,
                    reference_type=ref_str,
                    notes=data.notes or f"Transferred to store {data.to_store_id}",
                    created_by=created_by,
                )
                mv_in = StockMovement(
                    tenant_id=tenant_id,
                    store_id=data.to_store_id,
                    product_id=data.product_id,
                    batch_id=None,
                    movement_type="transfer_in",
                    quantity=qty_dec,
                    previous_stock=previous_to_stock,
                    new_stock=to_inventory.quantity,
                    reference_id=ref_id,
                    reference_type=ref_str,
                    notes=data.notes or f"Transferred from store {data.from_store_id}",
                    created_by=created_by,
                )
                movements_to_add.extend([mv_out, mv_in])
                primary_movement = mv_out

            for mv in movements_to_add:
                self.db.add(mv)
            if commit:
                self.db.commit()
                self.db.refresh(primary_movement)
                cache_delete_pattern(f"inventory:{tenant_id}:*")
            else:
                self.db.flush()
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

        return primary_movement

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
            .options(
                joinedload(Inventory.product).joinedload(Product.category),
                joinedload(Inventory.store),
                joinedload(Inventory.supplier),
            )
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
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
                joinedload(Inventory.product).joinedload(Product.category),
                joinedload(Inventory.store),
                joinedload(Inventory.supplier),
            )
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
            )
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
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
            )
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
                joinedload(Inventory.product).joinedload(Product.category),
                joinedload(Inventory.store),
                joinedload(Inventory.supplier),
            )
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
            )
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
        self._get_product(tenant_id, product_id)

        query = (
            self.db.query(Inventory)
            .options(
                joinedload(Inventory.product).joinedload(Product.category),
                joinedload(Inventory.store),
                joinedload(Inventory.supplier),
            )
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.product_id == product_id,
                Inventory.batch_id.is_(None),
            )
        )
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")
            query = query.filter(Inventory.store_id == store_id)

        rows = query.order_by(Inventory.id.asc()).all()

        if not rows:
            raise NotFoundException(
                f"Inventory record for product with ID {product_id} not found"
            )
        if store_id is None and len(rows) > 1:
            raise HTTPException(
                status_code=422,
                detail="Multiple stores hold inventory for this product; specify store_id or X-Store-Id",
            )

        return rows[0]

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
        if (
            getattr(product, "track_expiry", False)
            and not getattr(product, "track_batch", False)
            and getattr(product, "expiry_date", None)
            and product.expiry_date < today
        ):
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

        # Canonical aggregate architecture: batch-tracked products use active non-expired
        # ProductBatch rows as the authoritative sellable stock (canonical Inventory with
        # batch_id IS NULL already mirrors aggregate batch stock and must not be added twice).
        if getattr(product, "track_batch", False):
            return batch_avail

        # 2. Unbatched non-expired canonical Inventory rows (batch_id IS NULL)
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
        if unbatched_avail > Decimal("0.0000"):
            return unbatched_avail

        # 3. Fallback for legacy unpromoted non-batch Inventory rows where batch_id is not NULL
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
                    or_(Inventory.expiry_date.is_(None), Inventory.expiry_date >= today),
                )
                .scalar()
                or Decimal("0.0000")
            )
        )
        return max(batch_avail, raw_sum)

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

        existing_batch_qty = Decimal(
            str(
                self.db.query(
                    func.coalesce(func.sum(ProductBatch.remaining_quantity), Decimal("0.0000"))
                )
                .filter(
                    ProductBatch.tenant_id == tenant_id,
                    ProductBatch.store_id == store_id,
                    ProductBatch.product_id == product_id,
                    ProductBatch.variant_id.is_(None),
                    ProductBatch.is_active.is_(True),
                    ProductBatch.remaining_quantity > 0,
                )
                .scalar()
                or Decimal("0.0000")
            )
        )
        if existing_batch_qty > Decimal("0.0000"):
            # Canonical Inventory (batch_id IS NULL) mirrors aggregate ProductBatch stock;
            # never fabricate duplicate batches or overwrite canonical inv.batch_id.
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

            created_batches.append(batch)

        self.db.flush()
        return created_batches

    @staticmethod
    def _resolve_positive_decimal(value: Any) -> Decimal:
        dec = Decimal(str(value)) if value is not None else Decimal("0.00")
        return dec if dec > Decimal("0.00") else Decimal("0.00")

    @staticmethod
    def _resolve_product_cost_value(product: Optional[Product]) -> Decimal:
        if product is None:
            return Decimal("0.00")
        return InventoryService._resolve_positive_decimal(getattr(product, "cost_price", None))

    @staticmethod
    def _resolve_product_retail_value(product: Optional[Product]) -> Decimal:
        if product is None:
            return Decimal("0.00")
        mrp = InventoryService._resolve_positive_decimal(getattr(product, "mrp", None))
        if mrp > Decimal("0.00"):
            return mrp
        return InventoryService._resolve_positive_decimal(getattr(product, "selling_price", None))

    def _compute_valuation_rows(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Compute per-(store, product) cost and retail valuation without mirror double-counting.

        - Batch-tracked products (track_batch=True): use ProductBatch.remaining_quantity * ProductBatch.unit_cost
          (including expired/inactive on-hand batches), plus any unbatched canonical residual
          (max(0, canonical_qty - batch_qty_sum)) valued at Product.cost_price.
        - Non-batch products (track_batch=False): use canonical Inventory(batch_id IS NULL).quantity * Product.cost_price.
        - Cost falls back to 0.00 (never MRP/selling_price). Retail follows MRP -> selling_price -> 0.00.
        """
        from app.models.product_batch import ProductBatch

        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")

        inv_query = (
            self.db.query(Inventory, Product, Store)
            .join(Product, Inventory.product_id == Product.id)
            .join(Store, Inventory.store_id == Store.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                Store.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
            )
            .order_by(Inventory.id.asc())
        )
        if store_id is not None:
            inv_query = inv_query.filter(Inventory.store_id == store_id)

        batch_query = (
            self.db.query(ProductBatch, Product, Store)
            .join(Product, ProductBatch.product_id == Product.id)
            .join(Store, ProductBatch.store_id == Store.id)
            .filter(
                ProductBatch.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                Store.tenant_id == tenant_id,
                Product.track_batch.is_(True),
                ProductBatch.remaining_quantity > 0,
            )
            .order_by(ProductBatch.id.asc())
        )
        if store_id is not None:
            batch_query = batch_query.filter(ProductBatch.store_id == store_id)

        entries: dict[tuple[int, int], dict[str, Any]] = {}

        def _ensure_entry(s_id: int, p_id: int, prod_obj: Product, store_obj: Store) -> dict[str, Any]:
            key = (s_id, p_id)
            if key not in entries:
                entries[key] = {
                    "store_id": s_id,
                    "store_name": store_obj.name,
                    "product": prod_obj,
                    "canonical_qty": Decimal("0"),
                    "batches": [],
                }
            return entries[key]

        for inv, prod_obj, store_obj in inv_query.all():
            entry = _ensure_entry(inv.store_id, inv.product_id, prod_obj, store_obj)
            entry["canonical_qty"] += Decimal(str(inv.quantity or 0))

        for batch, prod_obj, store_obj in batch_query.all():
            entry = _ensure_entry(batch.store_id, batch.product_id, prod_obj, store_obj)
            entry["batches"].append(batch)

        rows: list[dict[str, Any]] = []
        for entry in entries.values():
            prod_obj = entry["product"]
            product_cost = self._resolve_product_cost_value(prod_obj)
            retail_unit = self._resolve_product_retail_value(prod_obj)
            canonical_qty = entry["canonical_qty"]

            if bool(getattr(prod_obj, "track_batch", False)):
                batch_qty_sum = Decimal("0")
                batch_cost_sum = Decimal("0.00")
                for batch in entry["batches"]:
                    b_qty = Decimal(str(batch.remaining_quantity or 0))
                    b_cost = self._resolve_positive_decimal(getattr(batch, "unit_cost", None))
                    batch_qty_sum += b_qty
                    batch_cost_sum += b_qty * b_cost

                drift = batch_qty_sum - canonical_qty
                if drift != Decimal("0"):
                    logger.warning(
                        "Inventory batch quantity drift detected: tenant_id=%s store_id=%s product_id=%s "
                        "canonical_qty=%s batch_qty_sum=%s drift=%s",
                        tenant_id,
                        entry["store_id"],
                        prod_obj.id,
                        canonical_qty,
                        batch_qty_sum,
                        drift,
                        extra={
                            "tenant_id": tenant_id,
                            "store_id": entry["store_id"],
                            "product_id": prod_obj.id,
                            "canonical_qty": str(canonical_qty),
                            "batch_qty_sum": str(batch_qty_sum),
                            "drift": str(drift),
                        },
                    )

                residual_qty = canonical_qty - batch_qty_sum
                if residual_qty < Decimal("0"):
                    residual_qty = Decimal("0")

                total_qty = batch_qty_sum + residual_qty
                cost_val = batch_cost_sum + (residual_qty * product_cost)
                retail_val = total_qty * retail_unit
            else:
                total_qty = canonical_qty
                cost_val = total_qty * product_cost
                retail_val = total_qty * retail_unit

            rows.append({
                "store_id": entry["store_id"],
                "store_name": entry["store_name"],
                "category_id": prod_obj.category_id,
                "quantity": total_qty,
                "cost_value": cost_val,
                "retail_value": retail_val,
            })

        return rows

    def inventory_valuation(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ):
        rows = self._compute_valuation_rows(tenant_id, store_id=store_id)
        total_value = sum((row["cost_value"] for row in rows), Decimal("0.00"))
        return {"total_inventory_value": total_value}

    @staticmethod
    def _coerce_date(value: Any) -> Optional[date]:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value)
            except (ValueError, TypeError):
                return None
        return None

    def _build_batch_inventory_maps(
        self,
        tenant_id: int,
        store_id: Optional[int],
        product_ids: set[int],
    ) -> tuple[dict[tuple[int, int], Inventory], dict[tuple[int, int, int], Inventory]]:
        if not product_ids:
            return {}, {}
        q = (
            self.db.query(Inventory)
            .options(joinedload(Inventory.supplier))
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.product_id.in_(product_ids),
            )
            .order_by(Inventory.id.asc())
        )
        if store_id is not None:
            q = q.filter(Inventory.store_id == store_id)
        canonical_map: dict[tuple[int, int], Inventory] = {}
        mirror_map: dict[tuple[int, int, int], Inventory] = {}
        for inv_row in q.all():
            if inv_row.batch_id is None:
                canonical_map.setdefault((inv_row.store_id, inv_row.product_id), inv_row)
            else:
                mirror_map.setdefault((inv_row.store_id, inv_row.product_id, inv_row.batch_id), inv_row)
        return canonical_map, mirror_map

    def expiry_inventory(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ):
        if store_id is not None:
            self._get_store(tenant_id, store_id, f"Store with ID {store_id} not found")

        today = date.today()
        results: list[tuple[date, int, int, str, InventoryResponse]] = []

        # 1. Non-batch-tracked products: canonical Inventory (batch_id IS NULL) only
        non_batch_q = (
            self.db.query(Inventory)
            .options(
                joinedload(Inventory.product).joinedload(Product.category),
                joinedload(Inventory.store),
                joinedload(Inventory.supplier),
            )
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                Product.track_batch.is_(False),
                Product.track_expiry.is_(True),
            )
        )
        if store_id is not None:
            non_batch_q = non_batch_q.filter(Inventory.store_id == store_id)

        for inv in non_batch_q.all():
            exp = self._coerce_date(inv.expiry_date)
            if exp is not None and exp < today:
                dto = InventoryResponse.model_validate(inv)
                results.append((exp, inv.store_id, inv.product_id, dto.batch_number or "", dto))

        # 2. Batch-tracked products: active ProductBatch records with remaining_quantity > 0
        batch_q = (
            self.db.query(ProductBatch, Product, Store, Category)
            .join(Product, ProductBatch.product_id == Product.id)
            .outerjoin(Category, Product.category_id == Category.id)
            .join(Store, ProductBatch.store_id == Store.id)
            .filter(
                ProductBatch.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                Product.track_batch.is_(True),
                ProductBatch.is_active.is_(True),
                ProductBatch.remaining_quantity > 0,
                ProductBatch.expiry_date.isnot(None),
                ProductBatch.expiry_date < today,
            )
        )
        if store_id is not None:
            batch_q = batch_q.filter(ProductBatch.store_id == store_id)

        batch_rows = batch_q.all()
        batch_pids = {int(b.product_id) for b, _p, _s, _c in batch_rows}
        canonical_map, mirror_map = self._build_batch_inventory_maps(tenant_id, store_id, batch_pids)

        for batch, prod, store_obj, cat_obj in batch_rows:
            exp = self._coerce_date(batch.expiry_date)
            if exp is None or exp >= today:
                continue
            base_inv = (
                canonical_map.get((batch.store_id, batch.product_id))
                or mirror_map.get((batch.store_id, batch.product_id, batch.id))
            )
            if base_inv is None:
                continue
            unit_cost = (
                Decimal(str(batch.unit_cost))
                if batch.unit_cost is not None
                else getattr(prod, "cost_price", None)
            )
            dto = InventoryResponse(
                id=base_inv.id,
                tenant_id=batch.tenant_id,
                store_id=batch.store_id,
                product_id=batch.product_id,
                supplier_id=base_inv.supplier_id,
                quantity=Decimal(str(batch.remaining_quantity or 0)),
                min_stock_level=base_inv.min_stock_level,
                max_stock_level=base_inv.max_stock_level,
                reorder_point=base_inv.reorder_point,
                low_stock_threshold=base_inv.low_stock_threshold,
                batch_number=batch.batch_number,
                expiry_date=exp,
                product_name=prod.name if prod else None,
                product_sku=prod.sku if prod else None,
                category_id=prod.category_id if prod else None,
                category_name=cat_obj.name if cat_obj else None,
                store_name=store_obj.name if store_obj else None,
                supplier_name=base_inv.supplier_name,
                cost_price=unit_cost,
                selling_price=getattr(prod, "selling_price", None) if prod else None,
                created_at=batch.created_at or base_inv.created_at,
            )
            results.append((exp, batch.store_id, batch.product_id, batch.batch_number or "", dto))

        if not results:
            return {
                "success": True,
                "message": "No expired inventory found",
                "data": [],
            }
        results.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
        return [row[4] for row in results]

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
        commit: bool = True,
        created_by: Optional[int] = None,
    ):
        product = self._get_product(tenant_id, data.product_id)
        self._get_store(tenant_id, data.store_id)

        try:
            qty_dec = validate_quantity_for_uom(
                data.quantity,
                unit=getattr(product, "unit", "pcs"),
                field_name="Quantity",
                allow_zero=False,
                max_decimal_places=3,
                max_value=Decimal("100000"),
            )
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc

        try:
            product = self._get_product(tenant_id, data.product_id, for_update=True)
            inventory = self._get_or_create_inventory(
                tenant_id,
                data.store_id,
                data.product_id,
                for_update=True,
            )
        except OperationalError as exc:
            self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise

        previous_stock = inventory.quantity
        is_batch_tracked = bool(getattr(product, "track_batch", False))
        movements_to_add: list[StockMovement] = []

        try:
            if is_batch_tracked:
                if data.adjustment_type == "increase":
                    batch = self._increase_or_create_batch_for_adjustment(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product=product,
                        qty_dec=qty_dec,
                        batch_id=getattr(data, "batch_id", None),
                        batch_number=getattr(data, "batch_number", None),
                        expiry_date=getattr(data, "expiry_date", None),
                        unit_cost=getattr(data, "unit_cost", None),
                    )
                    inventory.quantity += qty_dec
                    ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
                    mv = StockMovement(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product_id=data.product_id,
                        batch_id=batch.id,
                        movement_type=StockMovementType.ADJUSTMENT.value,
                        quantity=qty_dec,
                        previous_stock=previous_stock,
                        new_stock=inventory.quantity,
                        reference_id=ref_id,
                        reference_type=ref_str,
                        notes=data.reason,
                        created_by=created_by,
                    )
                    mv.batch_number = batch.batch_number
                    movements_to_add.append(mv)
                elif data.adjustment_type == "decrease":
                    if inventory.quantity < qty_dec:
                        raise AppException(
                            f"Insufficient stock for adjustment decrease. Available: {inventory.quantity}, requested: {data.quantity}"
                        )
                    explicit_batch_target = bool(
                        getattr(data, "batch_id", None) is not None
                        or (isinstance(getattr(data, "batch_number", None), str) and data.batch_number.strip())
                    )
                    batch_deductions = self._deduct_product_batches(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product=product,
                        qty_dec=qty_dec,
                        batch_id=getattr(data, "batch_id", None),
                        batch_number=getattr(data, "batch_number", None),
                        allow_expired=bool(getattr(data, "allow_expired", False)) and explicit_batch_target,
                    )
                    inventory.quantity -= qty_dec
                    running_prev = previous_stock
                    for batch, take, _prev_rem, _new_rem in batch_deductions:
                        ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
                        running_new = running_prev - take
                        mv = StockMovement(
                            tenant_id=tenant_id,
                            store_id=data.store_id,
                            product_id=data.product_id,
                            batch_id=batch.id,
                            movement_type=StockMovementType.ADJUSTMENT.value,
                            quantity=take,
                            previous_stock=running_prev,
                            new_stock=running_new,
                            reference_id=ref_id,
                            reference_type=ref_str,
                            notes=data.reason,
                            created_by=created_by,
                        )
                        mv.batch_number = batch.batch_number
                        movements_to_add.append(mv)
                        running_prev = running_new
                else:
                    raise AppException("Adjustment type must be increase or decrease")
            else:
                self._assert_no_residual_active_batches(tenant_id, data.store_id, product)
                if data.adjustment_type == "increase":
                    inventory.quantity += qty_dec
                    new_stock = inventory.quantity
                elif data.adjustment_type == "decrease":
                    if inventory.quantity < qty_dec:
                        raise AppException(
                            f"Insufficient stock for adjustment decrease. Available: {inventory.quantity}, requested: {data.quantity}"
                        )
                    inventory.quantity -= qty_dec
                    new_stock = inventory.quantity
                else:
                    raise AppException("Adjustment type must be increase or decrease")

                ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
                movements_to_add.append(
                    StockMovement(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product_id=data.product_id,
                        movement_type=StockMovementType.ADJUSTMENT.value,
                        quantity=qty_dec,
                        previous_stock=previous_stock,
                        new_stock=new_stock,
                        reference_id=ref_id,
                        reference_type=ref_str,
                        notes=data.reason,
                        created_by=created_by,
                    )
                )

            for mv in movements_to_add:
                self.db.add(mv)
            if commit:
                self.db.commit()
                for mv in movements_to_add:
                    self.db.refresh(mv)
                cache_delete_pattern(f"inventory:{tenant_id}:*")
                try:
                    threshold = Decimal(
                        str(
                            getattr(inventory, "reorder_point", None)
                            or getattr(inventory, "min_stock_level", None)
                            or getattr(product, "min_stock_alert", None)
                            or 5
                        )
                    )
                    final_stock = Decimal(str(movements_to_add[-1].new_stock))
                    if final_stock <= threshold:
                        from app.services.notification_events import emit_low_stock_alert
                        emit_low_stock_alert(
                            self.db,
                            tenant_id=tenant_id,
                            store_id=data.store_id,
                            product=product,
                            previous_stock=Decimal(str(previous_stock)),
                            new_stock=final_stock,
                            threshold=threshold,
                            actor_user_id=created_by,
                        )
                except Exception:
                    pass
            else:
                self.db.flush()
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

        return movements_to_add[-1]

    def get_operational_stock_valuation(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> tuple[Decimal, int]:
        """Compute operational (active, non-expired) stock cost value and expired product count.

        - Non-batch products (`track_batch=False`): canonical `Inventory (batch_id IS NULL)` rows
          for active products, excluding expired stock (`track_expiry=True` and expiry < today).
        - Batch-tracked products (`track_batch=True`): active, non-expired `ProductBatch` rows
          (`remaining_quantity > 0`) valued at `ProductBatch.unit_cost`.
        """
        today = date.today()
        inv_query = (
            self.db.query(Inventory)
            .options(joinedload(Inventory.product))
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
            )
        )
        if store_id is not None:
            inv_query = inv_query.filter(Inventory.store_id == store_id)

        inventories = inv_query.all()

        inventory_value = Decimal("0.00")
        expired_product_ids: set[int] = set()

        for inv in inventories:
            if getattr(inv.product, "track_batch", False):
                continue

            if getattr(inv.product, "track_expiry", False):
                prod_exp = self._coerce_date(getattr(inv.product, "expiry_date", None))
                exp_date = self._coerce_date(inv.expiry_date)
                is_expired = (exp_date is not None and exp_date < today) or (
                    prod_exp is not None and prod_exp < today
                )
                if is_expired:
                    expired_product_ids.add(inv.product_id)
                    continue

            unit_val = self._resolve_product_cost_value(inv.product)
            inventory_value += Decimal(str(inv.quantity)) * unit_val

        tracked_batch_q = (
            self.db.query(ProductBatch, Product)
            .join(Product, ProductBatch.product_id == Product.id)
            .filter(
                ProductBatch.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
                Product.track_batch.is_(True),
                ProductBatch.is_active.is_(True),
                ProductBatch.remaining_quantity > 0,
            )
        )
        if store_id is not None:
            tracked_batch_q = tracked_batch_q.filter(ProductBatch.store_id == store_id)

        for batch, _prod in tracked_batch_q.all():
            b_exp = self._coerce_date(batch.expiry_date)
            is_expired = b_exp is not None and b_exp < today
            if is_expired:
                expired_product_ids.add(batch.product_id)
                continue

            unit_val = self._resolve_positive_decimal(getattr(batch, "unit_cost", None))
            inventory_value += Decimal(str(batch.remaining_quantity)) * unit_val

        return inventory_value, len(expired_product_ids)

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
            & or_(
                Product.track_expiry.is_(False),
                Product.track_batch.is_(True),
                Product.expiry_date.is_(None),
                Product.expiry_date >= today,
            )
        )

        prod_query = (
            self.db.query(func.count(distinct(Inventory.product_id)))
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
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
                Inventory.batch_id.is_(None),
                active_non_expired_product_filter,
            )
        )
        if store_id is not None:
            stock_query = stock_query.filter(Inventory.store_id == store_id)
        total_stock = Decimal(str(stock_query.scalar() or 0))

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
                Inventory.batch_id.is_(None),
                active_non_expired_product_filter,
                Inventory.quantity <= low_stock_threshold_expr,
            )
        )
        if store_id is not None:
            low_stock_query = low_stock_query.filter(Inventory.store_id == store_id)
        low_stock = int(low_stock_query.scalar() or 0)

        inventory_value, expired_products = self.get_operational_stock_valuation(
            tenant_id=tenant_id,
            store_id=store_id,
        )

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

        po_counts = PurchaseOrderRepository(self.db).get_counts(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        pending_purchase_orders = (
            po_counts["draft"]
            + po_counts["approved"]
            + po_counts["partially_received"]
        )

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

        # 1. Non-batch-tracked products: canonical Inventory (batch_id IS NULL) only
        non_batch_query = (
            self.db.query(Inventory)
            .options(
                joinedload(Inventory.product).joinedload(Product.category),
                joinedload(Inventory.store),
            )
            .join(Product, Inventory.product_id == Product.id)
            .join(Store, Inventory.store_id == Store.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                Product.track_batch.is_(False),
                Product.track_expiry.is_(True),
                Inventory.expiry_date.isnot(None),
                Inventory.expiry_date >= today,
                Inventory.expiry_date <= target_date,
                Inventory.quantity > 0,
            )
        )
        if store_id is not None:
            non_batch_query = non_batch_query.filter(Inventory.store_id == store_id)

        data: list[dict[str, Any]] = []
        for inv in non_batch_query.order_by(Inventory.expiry_date.asc()).all():
            exp = self._coerce_date(inv.expiry_date)
            if exp is None:
                continue
            days_left = (exp - today).days
            data.append({
                "inventory_id": inv.id,
                "store_id": inv.store_id,
                "store_name": inv.store.name if inv.store else None,
                "product_id": inv.product_id,
                "product_name": inv.product.name if inv.product else None,
                "product_sku": inv.product.sku if inv.product else None,
                "category_id": inv.product.category_id if inv.product else None,
                "category_name": (
                    inv.product.category.name
                    if inv.product and inv.product.category
                    else None
                ),
                "batch_number": inv.batch_number,
                "expiry_date": exp,
                "days_until_expiry": days_left,
                "quantity": Decimal(str(inv.quantity or 0)),
                "min_stock_level": inv.min_stock_level,
            })

        # 2. Batch-tracked products: active ProductBatch records with remaining_quantity > 0
        batch_query = (
            self.db.query(ProductBatch, Product, Store, Category)
            .join(Product, ProductBatch.product_id == Product.id)
            .outerjoin(Category, Product.category_id == Category.id)
            .join(Store, ProductBatch.store_id == Store.id)
            .filter(
                ProductBatch.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                Product.track_batch.is_(True),
                ProductBatch.is_active.is_(True),
                ProductBatch.remaining_quantity > 0,
                ProductBatch.expiry_date.isnot(None),
                ProductBatch.expiry_date >= today,
                ProductBatch.expiry_date <= target_date,
            )
        )
        if store_id is not None:
            batch_query = batch_query.filter(ProductBatch.store_id == store_id)

        batch_rows = batch_query.order_by(ProductBatch.expiry_date.asc(), ProductBatch.id.asc()).all()
        batch_pids = {int(b.product_id) for b, _p, _s, _c in batch_rows}
        canonical_map, mirror_map = self._build_batch_inventory_maps(tenant_id, store_id, batch_pids)

        for batch, prod, store_obj, cat_obj in batch_rows:
            exp = self._coerce_date(batch.expiry_date)
            if exp is None:
                continue
            inv_row = (
                canonical_map.get((batch.store_id, batch.product_id))
                or mirror_map.get((batch.store_id, batch.product_id, batch.id))
            )
            data.append({
                "inventory_id": inv_row.id if inv_row else None,
                "store_id": batch.store_id,
                "store_name": store_obj.name if store_obj else None,
                "product_id": batch.product_id,
                "product_name": prod.name if prod else None,
                "product_sku": prod.sku if prod else None,
                "category_id": prod.category_id if prod else None,
                "category_name": cat_obj.name if cat_obj else None,
                "batch_number": batch.batch_number,
                "expiry_date": exp,
                "days_until_expiry": (exp - today).days,
                "quantity": Decimal(str(batch.remaining_quantity or 0)),
                "min_stock_level": int(inv_row.min_stock_level or 0) if inv_row else 0,
            })

        data.sort(
            key=lambda row: (
                row["expiry_date"],
                row["store_id"],
                row["product_id"],
                row["batch_number"] or "",
            )
        )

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
            Inventory.batch_id.is_(None),
        )
        if store_id is not None:
            inv_query = inv_query.filter(Inventory.store_id == store_id)
        inventories = inv_query.all()
        inv_map = {inv.store_id: inv for inv in inventories}

        store_positions = []
        total_stock = Decimal("0")

        for st in stores:
            inv = inv_map.get(st.id)
            qty = Decimal(str(inv.quantity)) if inv else Decimal("0")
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
        rows = self._compute_valuation_rows(tenant_id, store_id=store_id)

        total_items = len(rows)
        total_quantity_dec = Decimal("0")
        total_cost_val = Decimal("0.00")
        total_retail_val = Decimal("0.00")

        store_stats = {}
        cat_stats = {}

        categories = {c.id: c.name for c in self.db.query(Category).filter(Category.tenant_id == tenant_id).all()}

        for row in rows:
            qty_dec = row["quantity"]
            item_cost = row["cost_value"]
            item_retail = row["retail_value"]

            total_quantity_dec += qty_dec
            total_cost_val += item_cost
            total_retail_val += item_retail

            # Store stats
            s_id = row["store_id"]
            s_name = row["store_name"]
            if s_id not in store_stats:
                store_stats[s_id] = {
                    "store_id": s_id,
                    "store_name": s_name,
                    "item_count": 0,
                    "total_quantity": Decimal("0"),
                    "total_cost_value": Decimal("0.00"),
                    "total_retail_value": Decimal("0.00"),
                }
            store_stats[s_id]["item_count"] += 1
            store_stats[s_id]["total_quantity"] += qty_dec
            store_stats[s_id]["total_cost_value"] += item_cost
            store_stats[s_id]["total_retail_value"] += item_retail

            # Category stats
            c_id = row["category_id"]
            c_name = categories.get(c_id, "Uncategorized") if c_id else "Uncategorized"
            if c_id not in cat_stats:
                cat_stats[c_id] = {
                    "category_id": c_id,
                    "category_name": c_name,
                    "item_count": 0,
                    "total_quantity": Decimal("0"),
                    "total_cost_value": Decimal("0.00"),
                    "total_retail_value": Decimal("0.00"),
                }
            cat_stats[c_id]["item_count"] += 1
            cat_stats[c_id]["total_quantity"] += qty_dec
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
                "total_quantity": Decimal(str(s["total_quantity"])),
                "potential_gross_profit": profit,
                "potential_margin_percentage": margin,
            })

        categories_breakdown = [
            {
                **c,
                "total_quantity": Decimal(str(c["total_quantity"])),
            }
            for c in cat_stats.values()
        ]

        return {
            "success": True,
            "message": "Inventory valuation breakdown retrieved successfully",
            "summary": {
                "total_items": total_items,
                "total_quantity": Decimal(str(total_quantity_dec)),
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
        commit: bool = True,
        created_by: Optional[int] = None,
    ) -> dict:
        from app.models.product_batch import ProductBatch

        store = self._get_store(tenant_id, data.store_id)

        # Reject duplicate (product_id, batch_id, batch_number) adjustment targets AND
        # forbid mixing unbatched counted_quantity with batch-specific targets for the same product.
        seen_targets: set[tuple] = set()
        product_modes: dict[int, bool] = {}  # True = batch-targeted, False = unbatched
        for item in data.items:
            bn_norm = (
                item.batch_number.strip().lower()
                if isinstance(getattr(item, "batch_number", None), str) and item.batch_number.strip()
                else None
            )
            req_bid = getattr(item, "batch_id", None)
            is_batched_entry = req_bid is not None or bn_norm is not None
            prev_mode = product_modes.get(item.product_id)
            if prev_mode is not None and prev_mode != is_batched_entry:
                raise AppException(
                    f"Cannot combine batch-specific and unbatched counted_quantity adjustments for product #{item.product_id} in the same request.",
                    status_code=422,
                )
            product_modes[item.product_id] = is_batched_entry

            target_key = (item.product_id, req_bid, bn_norm)
            if target_key in seen_targets:
                raise AppException(
                    f"Duplicate adjustment entry detected for product #{item.product_id}"
                    + (f" (batch '{item.batch_number}')" if bn_norm else ""),
                    status_code=422,
                )
            seen_targets.add(target_key)

        processed_items = []
        adjusted_count = 0
        unchanged_count = 0
        net_quantity_change = Decimal("0")

        # Deterministic product_id lock ordering: Product -> Canonical Inventory
        unique_product_ids = sorted({item.product_id for item in data.items})
        locked_products: dict[int, Product] = {}
        locked_inventories: dict[int, Inventory] = {}
        try:
            for pid in unique_product_ids:
                locked_products[pid] = self._get_product(tenant_id, pid, for_update=True)
                locked_inventories[pid] = self._get_or_create_inventory(
                    tenant_id, data.store_id, pid, for_update=True
                )
        except OperationalError as exc:
            self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

        try:
            for item in data.items:
                product = locked_products[item.product_id]
                inventory = locked_inventories[item.product_id]

                counted = item.counted_quantity
                try:
                    counted_dec = validate_quantity_for_uom(
                        counted,
                        unit=getattr(product, "unit", "pcs"),
                        field_name="Counted quantity",
                        allow_zero=True,
                        max_decimal_places=3,
                        max_value=Decimal("10000"),
                    )
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc
                is_batch_tracked = bool(getattr(product, "track_batch", False))
                req_batch_id = getattr(item, "batch_id", None)
                req_batch_no = (
                    item.batch_number.strip()
                    if isinstance(getattr(item, "batch_number", None), str) and item.batch_number.strip()
                    else None
                )

                if is_batch_tracked:
                    if req_batch_id is not None or req_batch_no is not None:
                        q = self.db.query(ProductBatch).populate_existing().filter(
                            ProductBatch.tenant_id == tenant_id,
                            ProductBatch.store_id == data.store_id,
                            ProductBatch.product_id == product.id,
                            ProductBatch.variant_id.is_(None),
                        )
                        if req_batch_id is not None:
                            q = q.filter(ProductBatch.id == req_batch_id)
                        if req_batch_no is not None:
                            q = q.filter(ProductBatch.batch_number == req_batch_no)
                        target_batch = q.with_for_update().first()

                        if target_batch is None:
                            if req_batch_id is not None:
                                raise NotFoundException(
                                    f"Batch id={req_batch_id} not found for product '{product.name}' in store #{data.store_id}"
                                )
                            if counted_dec == Decimal("0"):
                                unchanged_count += 1
                                processed_items.append({
                                    "product_id": product.id,
                                    "product_name": product.name,
                                    "product_sku": product.sku,
                                    "batch_id": None,
                                    "batch_number": req_batch_no,
                                    "previous_stock": Decimal("0"),
                                    "counted_stock": Decimal("0"),
                                    "difference": Decimal("0"),
                                    "movement_type": None,
                                    "movement_reference": None,
                                })
                                continue

                            batch = self._increase_or_create_batch_for_adjustment(
                                tenant_id=tenant_id,
                                store_id=data.store_id,
                                product=product,
                                qty_dec=counted_dec,
                                batch_number=req_batch_no,
                                expiry_date=getattr(item, "expiry_date", None),
                                unit_cost=getattr(item, "unit_cost", None),
                            )
                            prev_agg = inventory.quantity
                            inventory.quantity += counted_dec
                            ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
                            reason_str = item.reason or "Bulk stocktaking adjustment (increase)"
                            if data.audit_reference:
                                reason_str = f"[{data.audit_reference}] {reason_str}"
                            movement = StockMovement(
                                tenant_id=tenant_id,
                                store_id=data.store_id,
                                product_id=product.id,
                                batch_id=batch.id,
                                movement_type=StockMovementType.ADJUSTMENT.value,
                                quantity=counted_dec,
                                previous_stock=prev_agg,
                                new_stock=inventory.quantity,
                                reference_id=ref_id,
                                reference_type=ref_str,
                                notes=reason_str[:255],
                                created_by=created_by,
                            )
                            self.db.add(movement)
                            adjusted_count += 1
                            net_quantity_change += counted
                            processed_items.append({
                                "product_id": product.id,
                                "product_name": product.name,
                                "product_sku": product.sku,
                                "batch_id": batch.id,
                                "batch_number": batch.batch_number,
                                "previous_stock": 0,
                                "counted_stock": counted,
                                "difference": counted,
                                "movement_type": "increase",
                                "movement_reference": ref_str,
                            })
                            continue

                        if not getattr(target_batch, "is_active", True):
                            raise AppException(
                                f"Batch '{target_batch.batch_number}' is inactive and cannot be adjusted.",
                                status_code=422,
                            )
                        prev_batch_rem = target_batch.remaining_quantity
                        diff_dec = counted_dec - prev_batch_rem
                        if diff_dec == Decimal("0"):
                            unchanged_count += 1
                            processed_items.append({
                                "product_id": product.id,
                                "product_name": product.name,
                                "product_sku": product.sku,
                                "batch_id": target_batch.id,
                                "batch_number": target_batch.batch_number,
                                "previous_stock": Decimal(str(prev_batch_rem)),
                                "counted_stock": counted_dec,
                                "difference": Decimal("0"),
                                "movement_type": None,
                                "movement_reference": None,
                            })
                            continue

                        if diff_dec > Decimal("0"):
                            batch = self._increase_or_create_batch_for_adjustment(
                                tenant_id=tenant_id,
                                store_id=data.store_id,
                                product=product,
                                qty_dec=diff_dec,
                                batch_id=target_batch.id,
                                batch_number=req_batch_no,
                                expiry_date=getattr(item, "expiry_date", None),
                                unit_cost=getattr(item, "unit_cost", None),
                            )
                            prev_agg = inventory.quantity
                            inventory.quantity += diff_dec
                            m_type = "increase"
                        else:
                            abs_diff = abs(diff_dec)
                            if inventory.quantity < abs_diff:
                                raise AppException(
                                    f"Insufficient aggregate stock for batch '{target_batch.batch_number}' decrease. "
                                    f"Available aggregate: {inventory.quantity}, decrease: {abs_diff}"
                                )
                            deducted = self._deduct_product_batches(
                                tenant_id=tenant_id,
                                store_id=data.store_id,
                                product=product,
                                qty_dec=abs_diff,
                                batch_id=target_batch.id,
                                batch_number=req_batch_no,
                                allow_expired=bool(getattr(item, "allow_expired", False)),
                            )
                            batch = deducted[0][0]
                            prev_agg = inventory.quantity
                            inventory.quantity -= abs_diff
                            m_type = "decrease"

                        ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
                        reason_str = item.reason or f"Bulk stocktaking adjustment ({m_type})"
                        if data.audit_reference:
                            reason_str = f"[{data.audit_reference}] {reason_str}"
                        movement = StockMovement(
                            tenant_id=tenant_id,
                            store_id=data.store_id,
                            product_id=product.id,
                            batch_id=batch.id,
                            movement_type=StockMovementType.ADJUSTMENT.value,
                            quantity=abs(diff_dec),
                            previous_stock=prev_agg,
                            new_stock=inventory.quantity,
                            reference_id=ref_id,
                            reference_type=ref_str,
                            notes=reason_str[:255],
                            created_by=created_by,
                        )
                        self.db.add(movement)
                        adjusted_count += 1
                        net_quantity_change += diff_dec
                        processed_items.append({
                            "product_id": product.id,
                            "product_name": product.name,
                            "product_sku": product.sku,
                            "batch_id": batch.id,
                            "batch_number": batch.batch_number,
                            "previous_stock": Decimal(str(prev_batch_rem)),
                            "counted_stock": counted_dec,
                            "difference": diff_dec,
                            "movement_type": m_type,
                            "movement_reference": ref_str,
                        })
                    else:
                        prev_stock_dec = inventory.quantity
                        diff_dec = counted_dec - prev_stock_dec
                        if diff_dec == Decimal("0"):
                            unchanged_count += 1
                            processed_items.append({
                                "product_id": product.id,
                                "product_name": product.name,
                                "product_sku": product.sku,
                                "batch_id": None,
                                "batch_number": None,
                                "previous_stock": Decimal(str(prev_stock_dec)),
                                "counted_stock": counted_dec,
                                "difference": Decimal("0"),
                                "movement_type": None,
                                "movement_reference": None,
                            })
                            continue
                        if diff_dec > Decimal("0"):
                            raise AppException(
                                f"Batch number or batch_id is required to increase stock during bulk adjustment of batch-tracked product '{product.name}'.",
                                status_code=422,
                            )

                        abs_diff = abs(diff_dec)
                        deductions = self._deduct_product_batches(
                            tenant_id=tenant_id,
                            store_id=data.store_id,
                            product=product,
                            qty_dec=abs_diff,
                            allow_expired=False,
                        )
                        inventory.quantity -= abs_diff
                        running_prev = prev_stock_dec
                        last_ref_str = None
                        for batch, take, _pr, _nr in deductions:
                            ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
                            last_ref_str = ref_str
                            running_new = running_prev - take
                            reason_str = item.reason or "Bulk stocktaking adjustment (decrease)"
                            if data.audit_reference:
                                reason_str = f"[{data.audit_reference}] {reason_str}"
                            movement = StockMovement(
                                tenant_id=tenant_id,
                                store_id=data.store_id,
                                product_id=product.id,
                                batch_id=batch.id,
                                movement_type=StockMovementType.ADJUSTMENT.value,
                                quantity=take,
                                previous_stock=running_prev,
                                new_stock=running_new,
                                reference_id=ref_id,
                                reference_type=ref_str,
                                notes=reason_str[:255],
                                created_by=created_by,
                            )
                            self.db.add(movement)
                            running_prev = running_new

                        adjusted_count += 1
                        net_quantity_change += diff_dec
                        processed_items.append({
                            "product_id": product.id,
                            "product_name": product.name,
                            "product_sku": product.sku,
                            "batch_id": deductions[-1][0].id if len(deductions) == 1 else None,
                            "batch_number": deductions[-1][0].batch_number if len(deductions) == 1 else None,
                            "previous_stock": Decimal(str(prev_stock_dec)),
                            "counted_stock": counted_dec,
                            "difference": diff_dec,
                            "movement_type": "decrease",
                            "movement_reference": last_ref_str,
                        })
                else:
                    self._assert_no_residual_active_batches(tenant_id, data.store_id, product)
                    prev_stock_dec = Decimal(str(inventory.quantity or 0))
                    diff_dec = counted_dec - prev_stock_dec

                    if diff_dec == Decimal("0"):
                        unchanged_count += 1
                        processed_items.append({
                            "product_id": product.id,
                            "product_name": product.name,
                            "product_sku": product.sku,
                            "batch_id": None,
                            "batch_number": None,
                            "previous_stock": Decimal(str(prev_stock_dec)),
                            "counted_stock": counted_dec,
                            "difference": Decimal("0"),
                            "movement_type": None,
                            "movement_reference": None,
                        })
                        continue

                    adjusted_count += 1
                    net_quantity_change += diff_dec
                    inventory.quantity = counted_dec

                    ref_id, ref_str = self._generate_movement_reference(tenant_id, "ADJ")
                    m_type = "increase" if diff_dec > Decimal("0") else "decrease"
                    reason_str = item.reason or f"Bulk stocktaking adjustment ({m_type})"
                    if data.audit_reference:
                        reason_str = f"[{data.audit_reference}] {reason_str}"

                    movement = StockMovement(
                        tenant_id=tenant_id,
                        store_id=data.store_id,
                        product_id=product.id,
                        movement_type=StockMovementType.ADJUSTMENT.value,
                        quantity=abs(diff_dec),
                        previous_stock=prev_stock_dec,
                        new_stock=counted_dec,
                        reference_id=ref_id,
                        reference_type=ref_str,
                        notes=reason_str[:255],
                        created_by=created_by,
                    )
                    self.db.add(movement)

                    processed_items.append({
                        "product_id": product.id,
                        "product_name": product.name,
                        "product_sku": product.sku,
                        "batch_id": None,
                        "batch_number": None,
                        "previous_stock": Decimal(str(prev_stock_dec)),
                        "counted_stock": counted_dec,
                        "difference": diff_dec,
                        "movement_type": m_type,
                        "movement_reference": ref_str,
                    })

            if commit:
                self.db.commit()
                cache_delete_pattern(f"inventory:{tenant_id}:*")
            else:
                self.db.flush()
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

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

    def execute_idempotent_write(
        self,
        *,
        tenant_id: int,
        store_id: Optional[int],
        endpoint: str,
        idempotency_key: Optional[str],
        payload_obj: BaseModel,
        response_model: type[BaseModel],
        created_by: Optional[int],
        operation_fn,
    ):
        """
        Execute a manual inventory write with crash-safe, single-transaction DB idempotency
        when an Idempotency-Key header is supplied.
        """
        if idempotency_key is None:
            return operation_fn(commit=True)

        clean_key = str(idempotency_key).strip()
        if not clean_key or len(clean_key) > 128:
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key must be between 1 and 128 non-whitespace characters",
            )

        canonical_payload = {
            "tenant_id": tenant_id,
            "store_id": store_id,
            "endpoint": endpoint,
            "payload": payload_obj.model_dump(mode="json"),
        }
        request_hash = hashlib.sha256(
            json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        try:
            claimed_record = InventoryIdempotencyRecord(
                tenant_id=tenant_id,
                store_id=store_id,
                endpoint=endpoint,
                idempotency_key=clean_key,
                request_hash=request_hash,
                status="in_progress",
                response_status_code=201,
                created_by=created_by,
            )
            try:
                self.db.add(claimed_record)
                self.db.flush()
            except IntegrityError:
                self.db.rollback()
                claimed_record = None
                existing = (
                    self.db.query(InventoryIdempotencyRecord)
                    .filter(
                        InventoryIdempotencyRecord.tenant_id == tenant_id,
                        InventoryIdempotencyRecord.endpoint == endpoint,
                        InventoryIdempotencyRecord.idempotency_key == clean_key,
                    )
                    .with_for_update()
                    .first()
                )
                if existing is None:
                    raise ConflictException("Idempotency-Key conflict; retry request")
                if existing.request_hash != request_hash:
                    raise ConflictException(
                        "Idempotency-Key has already been used with a different request payload"
                    )
                if existing.status == "completed" and existing.response_payload:
                    return response_model.model_validate_json(existing.response_payload)
                raise ConflictException("Request with this Idempotency-Key is currently in progress")

            result = operation_fn(commit=False)
            serialized = response_model.model_validate(result)
            claimed_record.status = "completed"
            claimed_record.response_payload = serialized.model_dump_json()
            self.db.flush()
            self.db.commit()
            cache_delete_pattern(f"inventory:{tenant_id}:*")
            return serialized
        except OperationalError as exc:
            self.db.rollback()
            self._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

