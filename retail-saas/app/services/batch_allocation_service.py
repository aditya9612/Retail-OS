from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, List, Optional

from sqlalchemy import case, or_, select
from sqlalchemy.orm import Session

from sqlalchemy.exc import DatabaseError, OperationalError

from app.constants import permissions
from app.core.exceptions import AppException, ForbiddenException, NotFoundException
from app.core.security import has_permission, is_tenant_wide_authorized
from app.models.inventory import Inventory, StockMovement
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.product_variant import ProductVariant
from app.utils.constants import StockMovementType


class InsufficientStockException(AppException):
    def __init__(self, detail: str = "Insufficient stock available for allocation"):
        super().__init__(detail=detail, status_code=400)


class ConcurrencyException(AppException):
    def __init__(self, detail: str = "Concurrency conflict: resource is locked or under concurrent modification"):
        super().__init__(detail=detail, status_code=409)


@dataclass
class BatchAllocationItem:
    batch_id: int
    batch_number: str
    allocated_quantity: Decimal
    unit_cost: Decimal
    expiry_date: Optional[date] = None
    remaining_quantity_after: Optional[Decimal] = None

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "batch_number": self.batch_number,
            "allocated_quantity": str(self.allocated_quantity),
            "unit_cost": str(self.unit_cost),
            "expiry_date": self.expiry_date.isoformat() if self.expiry_date else None,
            "remaining_quantity_after": str(self.remaining_quantity_after)
            if self.remaining_quantity_after is not None
            else None,
        }


@dataclass
class BatchAllocationResult:
    tenant_id: int
    store_id: int
    product_id: int
    variant_id: Optional[int]
    requested_quantity: Decimal
    allocated_quantity: Decimal
    allocations: List[BatchAllocationItem] = field(default_factory=list)
    strategy_used: str = "FIFO"

    def to_dict(self) -> dict:
        return {
            "tenant_id": self.tenant_id,
            "store_id": self.store_id,
            "product_id": self.product_id,
            "variant_id": self.variant_id,
            "requested_quantity": str(self.requested_quantity),
            "allocated_quantity": str(self.allocated_quantity),
            "strategy_used": self.strategy_used,
            "allocations": [a.to_dict() for a in self.allocations],
        }


