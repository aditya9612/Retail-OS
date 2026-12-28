import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import io
import secrets
from typing import Any, Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.core.exceptions import AppException, BadRequestException, ConflictException, NotFoundException
from app.models.inventory import Inventory, StockMovement
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.purchase_order import (
    PurchaseOrder,
    PurchaseOrderItem,
)
from app.models.purchase_order_return import (
    PurchaseOrderReturn,
    PurchaseOrderReturnItem,
)
from app.models.store import Store
from app.models.supplier import Supplier
from app.models.warehouse import Warehouse
from app.repositories.purchase_order_return_repo import (
    PurchaseOrderReturnRepository,
)
from app.schemas.inventory import StockOutRequest
from app.schemas.purchase_order_return import (
    PurchaseOrderReturnCreate,
    PurchaseOrderReturnStatusUpdate,
    PurchaseOrderReturnUpdate,
)
from app.services.batch_allocation_service import BatchAllocationService
from app.services.inventory_service import InventoryService
from app.utils.constants import StockMovementType
from app.utils.helpers import cache_delete_pattern
from app.utils.validators import validate_quantity_for_uom


class PurchaseOrderReturnService:

    def __init__(self, db: Session):
        self.db = db
        self.repo = PurchaseOrderReturnRepository(db)

    def _enforce_return_store_access(
        self,
        purchase_order_return: PurchaseOrderReturn,
        user=None,
    ) -> None:
        if user is None:
            return
        from app.core.security import enforce_single_store_access

        por_store_id = (
            purchase_order_return.store_id
            or (
                purchase_order_return.purchase_order.store_id
                if getattr(purchase_order_return, "purchase_order", None)
                else None
            )
            or (
                purchase_order_return.warehouse.store_id
                if getattr(purchase_order_return, "warehouse", None)
                else None
            )
        )
        enforce_single_store_access(
            self.db,
            user,
            por_store_id,
            cross_store_msg="Access denied: purchase order return belongs to another store",
            not_found_msg="Purchase Order Return not found",
        )

    def _resolve_authorized_return(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
        por: Optional[PurchaseOrderReturn] = None,
    ) -> PurchaseOrderReturn:
        if user is not None and user.tenant_id is not None and int(user.tenant_id) != int(tenant_id):
            raise NotFoundException("Purchase Order Return not found")
        if por is None or por.id != return_id or por.tenant_id != tenant_id:
            return self.get_return(tenant_id, return_id, user=user)
        self._enforce_return_store_access(por, user=user)
        return por

    def _get_return(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
    ) -> PurchaseOrderReturn:
        if return_id <= 0:
            raise NotFoundException("Purchase Order Return not found")

        purchase_order_return = self.repo.get_by_id(
            return_id,
            tenant_id,
        )

        if not purchase_order_return:
            raise NotFoundException("Purchase Order Return not found")

        self._enforce_return_store_access(purchase_order_return, user=user)

        return purchase_order_return

    def _get_purchase_order(
        self,
        tenant_id: int,
        purchase_order_id: int,
    ) -> PurchaseOrder:
        if purchase_order_id <= 0:
            raise NotFoundException("Purchase Order not found")

        purchase_order = (
            self.db.query(PurchaseOrder)
            .filter(
                PurchaseOrder.id == purchase_order_id,
                PurchaseOrder.tenant_id == tenant_id,
            )
            .first()
        )

        if not purchase_order:
            raise NotFoundException("Purchase Order not found")

        return purchase_order

    def _resolve_target_store_id(
        self,
        tenant_id: int,
        por: PurchaseOrderReturn,
        po: PurchaseOrder,
    ) -> int:
        """Determines origin store_id for stock-out deduction."""
        if por.store_id:
            return por.store_id

        if po.store_id:
            return po.store_id

        target_wh_id = por.warehouse_id or getattr(po, "warehouse_id", None)
        if target_wh_id:
            wh = (
                self.db.query(Warehouse)
                .filter(Warehouse.id == target_wh_id, Warehouse.tenant_id == tenant_id)
                .first()
            )
            if wh and wh.store_id:
                return wh.store_id

        main_store = (
            self.db.query(Store)
            .filter(Store.tenant_id == tenant_id, Store.is_active == True)
            .order_by(Store.is_main.desc(), Store.id.asc())
            .first()
        )
        if main_store:
            return main_store.id

        raise ConflictException("No active store or warehouse facility found for inventory deduction")

    def create_return(
        self,
        tenant_id: int,
        data: PurchaseOrderReturnCreate,
        user_id: Optional[int] = None,
        user=None,
    ) -> PurchaseOrderReturn:
        purchase_order = self._get_purchase_order(
            tenant_id,
            data.purchase_order_id,
        )
        if user is not None:
            from app.core.security import resolve_authorized_store_id

            po_wh_store = None
            target_wh = data.warehouse_id or getattr(purchase_order, "warehouse_id", None)
            if target_wh:
                wh_obj = self.db.query(Warehouse).filter(Warehouse.id == target_wh, Warehouse.tenant_id == tenant_id).first()
                if data.warehouse_id and not wh_obj:
                    raise NotFoundException("Warehouse not found")
                po_wh_store = wh_obj.store_id if wh_obj else None
            if (
                data.store_id is not None
                and purchase_order.store_id is not None
                and data.store_id != purchase_order.store_id
            ):
                raise ConflictException("Selected store_id does not match purchase order's store")
            candidate_store = data.store_id if data.store_id is not None else (purchase_order.store_id or po_wh_store)
            resolved = resolve_authorized_store_id(
                self.db,
                user,
                candidate_store,
                allow_tenant_default=False,
                require_active=False,
                allow_unscoped_if_tenant_wide=bool(target_wh),
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create return for another store",
                not_found_msg="Store not found",
            )
            if data.store_id is None and resolved is not None:
                data.store_id = resolved

        # 1. Allow returning from received OR partially_received purchase orders
        if purchase_order.status not in {"received", "partially_received"}:
            raise ConflictException(
                f"Cannot create return for purchase order #{purchase_order.order_number} in '{purchase_order.status}' status. "
                "Only received or partially received purchase orders can have returns initiated."
            )

        return_item_ids = {
            item.purchase_order_item_id
            for item in data.items
        }

        po_items = (
            self.db.query(PurchaseOrderItem)
            .filter(
                PurchaseOrderItem.po_id == purchase_order.id,
                PurchaseOrderItem.id.in_(return_item_ids),
            )
            .all()
        )

        if len(po_items) != len(return_item_ids):
            raise NotFoundException("One or more Purchase Order Items not found")

        po_item_map = {item.id: item for item in po_items}

        # 2. Calculate quantities already returned across non-rejected returns
        existing_return_items = (
            self.db.query(PurchaseOrderReturnItem)
            .join(
                PurchaseOrderReturn,
                PurchaseOrderReturn.id == PurchaseOrderReturnItem.purchase_order_return_id,
            )
            .filter(
                PurchaseOrderReturn.tenant_id == tenant_id,
                PurchaseOrderReturn.purchase_order_id == purchase_order.id,
                PurchaseOrderReturn.status.in_({"requested", "approved", "completed"}),
                PurchaseOrderReturnItem.purchase_order_item_id.in_(return_item_ids),
            )
            .all()
        )

        already_returned = {}
        for return_item in existing_return_items:
            already_returned[return_item.purchase_order_item_id] = (
                already_returned.get(return_item.purchase_order_item_id, Decimal("0")) + Decimal(str(return_item.quantity or 0))
            )

        # 3. Generate unique return number and debit note number
        timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
        suffix = secrets.token_hex(2).upper()
        return_number = f"POR-{timestamp}-{suffix}"
        debit_note = data.debit_note_number or f"DN-{timestamp}-{suffix}"

        # Resolve location
        target_store_id = data.store_id or purchase_order.store_id
        target_wh_id = data.warehouse_id or getattr(purchase_order, "warehouse_id", None)

        purchase_order_return = PurchaseOrderReturn(
            tenant_id=tenant_id,
            return_number=return_number,
            debit_note_number=debit_note,
            purchase_order_id=purchase_order.id,
            supplier_id=purchase_order.supplier_id,
            store_id=target_store_id,
            warehouse_id=target_wh_id,
            reason=data.reason,
            remarks=getattr(data, "remarks", None),
            status="requested",
            total_amount=Decimal("0.00"),
            created_by_id=user_id,
        )

        total_amount = Decimal("0.00")

        # 4. Check return quantities against received_quantity (NEVER unreceived order quantity)
        for data_item in data.items:
            po_item = po_item_map[data_item.purchase_order_item_id]
            prod_obj = po_item.product or (
                self.db.query(Product)
                .filter(Product.id == po_item.product_id, Product.tenant_id == tenant_id)
                .first()
            )
            try:
                ret_qty_dec = validate_quantity_for_uom(
                    data_item.quantity,
                    unit=getattr(prod_obj, "unit", "pcs") if prod_obj else "pcs",
                    field_name=f"Return quantity (product {po_item.product_id})",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("100000"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

            already_ret = already_returned.get(po_item.id, Decimal("0"))
            received_qty = Decimal(str(po_item.received_quantity or 0))

            remaining_returnable = max(Decimal("0"), received_qty - already_ret)

            if remaining_returnable <= Decimal("0"):
                raise ConflictException(
                    f"Item #{po_item.id} (Product #{po_item.product_id}) has no returnable stock remaining. "
                    f"Total Received: {received_qty}, Already Returned: {already_ret}."
                )

            if ret_qty_dec > remaining_returnable:
                raise ConflictException(
                    f"Return quantity ({ret_qty_dec}) for Purchase Order Item #{po_item.id} "
                    f"cannot exceed remaining returnable quantity ({remaining_returnable})."
                )

            unit_cost = po_item.unit_price or po_item.unit_cost or Decimal("0.00")
            item_total = (ret_qty_dec * unit_cost).quantize(Decimal("0.01"))

            purchase_order_return.items.append(
                PurchaseOrderReturnItem(
                    purchase_order_item_id=po_item.id,
                    product_id=po_item.product_id,
                    quantity=ret_qty_dec,
                    unit_price=unit_cost,
                    total=item_total,
                    batch_number=data_item.batch_number,
                    item_reason=data_item.item_reason or data.reason,
                )
            )

            total_amount += item_total

        if total_amount <= Decimal("0.00"):
            raise ConflictException("Return amount must be greater than zero")

        purchase_order_return.total_amount = total_amount

        return self.repo.create(purchase_order_return)

    def list_returns(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        purchase_order_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        store_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        status: Optional[str] = None,
        from_date: Optional[date | datetime] = None,
        to_date: Optional[date | datetime] = None,
        search: Optional[str] = None,
        user=None,
    ) -> list[PurchaseOrderReturn]:
        if user is not None:
            from app.core.security import resolve_effective_store_id

            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view purchase order returns for another store",
            )
        if page < 1:
            page = 1
        if page_size < 1:
            page_size = 20
        if page_size > 100:
            page_size = 100

        skip = (page - 1) * page_size

        return self.repo.list_returns(
            tenant_id=tenant_id,
            skip=skip,
            limit=page_size,
            purchase_order_id=purchase_order_id,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            status=status,
            from_date=from_date,
            to_date=to_date,
            search=search,
        )

    def list_returns_with_counts(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        purchase_order_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        store_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        status: Optional[str] = None,
        from_date: Optional[date | datetime] = None,
        to_date: Optional[date | datetime] = None,
        search: Optional[str] = None,
        user=None,
    ) -> dict:
        from sqlalchemy import or_
        from app.models.purchase_order import PurchaseOrder
        from app.models.purchase_order_return import PurchaseOrderReturn
        from app.utils.pagination import compute_total_pages, count_by_status

        if user is not None:
            from app.core.security import resolve_effective_store_id

            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view purchase order returns for another store",
            )
        items = self.list_returns(
            tenant_id=tenant_id,
            page=page,
            page_size=page_size,
            purchase_order_id=purchase_order_id,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            status=status,
            from_date=from_date,
            to_date=to_date,
            search=search,
        )
        total = self.count_returns(
            tenant_id=tenant_id,
            purchase_order_id=purchase_order_id,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            status=status,
            from_date=from_date,
            to_date=to_date,
            search=search,
        )
        extra = (
            [or_(PurchaseOrderReturn.store_id == store_id, PurchaseOrder.store_id == store_id)]
            if store_id is not None
            else None
        )
        joins = (
            [(PurchaseOrder, PurchaseOrder.id == PurchaseOrderReturn.purchase_order_id)]
            if store_id is not None
            else None
        )
        counts = count_by_status(
            self.db,
            PurchaseOrderReturn,
            tenant_id,
            PurchaseOrderReturn.status,
            statuses=("requested", "approved", "completed", "rejected"),
            extra_filters=extra,
            joins=joins,
        )
        return {
            "success": True,
            "message": "Purchase order returns retrieved successfully" if items else "No purchase order returns found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": counts,
        }

    def count_returns(
        self,
        tenant_id: int,
        purchase_order_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        store_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        status: Optional[str] = None,
        from_date: Optional[date | datetime] = None,
        to_date: Optional[date | datetime] = None,
        search: Optional[str] = None,
    ) -> int:
        return self.repo.count_returns(
            tenant_id=tenant_id,
            purchase_order_id=purchase_order_id,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            status=status,
            from_date=from_date,
            to_date=to_date,
            search=search,
        )

    def get_return(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
    ) -> PurchaseOrderReturn:
        return self._get_return(
            tenant_id,
            return_id,
            user=user,
        )

    def get_by_number(
        self,
        tenant_id: int,
        return_number: str,
        user=None,
    ) -> PurchaseOrderReturn:
        por = self.repo.get_by_number(
            return_number=return_number,
            tenant_id=tenant_id,
        )
        if not por:
            raise NotFoundException(f"Purchase order return '{return_number}' not found")
        if user is not None:
            from app.core.security import enforce_single_store_access

            por_store_id = (
                por.store_id
                or (por.purchase_order.store_id if getattr(por, "purchase_order", None) else None)
                or (por.warehouse.store_id if getattr(por, "warehouse", None) else None)
            )
            enforce_single_store_access(
                self.db,
                user,
                por_store_id,
                cross_store_msg="Access denied: purchase order return belongs to another store",
                not_found_msg=f"Purchase order return '{return_number}' not found",
            )
        return por

    def update_return(
        self,
        tenant_id: int,
        return_id: int,
        data: PurchaseOrderReturnUpdate,
        user=None,
    ) -> PurchaseOrderReturn:
        purchase_order_return = self._get_return(
            tenant_id,
            return_id,
            user=user,
        )

        if purchase_order_return.status != "requested":
            raise ConflictException("Only requested returns can be updated")

        if data.reason is not None:
            purchase_order_return.reason = data.reason

        if getattr(data, "remarks", None) is not None:
            purchase_order_return.remarks = data.remarks

        if data.debit_note_number is not None:
            purchase_order_return.debit_note_number = data.debit_note_number

        # Update items if provided in requested state
        if data.items is not None:
            po = purchase_order_return.purchase_order
            po_items = {it.id: it for it in po.items}
            purchase_order_return.items.clear()
            total_amount = Decimal("0.00")

            for data_item in data.items:
                if data_item.purchase_order_item_id not in po_items:
                    raise NotFoundException(f"PO item #{data_item.purchase_order_item_id} not in original order")

                po_it = po_items[data_item.purchase_order_item_id]
                received_qty = po_it.received_quantity or 0
                if data_item.quantity > received_qty:
                    raise ConflictException(f"Return quantity exceeds received quantity for item #{po_it.id}")

                unit_cost = po_it.unit_price or po_it.unit_cost or Decimal("0.00")
                item_tot = Decimal(data_item.quantity) * unit_cost

                purchase_order_return.items.append(
                    PurchaseOrderReturnItem(
                        purchase_order_item_id=po_it.id,
                        product_id=po_it.product_id,
                        quantity=data_item.quantity,
                        unit_price=unit_cost,
                        total=item_tot,
                        batch_number=data_item.batch_number,
                        item_reason=data_item.item_reason or purchase_order_return.reason,
                    )
                )
                total_amount += item_tot

            purchase_order_return.total_amount = total_amount

        return self.repo.update(purchase_order_return)

    def _process_stock_out(
        self,
        tenant_id: int,
        por: PurchaseOrderReturn,
        user_id: Optional[int] = None,
        user=None,
    ) -> None:
        """Executes deterministic, batch-aware inventory stock-out deduction for a completed vendor return."""
        po = por.purchase_order
        target_store_id = self._resolve_target_store_id(tenant_id, por, po)
        actor_id = user_id if user_id is not None else (getattr(user, "id", None) if user else None)
        inventory_service = InventoryService(self.db)
        batch_alloc_svc = BatchAllocationService(self.db, user=user)
        batch_touched = False

        sorted_items = sorted(
            por.items,
            key=lambda it: (target_store_id, it.product_id, it.id or 0),
        )
        for item in sorted_items:
            product = (
                self.db.query(Product)
                .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                .with_for_update()
                .first()
            )
            if not product:
                raise NotFoundException(f"Product with ID {item.product_id} not found")

            notes_str = (
                f"Vendor Return #{por.return_number} (Ref: {por.debit_note_number or 'N/A'}, "
                f"PO: {po.order_number})"
            )

            if getattr(product, "track_batch", False):
                qty_dec = Decimal(str(item.quantity))
                agg_inv = (
                    self.db.query(Inventory)
                    .filter(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == target_store_id,
                        Inventory.product_id == item.product_id,
                        Inventory.batch_id.is_(None),
                    )
                    .order_by(Inventory.id.asc())
                    .with_for_update()
                    .first()
                )
                if not agg_inv:
                    raise NotFoundException(
                        f"Inventory record for product with ID {item.product_id} in store with ID {target_store_id} not found"
                    )
                if agg_inv.quantity < qty_dec:
                    raise AppException(
                        f"Insufficient stock for PO return. Available: {agg_inv.quantity}, requested: {qty_dec}"
                    )

                cleaned_batch = (
                    item.batch_number.strip()
                    if isinstance(item.batch_number, str) and item.batch_number.strip()
                    else None
                )
                if cleaned_batch:
                    batch = (
                        self.db.query(ProductBatch)
                        .filter(
                            ProductBatch.tenant_id == tenant_id,
                            ProductBatch.store_id == target_store_id,
                            ProductBatch.product_id == item.product_id,
                            ProductBatch.variant_id.is_(None),
                            ProductBatch.batch_number == cleaned_batch,
                        )
                        .order_by(ProductBatch.id.asc())
                        .with_for_update()
                        .first()
                    )
                    if not batch:
                        raise NotFoundException(
                            f"Batch '{cleaned_batch}' not found for product #{item.product_id} in store #{target_store_id}"
                        )
                    if batch.remaining_quantity < qty_dec:
                        raise AppException(
                            f"Insufficient batch stock in '{cleaned_batch}'. Available: {batch.remaining_quantity}, requested: {qty_dec}"
                        )
                    batches_to_deduct = [(batch, qty_dec)]
                else:
                    # Prefer batches received from the originating PO when batch_number was not explicitly given
                    po_batch_ids = [
                        row[0]
                        for row in self.db.query(StockMovement.batch_id)
                        .filter(
                            StockMovement.tenant_id == tenant_id,
                            StockMovement.product_id == item.product_id,
                            StockMovement.reference_id == po.id,
                            StockMovement.movement_type == "PO_RECEIVED",
                            StockMovement.batch_id.isnot(None),
                        )
                        .distinct()
                        .all()
                    ]
                    batch_q = (
                        self.db.query(ProductBatch)
                        .filter(
                            ProductBatch.tenant_id == tenant_id,
                            ProductBatch.store_id == target_store_id,
                            ProductBatch.product_id == item.product_id,
                            ProductBatch.variant_id.is_(None),
                            ProductBatch.is_active.is_(True),
                            ProductBatch.remaining_quantity > 0,
                        )
                    )
                    if po_batch_ids:
                        batch_q = batch_q.order_by(
                            case((ProductBatch.id.in_(po_batch_ids), 0), else_=1).asc(),
                            ProductBatch.created_at.asc(),
                            ProductBatch.id.asc(),
                        )
                    else:
                        batch_q = batch_q.order_by(ProductBatch.created_at.asc(), ProductBatch.id.asc())

                    candidate_batches = batch_q.with_for_update().all()
                    total_batch_avail = sum((b.remaining_quantity for b in candidate_batches), Decimal("0"))
                    if total_batch_avail < qty_dec:
                        raise AppException(
                            f"Insufficient batch stock for PO return of product #{item.product_id}. "
                            f"Available across batches: {total_batch_avail}, requested: {qty_dec}"
                        )
                    batches_to_deduct = []
                    rem_needed = qty_dec
                    for candidate in candidate_batches:
                        if rem_needed <= Decimal("0"):
                            break
                        take = min(candidate.remaining_quantity, rem_needed)
                        if take > Decimal("0"):
                            batches_to_deduct.append((candidate, take))
                            rem_needed -= take

                for batch, take in batches_to_deduct:
                    prev_rem = batch.remaining_quantity
                    batch.remaining_quantity = prev_rem - take
                    batch_alloc_svc._sync_inventory_batch_mirror(
                        tenant_id=tenant_id,
                        store_id=target_store_id,
                        product_id=item.product_id,
                        batch=batch,
                        for_update=True,
                    )
                    self.db.add(
                        StockMovement(
                            tenant_id=tenant_id,
                            store_id=target_store_id,
                            product_id=item.product_id,
                            batch_id=batch.id,
                            movement_type=StockMovementType.STOCK_OUT.value,
                            quantity=take,
                            previous_stock=prev_rem,
                            new_stock=batch.remaining_quantity,
                            reference_id=por.id,
                            reference_type=por.return_number,
                            notes=notes_str,
                            created_by=actor_id,
                        )
                    )
                agg_inv.quantity -= qty_dec
                batch_touched = True
            else:
                inventory_service.stock_out(
                    tenant_id,
                    StockOutRequest(
                        store_id=target_store_id,
                        product_id=item.product_id,
                        quantity=item.quantity,
                        notes=notes_str,
                    ),
                    commit=False,
                    created_by=actor_id,
                )

        if batch_touched:
            self.db.flush()
            cache_delete_pattern(f"inventory:{tenant_id}:*")

    def update_status(
        self,
        tenant_id: int,
        return_id: int,
        data: PurchaseOrderReturnStatusUpdate,
        user_id: Optional[int] = None,
        user=None,
    ) -> PurchaseOrderReturn:
        if not isinstance(return_id, int) or return_id <= 0:
            raise BadRequestException("Purchase order return ID must be a positive integer")

        # 0. Authorization & existence check
        self._get_return(
            tenant_id,
            return_id,
            user=user,
        )

        try:
            # 1. Row-lock the PurchaseOrderReturn before checking/transitioning status
            purchase_order_return = (
                self.db.query(PurchaseOrderReturn)
                .populate_existing()
                .filter(
                    PurchaseOrderReturn.id == return_id,
                    PurchaseOrderReturn.tenant_id == tenant_id,
                )
                .with_for_update()
                .first()
            )
            if not purchase_order_return:
                raise NotFoundException("Purchase Order Return not found")

            current_status = purchase_order_return.status
            new_status = data.status

            allowed_transitions = {
                "requested": {"approved", "rejected"},
                "approved": {"completed"},
                "rejected": set(),
                "completed": set(),
            }

            if new_status == current_status:
                raise ConflictException(f"Purchase Order Return is already in '{current_status}' status")

            if new_status not in allowed_transitions.get(current_status, set()):
                raise ConflictException(
                    f"Cannot change return status from '{current_status}' to '{new_status}'"
                )

            # 2. Enforce workflow actions & atomic transition
            if new_status == "completed":
                claimed = (
                    self.db.query(PurchaseOrderReturn)
                    .filter(
                        PurchaseOrderReturn.id == return_id,
                        PurchaseOrderReturn.tenant_id == tenant_id,
                        PurchaseOrderReturn.status == "approved",
                    )
                    .update(
                        {
                            PurchaseOrderReturn.status: "completed",
                            PurchaseOrderReturn.completed_at: datetime.utcnow(),
                        },
                        synchronize_session=False,
                    )
                )
                if claimed == 0:
                    raise ConflictException("Purchase Order Return has already been transitioned by another request")
                purchase_order_return.status = "completed"
                purchase_order_return.completed_at = datetime.utcnow()
                self._process_stock_out(
                    tenant_id,
                    purchase_order_return,
                    user_id=user_id,
                    user=user,
                )
            elif new_status == "approved":
                purchase_order_return.approved_at = datetime.utcnow()
                if user_id:
                    purchase_order_return.approved_by_id = user_id
                purchase_order_return.status = new_status
            elif new_status == "rejected":
                if not data.rejection_reason or not data.rejection_reason.strip():
                    raise BadRequestException("Rejection reason is required when status is 'rejected'")
                purchase_order_return.rejected_at = datetime.utcnow()
                purchase_order_return.rejection_reason = data.rejection_reason.strip()
                if user_id:
                    purchase_order_return.rejected_by_id = user_id
                purchase_order_return.status = new_status

            return self.repo.update(purchase_order_return)
        except Exception:
            self.db.rollback()
            raise

    def delete_return(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
    ) -> dict:
        por = self._get_return(tenant_id, return_id, user=user)

        if por.status == "completed":
            raise ConflictException(
                "Cannot delete a completed return as inventory stock-out has already been processed"
            )

        if por.status == "approved":
            raise ConflictException(
                "Cannot delete an approved return. Please reject the return before deleting."
            )

        return_data = {
            "id": por.id,
            "return_number": por.return_number,
        }

        self.repo.delete(por)

        return return_data

    def get_stats(self, tenant_id: int, store_id: Optional[int] = None, user=None) -> dict:
        """Computes summary statistics and KPIs for vendor returns."""
        if user is not None:
            from app.core.security import resolve_effective_store_id

            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view return stats for another store",
            )
        from sqlalchemy import or_
        from app.models.purchase_order import PurchaseOrder

        base_q = self.db.query(PurchaseOrderReturn).filter(PurchaseOrderReturn.tenant_id == tenant_id)
        if store_id is not None:
            base_q = base_q.outerjoin(
                PurchaseOrder, PurchaseOrder.id == PurchaseOrderReturn.purchase_order_id
            ).filter(
                or_(
                    PurchaseOrderReturn.store_id == store_id,
                    PurchaseOrder.store_id == store_id,
                )
            )

        total_returns = base_q.count()
        requested_count = base_q.filter(PurchaseOrderReturn.status == "requested").count()
        approved_count = base_q.filter(PurchaseOrderReturn.status == "approved").count()
        completed_count = base_q.filter(PurchaseOrderReturn.status == "completed").count()
        rejected_count = base_q.filter(PurchaseOrderReturn.status == "rejected").count()

        debit_q = (
            self.db.query(func.coalesce(func.sum(PurchaseOrderReturn.total_amount), Decimal("0.00")))
            .filter(
                PurchaseOrderReturn.tenant_id == tenant_id,
                PurchaseOrderReturn.status.in_({"requested", "approved", "completed"}),
            )
        )
        if store_id is not None:
            debit_q = debit_q.outerjoin(
                PurchaseOrder, PurchaseOrder.id == PurchaseOrderReturn.purchase_order_id
            ).filter(
                or_(
                    PurchaseOrderReturn.store_id == store_id,
                    PurchaseOrder.store_id == store_id,
                )
            )
        total_debit_amount = (
            debit_q.scalar()
            or Decimal("0.00")
        )

        # Top return reasons
        reasons_q = (
            self.db.query(
                PurchaseOrderReturn.reason,
                func.count(PurchaseOrderReturn.id).label("count"),
                func.coalesce(func.sum(PurchaseOrderReturn.total_amount), Decimal("0.00")).label("total_amount"),
            )
            .filter(PurchaseOrderReturn.tenant_id == tenant_id)
        )
        if store_id is not None:
            reasons_q = reasons_q.outerjoin(
                PurchaseOrder, PurchaseOrder.id == PurchaseOrderReturn.purchase_order_id
            ).filter(
                or_(
                    PurchaseOrderReturn.store_id == store_id,
                    PurchaseOrder.store_id == store_id,
                )
            )
        reason_rows = (
            reasons_q
            .group_by(PurchaseOrderReturn.reason)
            .order_by(func.count(PurchaseOrderReturn.id).desc())
            .limit(5)
            .all()
        )

        top_reasons = [
            {"reason": r[0], "count": r[1], "total_amount": r[2]}
            for r in reason_rows
        ]

        return {
            "total_returns": total_returns,
            "requested_count": requested_count,
            "approved_count": approved_count,
            "completed_count": completed_count,
            "rejected_count": rejected_count,
            "total_debit_amount": total_debit_amount,
            "top_reasons": top_reasons,
        }

    def export_returns(
        self,
        tenant_id: int,
        format: str = "csv",
        purchase_order_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        status: Optional[str] = None,
        from_date: Optional[date | datetime] = None,
        to_date: Optional[date | datetime] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> bytes:
        """Exports filtered purchase order returns to CSV format."""
        if user is not None:
            from app.core.security import resolve_effective_store_id

            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot export purchase order returns for another store",
            )
        returns = self.repo.list_returns(
            tenant_id=tenant_id,
            skip=0,
            limit=5000,
            purchase_order_id=purchase_order_id,
            supplier_id=supplier_id,
            store_id=store_id,
            status=status,
            from_date=from_date,
            to_date=to_date,
            search=search,
        )

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Return Number",
            "Debit Note Ref",
            "PO Number",
            "Supplier Name",
            "Facility / Store",
            "Status",
            "Total Amount (INR)",
            "Reason",
            "Created Date",
            "Completed Date",
        ])

        for r in returns:
            po_num = r.purchase_order_number or f"PO #{r.purchase_order_id}"
            supp_name = r.supplier_name or "N/A"
            loc = r.store_name or r.warehouse_name or "Main Facility"
            created_str = r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else ""
            completed_str = r.completed_at.strftime("%Y-%m-%d %H:%M:%S") if r.completed_at else ""

            writer.writerow([
                r.return_number,
                r.debit_note_number or "",
                po_num,
                supp_name,
                loc,
                r.status.upper(),
                f"{r.total_amount:.2f}",
                r.reason,
                created_str,
                completed_str,
            ])

        return output.getvalue().encode("utf-8")

    @staticmethod
    def _to_decimal(value: Any, default: str = "0.00") -> Decimal:
        if value is None or value == "":
            return Decimal(default)
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal(default)

    @staticmethod
    def _sanitize_csv_cell(value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, str):
            cleaned = value.replace("\x00", "")
            if cleaned and cleaned[0] in ("=", "+", "-", "@", "\t", "\r"):
                return f"'{cleaned}"
            return cleaned
        return value

    @staticmethod
    def _resolve_item_uom(item: PurchaseOrderReturnItem) -> str:
        po_item = getattr(item, "purchase_order_item", None)
        prod = getattr(item, "product", None)
        uom = (
            (getattr(po_item, "unit_of_measure", None) if po_item else None)
            or (getattr(prod, "unit", None) if prod else None)
            or "pcs"
        )
        return str(uom).strip() or "pcs"

    @staticmethod
    def _resolve_user_name(user_obj: Any) -> Optional[str]:
        if not user_obj:
            return None
        name = getattr(user_obj, "full_name", None) or getattr(user_obj, "name", None)
        return str(name).strip() if name and str(name).strip() else None

    def _validate_exportable_return(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
        por: Optional[PurchaseOrderReturn] = None,
    ) -> PurchaseOrderReturn:
        if not isinstance(return_id, int) or return_id <= 0:
            raise BadRequestException("Purchase order return ID must be a positive integer")

        por = self._resolve_authorized_return(tenant_id, return_id, user=user, por=por)

        if not por.return_number or not str(por.return_number).strip():
            raise BadRequestException("Purchase order return is missing a return number and cannot be exported")

        if not por.items or len(por.items) == 0:
            raise BadRequestException(f"Purchase order return '{por.return_number}' has no items to export")

        for it in por.items:
            if it.quantity is None or it.quantity <= 0:
                raise BadRequestException(
                    f"Purchase order return '{por.return_number}' contains an item with invalid quantity"
                )
            if self._to_decimal(it.unit_price) < Decimal("0.00"):
                raise BadRequestException(
                    f"Purchase order return '{por.return_number}' contains an item with negative unit price"
                )

        return por

    def generate_csv(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
        por: Optional[PurchaseOrderReturn] = None,
    ) -> bytes:
        """Exports a single Debit Note / Return Slip to UTF-8 BOM CSV with Row-1 column headers."""
        from app.core.export_utils import sanitize_csv_cell

        por = self._validate_exportable_return(tenant_id, return_id, user=user, por=por)
        po = por.purchase_order
        supplier = por.supplier or (po.supplier if po else None)
        supplier_name = por.supplier_name or (supplier.name if supplier else "") or ""
        store_name = por.store_name or ""
        warehouse_name = por.warehouse_name or ""
        dn_ref = por.debit_note_number or por.return_number
        po_ref = por.purchase_order_number or (po.order_number if po else f"PO #{por.purchase_order_id}")
        created_str = por.created_at.strftime("%Y-%m-%d %H:%M:%S") if por.created_at else ""
        approved_by_name = self._resolve_user_name(getattr(por, "approved_by", None)) or ""
        approved_str = por.approved_at.strftime("%Y-%m-%d %H:%M:%S") if getattr(por, "approved_at", None) else ""
        completed_str = por.completed_at.strftime("%Y-%m-%d %H:%M:%S") if getattr(por, "completed_at", None) else ""
        rejection_reason = (getattr(por, "rejection_reason", None) or "").strip()
        remarks_str = (por.remarks or "").strip()
        status_str = (por.status or "requested").upper()
        total_ret_amt = f"{self._to_decimal(por.total_amount):.2f}"

        headers = [
            "Return Number",
            "Debit Note Ref",
            "Original PO",
            "Return Date",
            "Status",
            "Store",
            "Warehouse",
            "Supplier",
            "Return Reason",
            "Approved By",
            "Approved At",
            "Completed At",
            "Rejection Reason",
            "Remarks",
            "S.No",
            "Product Name",
            "SKU",
            "Batch Number",
            "Item Reason",
            "Quantity",
            "Unit of Measure",
            "Unit Price (INR)",
            "Line Total (INR)",
            "Return Total Amount (INR)",
        ]

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([sanitize_csv_cell(h) for h in headers])

        for idx, item in enumerate(por.items, 1):
            p_name = item.product_name or f"Product #{item.product_id}"
            sku = item.product_sku or ""
            batch = item.batch_number or ""
            reason = item.item_reason or por.reason or ""
            qty = Decimal(str(item.quantity or 0))
            uom = self._resolve_item_uom(item)
            unit_price = self._to_decimal(item.unit_price)
            total = self._to_decimal(item.total)
            row = [
                por.return_number,
                dn_ref,
                po_ref,
                created_str,
                status_str,
                store_name,
                warehouse_name,
                supplier_name,
                por.reason or "",
                approved_by_name,
                approved_str,
                completed_str,
                rejection_reason,
                remarks_str,
                idx,
                p_name,
                sku,
                batch,
                reason,
                qty,
                uom,
                f"{unit_price:.2f}",
                f"{total:.2f}",
                total_ret_amt,
            ]
            writer.writerow([sanitize_csv_cell(cell) for cell in row])

        return buf.getvalue().encode("utf-8-sig")

    def generate_excel(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
        por: Optional[PurchaseOrderReturn] = None,
    ) -> bytes:
        """Exports a single Debit Note / Return Slip to a single-sheet styled Excel (.xlsx) workbook."""
        import math
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        from app.services.document_settings_service import DocumentSettingsService

        por = self._validate_exportable_return(tenant_id, return_id, user=user, por=por)
        po = por.purchase_order
        store_id = (
            por.store_id
            or (po.store_id if po else None)
            or (por.warehouse.store_id if getattr(por, "warehouse", None) else None)
            or (po.warehouse.store_id if po and getattr(po, "warehouse", None) else None)
        )
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        supplier_name = por.supplier_name or (po.supplier.name if po and getattr(po, "supplier", None) else "N/A")
        store_name = por.store_name or "N/A"
        warehouse_name = por.warehouse_name or "N/A"
        dn_ref = por.debit_note_number or por.return_number
        po_ref = por.purchase_order_number or (po.order_number if po else f"PO #{por.purchase_order_id}")
        status_text = (por.status or "requested").upper()
        created_dt_val = (
            por.created_at.replace(tzinfo=None)
            if getattr(por.created_at, "tzinfo", None)
            else por.created_at
        )
        approved_by_name = self._resolve_user_name(getattr(por, "approved_by", None)) or "N/A"
        approved_dt_raw = getattr(por, "approved_at", None)
        approved_dt_val = (
            approved_dt_raw.replace(tzinfo=None)
            if getattr(approved_dt_raw, "tzinfo", None)
            else approved_dt_raw
        )
        completed_dt_raw = getattr(por, "completed_at", None)
        completed_dt_val = (
            completed_dt_raw.replace(tzinfo=None)
            if getattr(completed_dt_raw, "tzinfo", None)
            else completed_dt_raw
        )
        reason_str = por.reason or "N/A"
        remarks_str = (por.remarks or "").strip() or "N/A"
        rejection_reason_str = (getattr(por, "rejection_reason", None) or "").strip()

        wb = openpyxl.Workbook()
        ws = wb.active
        safe_title = f"DN-{por.return_number[-12:]}"
        for bad_ch in (":", "/", "\\", "?", "*", "[", "]"):
            safe_title = safe_title.replace(bad_ch, "_")
        ws.title = safe_title[:31] or "Debit Note"
        ws.views.sheetView[0].showGridLines = True

        # Amber Orange Debit Note theme palette
        primary_fill = PatternFill(start_color="D97706", end_color="D97706", fill_type="solid")
        secondary_fill = PatternFill(start_color="B45309", end_color="B45309", fill_type="solid")
        meta_lbl_fill = PatternFill(start_color="FFFBEB", end_color="FFFBEB", fill_type="solid")
        zebra_fill = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")
        grand_total_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")

        title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
        sub_banner_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        section_font = Font(name="Calibri", size=10.5, bold=True, color="FFFFFF")
        header_font = Font(name="Calibri", size=10.5, bold=True, color="FFFFFF")
        meta_lbl_font = Font(name="Calibri", size=10, bold=True, color="78350F")
        meta_val_font = Font(name="Calibri", size=10, bold=False, color="111827")
        data_font = Font(name="Calibri", size=10, bold=False, color="111827")
        total_lbl_font = Font(name="Calibri", size=10, bold=True, color="374151")
        grand_total_font = Font(name="Calibri", size=11, bold=True, color="78350F")

        thin_gray = Side(style="thin", color="CBD5E1")
        med_amber = Side(style="medium", color="D97706")
        cell_border = Border(left=thin_gray, right=thin_gray, top=thin_gray, bottom=thin_gray)
        grand_border = Border(left=thin_gray, right=thin_gray, top=med_amber, bottom=med_amber)

        num_cols = 9
        merged_full_rows: set[int] = set()

        # 1. Title & Sub-banner
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_cols)
        dn_title = (
            f"{branding.business_name} - DEBIT NOTE / VENDOR RETURN SLIP"
            if getattr(branding, "business_name", None)
            else "DEBIT NOTE / VENDOR RETURN SLIP"
        )
        c_title = ws.cell(row=1, column=1, value=dn_title)
        c_title.font = title_font
        c_title.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[1].height = 28
        for col_i in range(1, num_cols + 1):
            ws.cell(row=1, column=col_i).fill = primary_fill
        merged_full_rows.add(1)

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=num_cols)
        sub_parts = [f"Debit Note Ref: {dn_ref}", f"Return No: {por.return_number}", f"Status: {status_text}"]
        if getattr(branding, "address", None):
            sub_parts.append(str(branding.address))
        if getattr(branding, "phone", None):
            sub_parts.append(f"Tel: {branding.phone}")
        if getattr(branding, "email", None):
            sub_parts.append(f"Email: {branding.email}")
        if getattr(branding, "show_gstin", True) and getattr(branding, "gstin", None):
            sub_parts.append(f"GSTIN: {branding.gstin}")
        sub_text = "   |   ".join(sub_parts)
        c_sub = ws.cell(row=2, column=1, value=sub_text)
        c_sub.font = sub_banner_font
        c_sub.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[2].height = max(20, 14 * math.ceil(len(sub_text) / 110))
        for col_i in range(1, num_cols + 1):
            ws.cell(row=2, column=col_i).fill = secondary_fill
        merged_full_rows.add(2)

        # 2. Return Metadata Block
        curr_row = 4
        ws.merge_cells(start_row=curr_row, start_column=1, end_row=curr_row, end_column=num_cols)
        c_meta_hdr = ws.cell(row=curr_row, column=1, value="RETURN DETAILS")
        c_meta_hdr.font = section_font
        c_meta_hdr.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[curr_row].height = 22
        for col_i in range(1, num_cols + 1):
            ws.cell(row=curr_row, column=col_i).fill = secondary_fill
        merged_full_rows.add(curr_row)
        curr_row += 1

        meta_pairs = [
            ("Return Number", por.return_number, None, "Date", created_dt_val if created_dt_val else "N/A", "yyyy-mm-dd hh:mm" if created_dt_val else None),
            ("Debit Note Ref", dn_ref, None, "Status", status_text, None),
            ("Original PO", po_ref, None, "Store", store_name, None),
            ("Supplier", supplier_name, None, "Warehouse", warehouse_name, None),
            ("Return Reason", reason_str, None, "Remarks", remarks_str, None),
            ("Approved By", approved_by_name, None, "Approved At", approved_dt_val if approved_dt_val else "N/A", "yyyy-mm-dd hh:mm" if approved_dt_val else None),
        ]
        if completed_dt_val or rejection_reason_str:
            meta_pairs.append(
                (
                    "Completed At",
                    completed_dt_val if completed_dt_val else "N/A",
                    "yyyy-mm-dd hh:mm" if completed_dt_val else None,
                    "Rejection Reason",
                    rejection_reason_str or "N/A",
                    None,
                )
            )

        for lbl_l, val_l, fmt_l, lbl_r, val_r, fmt_r in meta_pairs:
            max_meta_lines = max(
                1,
                math.ceil(len(str(val_l or "")) / 28),
                math.ceil(len(str(val_r or "")) / 34),
            )
            ws.row_dimensions[curr_row].height = max(20, 15 * max_meta_lines + 4)
            ws.merge_cells(start_row=curr_row, start_column=1, end_row=curr_row, end_column=2)
            ws.merge_cells(start_row=curr_row, start_column=3, end_row=curr_row, end_column=4)
            ws.merge_cells(start_row=curr_row, start_column=5, end_row=curr_row, end_column=6)
            ws.merge_cells(start_row=curr_row, start_column=7, end_row=curr_row, end_column=num_cols)

            c1 = ws.cell(row=curr_row, column=1, value=lbl_l)
            c1.font = meta_lbl_font
            c1.alignment = Alignment(horizontal="left", vertical="center", indent=1)

            c2 = ws.cell(row=curr_row, column=3, value=val_l)
            c2.font = meta_val_font
            c2.alignment = Alignment(horizontal="left", vertical="center", indent=1, wrap_text=True)
            if fmt_l:
                c2.number_format = fmt_l

            c3 = ws.cell(row=curr_row, column=5, value=lbl_r)
            c3.font = meta_lbl_font
            c3.alignment = Alignment(horizontal="left", vertical="center", indent=1)

            c4 = ws.cell(row=curr_row, column=7, value=val_r)
            c4.font = meta_val_font
            c4.alignment = Alignment(horizontal="left", vertical="center", indent=1, wrap_text=True)
            if fmt_r:
                c4.number_format = fmt_r

            for col_i in range(1, num_cols + 1):
                ws.cell(row=curr_row, column=col_i).border = cell_border
                if col_i in (1, 2, 5, 6):
                    ws.cell(row=curr_row, column=col_i).fill = meta_lbl_fill
            merged_full_rows.add(curr_row)
            curr_row += 1

        curr_row += 1  # Blank spacer

        # 3. Line Items Section + Highlighted Column Headings
        # NOTE: Columns B (row[1]=Product Name), F (row[5]=Quantity), H (row[7]=Total Amount / Summary Total Qty)
        # must stay at exact zero-based positions 1, 5, 7 for existing regression expectations.
        ws.merge_cells(start_row=curr_row, start_column=1, end_row=curr_row, end_column=num_cols)
        c_items_sec = ws.cell(row=curr_row, column=1, value="RETURN LINE ITEMS")
        c_items_sec.font = section_font
        c_items_sec.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[curr_row].height = 22
        for col_i in range(1, num_cols + 1):
            ws.cell(row=curr_row, column=col_i).fill = secondary_fill
        merged_full_rows.add(curr_row)
        curr_row += 1

        headers = [
            "S.No",
            "Product Name",
            "SKU",
            "Batch Number",
            "Reason",
            "Quantity",
            "Unit Price (INR)",
            "Total Amount (INR)",
            "Unit of Measure",
        ]
        header_row = curr_row
        ws.row_dimensions[header_row].height = 25
        for col_idx, h_text in enumerate(headers, start=1):
            cell = ws.cell(row=header_row, column=col_idx, value=h_text)
            cell.font = header_font
            cell.fill = primary_fill
            cell.border = cell_border
            if col_idx in (1, 9):
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            elif col_idx in (6, 7, 8):
                cell.alignment = Alignment(horizontal="right", vertical="center", wrap_text=True)
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

        curr_row += 1
        ws.freeze_panes = f"A{curr_row}"

        total_qty = Decimal("0")
        for idx, item in enumerate(por.items, 1):
            p_name = item.product_name or f"Product #{item.product_id}"
            sku = item.product_sku or "-"
            batch = item.batch_number or "-"
            reason = item.item_reason or por.reason or "Return"
            qty_dec = Decimal(str(item.quantity or 0))
            total_qty += qty_dec
            uom = self._resolve_item_uom(item)
            unit_price = float(self._to_decimal(item.unit_price))
            total_amt = float(self._to_decimal(item.total))

            row_vals = [idx, p_name, sku, batch, reason, qty_dec, unit_price, total_amt, uom]
            est_lines = max(
                1,
                math.ceil(len(str(p_name)) / 26),
                math.ceil(len(str(batch)) / 22),
                math.ceil(len(str(reason)) / 30),
            )
            ws.row_dimensions[curr_row].height = max(20, 15 * est_lines + 5)
            use_zebra = (idx % 2 == 0)

            for col_idx, val in enumerate(row_vals, start=1):
                cell = ws.cell(row=curr_row, column=col_idx, value=val)
                cell.font = data_font
                cell.border = cell_border
                if use_zebra:
                    cell.fill = zebra_fill

                if col_idx == 1:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.number_format = "#,##0"
                elif col_idx == 6:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0.###"
                elif col_idx in (7, 8):
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "₹#,##0.00"
                elif col_idx == 9:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            curr_row += 1

        curr_row += 1  # Blank spacer

        # 4. Summary Section (label at col 6..7 -> row[5], value at col 8 -> row[7])
        summary_rows = [
            ("Total Return Lines", len(por.items), "#,##0", False),
            ("Total Quantity", total_qty, "#,##0.###", False),
            ("Total Debit Amount (INR)", float(self._to_decimal(por.total_amount)), "₹#,##0.00", True),
        ]
        for lbl, val, num_fmt, is_grand in summary_rows:
            ws.row_dimensions[curr_row].height = 23 if is_grand else 20
            ws.merge_cells(start_row=curr_row, start_column=6, end_row=curr_row, end_column=7)
            c_lbl = ws.cell(row=curr_row, column=6, value=lbl)
            c_val = ws.cell(row=curr_row, column=8, value=val)

            c_lbl.font = grand_total_font if is_grand else total_lbl_font
            c_val.font = grand_total_font if is_grand else data_font
            c_lbl.alignment = Alignment(horizontal="right", vertical="center")
            c_val.alignment = Alignment(horizontal="right", vertical="center")
            c_val.number_format = num_fmt

            for col_i in (6, 7, 8):
                cell_s = ws.cell(row=curr_row, column=col_i)
                cell_s.border = grand_border if is_grand else cell_border
                cell_s.fill = grand_total_fill if is_grand else meta_lbl_fill
            merged_full_rows.add(curr_row)
            curr_row += 1

        # 5. Auto-fit column widths (considering table rows, totals, and metadata values)
        min_widths = {1: 8, 2: 28, 3: 18, 4: 22, 5: 30, 6: 14, 7: 18, 8: 20, 9: 16}
        for col_idx in range(1, num_cols + 1):
            max_len = 0
            for row_idx in range(header_row, curr_row):
                if row_idx in merged_full_rows and col_idx < 6:
                    continue
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, len(str(val)))
            col_letter = get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, min_widths.get(col_idx, 12)), 48)

        stream = io.BytesIO()
        wb.save(stream)
        return stream.getvalue()

    def generate_pdf(
        self,
        tenant_id: int,
        return_id: int,
        user=None,
        por: Optional[PurchaseOrderReturn] = None,
    ) -> bytes:
        """Generates formal A4 Debit Note / Vendor Return Slip PDF."""
        from app.services.document_settings_service import DocumentSettingsService
        from app.services.document_renderer_service import DocumentRenderer

        por = self._validate_exportable_return(tenant_id, return_id, user=user, por=por)
        po = por.purchase_order
        supplier = por.supplier or (po.supplier if po else None)
        store_id = (
            por.store_id
            or (po.store_id if po else None)
            or (por.warehouse.store_id if getattr(por, "warehouse", None) else None)
            or (po.warehouse.store_id if po and getattr(po, "warehouse", None) else None)
        )

        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )

        items_data = []
        for it in por.items:
            p_name = it.product_name or f"Product #{it.product_id}"
            sku = it.product_sku or ""
            items_data.append({
                "product_id": it.product_id,
                "product_name": p_name,
                "product_sku": sku,
                "batch_number": it.batch_number or None,
                "item_reason": it.item_reason or por.reason,
                "quantity": it.quantity,
                "unit_of_measure": self._resolve_item_uom(it),
                "unit_price": float(self._to_decimal(it.unit_price)),
                "total": float(self._to_decimal(it.total)),
            })

        data = {
            "id": por.id,
            "return_number": por.return_number,
            "debit_note_number": por.debit_note_number or por.return_number,
            "purchase_order_id": por.purchase_order_id,
            "purchase_order_number": por.purchase_order_number or (po.order_number if po else None),
            "created_at": por.created_at,
            "approved_at": getattr(por, "approved_at", None),
            "completed_at": getattr(por, "completed_at", None),
            "rejected_at": getattr(por, "rejected_at", None),
            "rejection_reason": getattr(por, "rejection_reason", None),
            "created_by_name": self._resolve_user_name(getattr(por, "created_by", None)),
            "approved_by_name": self._resolve_user_name(getattr(por, "approved_by", None)),
            "status": por.status or "requested",
            "reason": por.reason,
            "remarks": por.remarks,
            "total_amount": float(self._to_decimal(por.total_amount)),
            "store_name": por.store_name,
            "warehouse_name": por.warehouse_name,
            "supplier_name": por.supplier_name or (supplier.name if supplier else None),
            "supplier": {
                "name": supplier.name if supplier else None,
                "phone": supplier.phone if supplier else None,
                "email": supplier.email if supplier else None,
                "address": supplier.address if supplier else None,
                "gstin": getattr(supplier, "gstin", None) if supplier else None,
            } if supplier else None,
            "items": items_data,
        }

        renderer = DocumentRenderer()
        return renderer.render("debit_note", data, branding)