class BatchAllocationService:
    def __init__(self, db: Session, user: Optional[Any] = None):
        self.db = db
        self.user = user

    # -------------------------------------------------------------------------
    # Isolation and Security Helpers
    # -------------------------------------------------------------------------
    def _check_permission(self, permission: str) -> None:
        if not self.user:
            return
        perms = getattr(self.user.role, "permissions", []) if getattr(self.user, "role", None) else []
        if is_tenant_wide_authorized(self.user, self.db) or has_permission(perms, permission):
            return
        raise ForbiddenException(f"Missing permission: {permission}")

    def _validate_tenant(self, tenant_id: int) -> None:
        if self.user and getattr(self.user, "tenant_id", None) is not None:
            if self.user.tenant_id != tenant_id:
                raise ForbiddenException("Tenant mismatch")

    def _ensure_product(self, product_id: int, tenant_id: int) -> Product:
        product = self.db.get(Product, product_id)
        if not product or product.tenant_id != tenant_id:
            raise NotFoundException("Product not found or tenant mismatch")
        return product

    def _ensure_variant(
        self, variant_id: Optional[int], product_id: int, tenant_id: int
    ) -> Optional[ProductVariant]:
        if variant_id is None:
            return None
        variant = self.db.get(ProductVariant, variant_id)
        if not variant or variant.product_id != product_id or variant.tenant_id != tenant_id:
            raise NotFoundException("Variant not found or does not belong to product/tenant")
        return variant

    def _determine_strategy(
        self, product: Product, requested_strategy: Optional[str] = "AUTO"
    ) -> str:
        strat = (requested_strategy or "AUTO").upper()
        if strat == "AUTO":
            if getattr(product, "track_expiry", False):
                return "FEFO"
            return "FIFO"
        if strat in ("FIFO", "FEFO"):
            return strat
        raise AppException(f"Unsupported allocation strategy: {requested_strategy}")

    # -------------------------------------------------------------------------
    # Batch Query Builder
    # -------------------------------------------------------------------------
    def _get_eligible_batches_query(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        variant_id: Optional[int],
        strategy: str,
        for_update: bool = False,
    ):
        today = date.today()
        conditions = [
            ProductBatch.tenant_id == tenant_id,
            ProductBatch.store_id == store_id,
            ProductBatch.product_id == product_id,
            ProductBatch.is_active.is_(True),
            ProductBatch.remaining_quantity > 0,
            # Expired batches MUST NOT be allocated under any strategy
            or_(ProductBatch.expiry_date.is_(None), ProductBatch.expiry_date >= today),
        ]

        # Strict variant isolation: no silent fallback to product-level batches
        if variant_id is not None:
            conditions.append(ProductBatch.variant_id == variant_id)
        else:
            conditions.append(ProductBatch.variant_id.is_(None))

        stmt = select(ProductBatch).where(*conditions)

        if strategy == "FEFO":
            # 1. Earliest valid expiry date
            # 2. No-expiry batches after dated batches
            # 3. created_at ASC
            # 4. id ASC
            stmt = stmt.order_by(
                case((ProductBatch.expiry_date.is_(None), 1), else_=0).asc(),
                ProductBatch.expiry_date.asc(),
                ProductBatch.created_at.asc(),
                ProductBatch.id.asc(),
            )
        else:  # FIFO
            # 1. created_at ASC
            # 2. id ASC
            stmt = stmt.order_by(
                ProductBatch.created_at.asc(),
                ProductBatch.id.asc(),
            )

        if for_update:
            stmt = stmt.with_for_update()

        return stmt

    # -------------------------------------------------------------------------
    # Inventory Mirror Synchronization
    # -------------------------------------------------------------------------
    def _sync_inventory_batch_mirror(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        batch: ProductBatch,
        for_update: bool = True,
    ) -> Inventory:
        stmt = select(Inventory).where(
            Inventory.tenant_id == tenant_id,
            Inventory.store_id == store_id,
            Inventory.product_id == product_id,
            Inventory.batch_id == batch.id,
        )
        if for_update:
            stmt = stmt.with_for_update()

        inv = self.db.execute(stmt).scalar_one_or_none()
        if inv:
            inv.quantity = batch.remaining_quantity
        else:
            inv = Inventory(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product_id,
                batch_id=batch.id,
                quantity=batch.remaining_quantity,
            )
            self.db.add(inv)
        self.db.flush()
        return inv

    # -------------------------------------------------------------------------
    # Public Core API
    # -------------------------------------------------------------------------
    def preview_allocation(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        requested_quantity: Decimal,
        variant_id: Optional[int] = None,
        strategy: Optional[str] = "AUTO",
    ) -> BatchAllocationResult:
        """Lock-free, read-only preview of batch allocation."""
        self._check_permission(permissions.BATCHES_READ)
        self._validate_tenant(tenant_id)

        if not isinstance(requested_quantity, Decimal):
            requested_quantity = Decimal(str(requested_quantity))
        if requested_quantity <= Decimal("0"):
            raise AppException("Requested quantity must be greater than zero")

        product = self._ensure_product(product_id, tenant_id)
        self._ensure_variant(variant_id, product_id, tenant_id)

        active_strategy = self._determine_strategy(product, strategy)

        # Lock-free query
        stmt = self._get_eligible_batches_query(
            tenant_id=tenant_id,
            store_id=store_id,
            product_id=product_id,
            variant_id=variant_id,
            strategy=active_strategy,
            for_update=False,
        )
        batches = self.db.execute(stmt).scalars().all()

        allocations: List[BatchAllocationItem] = []
        remaining_needed = requested_quantity
        total_allocated = Decimal("0")

        for batch in batches:
            if remaining_needed <= Decimal("0"):
                break
            to_alloc = min(batch.remaining_quantity, remaining_needed)
            allocations.append(
                BatchAllocationItem(
                    batch_id=batch.id,
                    batch_number=batch.batch_number,
                    allocated_quantity=to_alloc,
                    unit_cost=batch.unit_cost,
                    expiry_date=batch.expiry_date,
                    remaining_quantity_after=batch.remaining_quantity - to_alloc,
                )
            )
            remaining_needed -= to_alloc
            total_allocated += to_alloc

        if remaining_needed > Decimal("0"):
            raise InsufficientStockException(
                f"Insufficient stock for product {product_id}. "
                f"Requested: {requested_quantity}, Available: {total_allocated}"
            )

        return BatchAllocationResult(
            tenant_id=tenant_id,
            store_id=store_id,
            product_id=product_id,
            variant_id=variant_id,
            requested_quantity=requested_quantity,
            allocated_quantity=total_allocated,
            allocations=allocations,
            strategy_used=active_strategy,
        )

    def allocate(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        requested_quantity: Decimal,
        variant_id: Optional[int] = None,
        strategy: Optional[str] = "AUTO",
        notes: Optional[str] = None,
        reference_id: Optional[int] = None,
        reference_type: Optional[str] = None,
        commit: bool = False,
        created_by: Optional[int] = None,
    ) -> BatchAllocationResult:
        """Atomically allocate stock from product batches using row locks."""
        self._check_permission(permissions.BATCHES_WRITE)
        self._validate_tenant(tenant_id)

        if not isinstance(requested_quantity, Decimal):
            requested_quantity = Decimal(str(requested_quantity))
        if requested_quantity <= Decimal("0"):
            raise AppException("Requested quantity must be greater than zero")

        product = self._ensure_product(product_id, tenant_id)
        self._ensure_variant(variant_id, product_id, tenant_id)

        active_strategy = self._determine_strategy(product, strategy)

        # Atomic execution protected by savepoint
        try:
            with self.db.begin_nested():
                # Strict global lock order: Product -> Canonical Inventory (batch_id IS NULL) -> ProductBatch -> Mirror Inventory
                self.db.execute(
                    select(Product)
                    .where(
                        Product.id == product_id,
                        Product.tenant_id == tenant_id,
                    )
                    .with_for_update()
                ).scalar_one_or_none()

                agg_inv = self.db.execute(
                    select(Inventory)
                    .where(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == store_id,
                        Inventory.product_id == product_id,
                        Inventory.batch_id.is_(None),
                    )
                    .order_by(Inventory.id.asc())
                    .with_for_update()
                ).scalar_one_or_none()

                if agg_inv is not None and agg_inv.quantity < requested_quantity:
                    raise InsufficientStockException(
                        f"Insufficient stock for product {product_id}. "
                        f"Requested: {requested_quantity}, Available: {agg_inv.quantity}"
                    )

                stmt = self._get_eligible_batches_query(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    product_id=product_id,
                    variant_id=variant_id,
                    strategy=active_strategy,
                    for_update=True,
                )
                batches = self.db.execute(stmt).scalars().all()

                total_available = sum((b.remaining_quantity for b in batches), Decimal("0"))
                if total_available < requested_quantity:
                    raise InsufficientStockException(
                        f"Insufficient stock for product {product_id}. "
                        f"Requested: {requested_quantity}, Available: {total_available}"
                    )

                allocations: List[BatchAllocationItem] = []
                remaining_needed = requested_quantity

                for batch in batches:
                    if remaining_needed <= Decimal("0"):
                        break

                    to_alloc = min(batch.remaining_quantity, remaining_needed)
                    # CRITICAL: Mutate only remaining_quantity; never touch batch.quantity!
                    batch.remaining_quantity -= to_alloc
                    remaining_needed -= to_alloc

                    # Synchronize Inventory batch mirror
                    self._sync_inventory_batch_mirror(
                        tenant_id=tenant_id,
                        store_id=store_id,
                        product_id=product_id,
                        batch=batch,
                        for_update=True,
                    )

                    # Record StockMovement
                    movement = StockMovement(
                        tenant_id=tenant_id,
                        store_id=store_id,
                        product_id=product_id,
                        batch_id=batch.id,
                        movement_type=StockMovementType.ALLOCATION.value,
                        quantity=to_alloc,
                        previous_stock=batch.remaining_quantity + to_alloc,
                        new_stock=batch.remaining_quantity,
                        reference_id=reference_id,
                        reference_type=reference_type or "ALLOCATION",
                        notes=notes or f"Batch allocation for batch {batch.batch_number}",
                        created_by=(
                            created_by
                            if created_by is not None
                            else (getattr(self.user, "id", None) if self.user else None)
                        ),
                    )
                    self.db.add(movement)

                    allocations.append(
                        BatchAllocationItem(
                            batch_id=batch.id,
                            batch_number=batch.batch_number,
                            allocated_quantity=to_alloc,
                            unit_cost=batch.unit_cost,
                            expiry_date=batch.expiry_date,
                            remaining_quantity_after=batch.remaining_quantity,
                        )
                    )

                if remaining_needed > Decimal("0"):
                    raise InsufficientStockException(
                        f"Could not satisfy requested allocation quantity. Remaining needed: {remaining_needed}"
                    )

                if agg_inv is not None:
                    agg_inv.quantity -= requested_quantity

                self.db.flush()

            if commit:
                self.db.commit()

            return BatchAllocationResult(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product_id,
                variant_id=variant_id,
                requested_quantity=requested_quantity,
                allocated_quantity=requested_quantity,
                allocations=allocations,
                strategy_used=active_strategy,
            )
        except AppException:
            raise
        except (OperationalError, DatabaseError) as e:
            seen: set[int] = set()
            queue: list[Optional[BaseException]] = [e]
            while queue:
                curr = queue.pop(0)
                if curr is None or id(curr) in seen:
                    continue
                seen.add(id(curr))
                orig = getattr(curr, "orig", curr)
                errno = getattr(orig, "errno", None)
                if errno is None and getattr(orig, "args", None) and isinstance(orig.args[0], int):
                    errno = orig.args[0]
                if errno in (1205, 1213):
                    raise ConcurrencyException("Resource is locked by another transaction. Please retry.") from e
                err_msg = str(curr).lower()
                if "deadlock" in err_msg or "lock wait timeout" in err_msg:
                    raise ConcurrencyException("Resource is locked by another transaction. Please retry.") from e
                queue.extend([getattr(curr, "__cause__", None), getattr(curr, "__context__", None)])
            raise AppException(f"Database error during allocation: {str(e)}") from e
        except Exception as e:
            raise AppException(f"Unexpected error during allocation: {str(e)}") from e

    def restore_batch_allocation(
        self,
        *,
        tenant_id: int,
        store_id: int,
        order_item_id: int,
        quantity_to_restore: Decimal,
        condition: str = "sellable",
        reference_id: Optional[int] = None,
        reference_type: Optional[str] = "RETURN",
        notes: Optional[str] = None,
        commit: bool = False,
        created_by: Optional[int] = None,
    ) -> List[dict]:
        """
        Atomically restores eligible returned quantity back to original batch allocations.
        Ensures:
        - ProductBatch.quantity is NEVER altered.
        - ProductBatch.remaining_quantity <= ProductBatch.quantity.
        - OrderItemBatchAllocation.returned_quantity <= OrderItemBatchAllocation.quantity.
        - Damaged or expired goods NEVER increment saleable inventory or batch remaining_quantity.
        - Aggregate Inventory quantity is incremented consistently for saleable returns.
        - Consistent row locking with with_for_update().
        """
        self._validate_tenant(tenant_id)
        if not isinstance(quantity_to_restore, Decimal):
            quantity_to_restore = Decimal(str(quantity_to_restore))
        if quantity_to_restore <= Decimal("0"):
            raise AppException("Quantity to restore must be greater than zero")

        from app.models.order_item_batch_allocation import OrderItemBatchAllocation

        # 1. Row-lock all batch allocation records for this order item in consistent ID order
        stmt = (
            select(OrderItemBatchAllocation)
            .where(OrderItemBatchAllocation.order_item_id == order_item_id)
            .order_by(OrderItemBatchAllocation.id.asc())
            .with_for_update()
        )
        allocations = self.db.execute(stmt).scalars().all()

        if not allocations:
            return []

        # Check total remaining returnable quantity across allocations
        total_alloc_qty = sum((a.quantity for a in allocations), Decimal("0"))
        total_already_returned = sum(
            (getattr(a, "returned_quantity", None) or Decimal("0") for a in allocations),
            Decimal("0"),
        )
        total_returnable = total_alloc_qty - total_already_returned

        if quantity_to_restore > total_returnable:
            raise AppException(
                f"Requested return quantity ({quantity_to_restore}) exceeds remaining allocated batch quantity ({total_returnable})"
            )

        restored_records: List[dict] = []
        remaining_needed = quantity_to_restore
        is_sellable = condition.lower() == "sellable"
        today = date.today()

        total_avail_on_allocs = sum(
            (alloc.quantity - (getattr(alloc, "returned_quantity", None) or Decimal("0")) for alloc in allocations),
            Decimal("0"),
        )
        if quantity_to_restore > total_avail_on_allocs:
            raise AppException(
                f"Requested return quantity ({quantity_to_restore}) exceeds available unreturned batch allocations ({total_avail_on_allocs})"
            )

        # Lock Product and canonical aggregate Inventory (batch_id IS NULL) BEFORE locking ProductBatch rows
        from app.models.order_item import OrderItem

        actor_id = created_by if created_by is not None else (getattr(self.user, "id", None) if self.user else None)
        order_item_row = self.db.get(OrderItem, order_item_id)
        if order_item_row is not None:
            target_product_ids = [order_item_row.product_id]
        else:
            batch_id_set = sorted({a.batch_id for a in allocations})
            target_product_ids = sorted(
                pid
                for pid in self.db.execute(
                    select(ProductBatch.product_id)
                    .where(ProductBatch.id.in_(batch_id_set))
                    .distinct()
                ).scalars().all()
            )

        agg_inv_by_product: dict[int, Inventory] = {}
        for pid in target_product_ids:
            self.db.execute(
                select(Product)
                .where(Product.id == pid, Product.tenant_id == tenant_id)
                .with_for_update()
            ).scalar_one_or_none()
            agg_row = self.db.execute(
                select(Inventory)
                .where(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store_id,
                    Inventory.product_id == pid,
                    Inventory.batch_id.is_(None),
                )
                .order_by(Inventory.id.asc())
                .with_for_update()
            ).scalar_one_or_none()
            if agg_row is not None:
                agg_inv_by_product[pid] = agg_row

        # Pre-lock all involved ProductBatch rows in deterministic ascending batch.id order
        distinct_batch_ids = sorted({a.batch_id for a in allocations})
        locked_batches_by_id: dict[int, ProductBatch] = {}
        for bid in distinct_batch_ids:
            batch_row = self.db.execute(
                select(ProductBatch)
                .where(ProductBatch.id == bid)
                .with_for_update()
            ).scalar_one_or_none()
            if batch_row is not None:
                locked_batches_by_id[bid] = batch_row

        # Reverse allocations in reverse order (LIFO accounting reversal of FIFO allocations)
        allocations_to_process = sorted(allocations, key=lambda a: a.id, reverse=True)

        for alloc in allocations_to_process:
            if remaining_needed <= Decimal("0"):
                break

            current_returned = getattr(alloc, "returned_quantity", None) or Decimal("0")
            avail_on_alloc = alloc.quantity - current_returned
            if avail_on_alloc <= Decimal("0"):
                continue

            to_restore = min(avail_on_alloc, remaining_needed)

            batch = locked_batches_by_id.get(alloc.batch_id)
            if not batch:
                raise NotFoundException(f"Product batch {alloc.batch_id} not found")

            # Update allocation returned_quantity
            alloc.returned_quantity = current_returned + to_restore

            # Determine whether batch is physically sellable
            is_expired = batch.expiry_date and batch.expiry_date < today
            can_restock_to_saleable = is_sellable and not is_expired

            if can_restock_to_saleable:
                # Invariant: remaining_quantity + to_restore <= quantity (reject instead of silent capping)
                if batch.remaining_quantity + to_restore > batch.quantity:
                    raise AppException(
                        f"Batch restoration exceeds lot capacity for batch {batch.batch_number}: "
                        f"current remaining {batch.remaining_quantity} + to_restore {to_restore} > lot capacity {batch.quantity}"
                    )
                prev_rem = batch.remaining_quantity
                batch.remaining_quantity = batch.remaining_quantity + to_restore
                new_rem = batch.remaining_quantity

                # Sync inventory batch mirror
                self._sync_inventory_batch_mirror(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    product_id=batch.product_id,
                    batch=batch,
                    for_update=True,
                )

                agg_inv = agg_inv_by_product.get(batch.product_id)
                if agg_inv is not None:
                    agg_inv.quantity += to_restore

                # Record StockMovement as RETURN
                movement = StockMovement(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    product_id=batch.product_id,
                    batch_id=batch.id,
                    movement_type=StockMovementType.RETURN.value,
                    quantity=to_restore,
                    previous_stock=prev_rem,
                    new_stock=new_rem,
                    reference_id=reference_id,
                    reference_type=reference_type or "RETURN",
                    notes=notes or f"Restocked batch {batch.batch_number} from return",
                    created_by=actor_id,
                )
                self.db.add(movement)
            else:
                # Damaged or Expired: do NOT increment batch remaining_quantity or saleable stock
                note_text = notes or f"Return of {to_restore} {condition} goods for batch {batch.batch_number} - zero saleable stock added"
                if condition.lower() not in note_text.lower():
                    note_text = f"{note_text} [{condition}: {to_restore} units write-off] - zero saleable stock added"
                movement = StockMovement(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    product_id=batch.product_id,
                    batch_id=batch.id,
                    movement_type=StockMovementType.ADJUSTMENT.value,
                    quantity=Decimal("0.0000"),
                    previous_stock=batch.remaining_quantity,
                    new_stock=batch.remaining_quantity,
                    reference_id=reference_id,
                    reference_type=reference_type or "RETURN_DAMAGED",
                    notes=note_text,
                    created_by=actor_id,
                )
                self.db.add(movement)

            remaining_needed -= to_restore
            restored_records.append(
                {
                    "batch_id": batch.id,
                    "batch_number": batch.batch_number,
                    "restored_quantity": str(to_restore),
                    "is_restocked_saleable": can_restock_to_saleable,
                    "condition": condition,
                    "remaining_quantity_after": str(batch.remaining_quantity),
                }
            )

        if remaining_needed > Decimal("0"):
            raise AppException(
                f"Unable to restore full return quantity from available batch allocations (unallocated remainder: {remaining_needed})"
            )

        self.db.flush()
        if commit:
            self.db.commit()

        return restored_records
