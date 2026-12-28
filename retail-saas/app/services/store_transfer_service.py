from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
import secrets
from typing import List, Optional

from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func

from app.models.inventory import Inventory, StockMovement
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.store import Store
from app.models.store_transfer import StoreTransfer
from app.models.store_transfer_batch_allocation import StoreTransferBatchAllocation
from app.models.store_transfer_item import StoreTransferItem
from app.repositories.store_transfer_repo import StoreTransferRepository
from app.schemas.store_transfer import StoreTransferDiscrepancyRequest
from app.services.inventory_service import InventoryService
from app.utils.helpers import cache_delete_pattern
from app.utils.validators import validate_quantity_for_uom


class StoreTransferService:

    @staticmethod
    def _rollback_and_raise(db: Session, exc: BaseException) -> None:
        db.rollback()
        InventoryService._raise_if_mysql_lock_conflict(exc)
        raise exc

    @staticmethod
    def create_transfer(
        db: Session,
        source_store_id: int,
        destination_store_id: int,
        items: list,
        tenant_id: int
    ):
        if source_store_id == destination_store_id:
            raise ValueError(
                "Source and destination stores cannot be the same"
            )

        source_store = db.query(Store).filter(
            Store.id == source_store_id
        ).first()

        if not source_store:
            raise ValueError(
                "Source store not found"
            )

        if source_store.tenant_id != tenant_id:
            raise ValueError(
                "Source store does not belong to the user's tenant"
            )

        if not source_store.is_active:
            raise ValueError(
                "Source store is inactive or has been deleted"
            )

        destination_store = db.query(Store).filter(
            Store.id == destination_store_id
        ).first()

        if not destination_store:
            raise ValueError(
                "Destination store not found"
            )

        if destination_store.tenant_id != tenant_id:
            raise ValueError(
                "Destination store does not belong to the user's tenant"
            )

        if not destination_store.is_active:
            raise ValueError(
                "Destination store is inactive or has been deleted"
            )

        if not items or len(items) == 0:
            raise ValueError("Transfer must contain at least one item")

        seen_p_ids = set()
        for item in items:
            p_id = item["product_id"] if isinstance(item, dict) else item.product_id
            qty = item["quantity"] if isinstance(item, dict) else getattr(item, "quantity", 0)
            if p_id in seen_p_ids:
                raise ValueError(
                    f"Duplicate product ID {p_id} in transfer items. Please consolidate quantities into a single item line."
                )
            seen_p_ids.add(p_id)

            product = db.query(Product).filter(Product.id == p_id).first()
            if not product:
                raise ValueError(f"Product {p_id} not found")
            if product.tenant_id != tenant_id:
                raise ValueError(f"Product {p_id} does not belong to the user's tenant")
            if not product.is_active:
                raise ValueError(f"Product {p_id} is inactive or deleted")
            qty_dec = validate_quantity_for_uom(
                qty,
                unit=getattr(product, "unit", "pcs"),
                field_name=f"Quantity (product {p_id})",
                allow_zero=False,
                max_decimal_places=3,
                max_value=Decimal("100000"),
            )
            if isinstance(item, dict):
                item["quantity"] = qty_dec
            else:
                setattr(item, "quantity", qty_dec)

        # Anti-double-click / duplicate transfer check (15 seconds window)
        recent_cutoff = datetime.utcnow() - timedelta(seconds=15)
        recent_pending = (
            db.query(StoreTransfer)
            .filter(
                StoreTransfer.source_store_id == source_store_id,
                StoreTransfer.destination_store_id == destination_store_id,
                StoreTransfer.status == "Pending",
                StoreTransfer.created_at >= recent_cutoff,
            )
            .first()
        )
        if recent_pending and len(recent_pending.items) == len(items):
            pending_map = {it.product_id: it.quantity for it in recent_pending.items}
            curr_map = {
                (it["product_id"] if isinstance(it, dict) else it.product_id): (
                    it["quantity"] if isinstance(it, dict) else it.quantity
                )
                for it in items
            }
            if pending_map == {k: Decimal(str(v)) for k, v in curr_map.items()}:
                raise ValueError(
                    f"Duplicate transfer submission detected. Identical pending transfer '{recent_pending.transfer_number}' was just created."
                )

        seq = (
            db.query(StoreTransfer)
            .join(Store, Store.id == StoreTransfer.source_store_id)
            .filter(Store.tenant_id == tenant_id)
            .count()
            + 1
        )
        rand_suffix = secrets.token_hex(2).upper()
        transfer_number = (
            f"TRF-{source_store_id}-"
            f"{destination_store_id}-"
            f"{seq:04d}-{rand_suffix}"
        )

        transfer = StoreTransfer(
            transfer_number=transfer_number,
            source_store_id=source_store_id,
            destination_store_id=destination_store_id,
            status="Pending",
            created_at=datetime.utcnow(),
        )

        for item in items:
            p_id = item["product_id"] if isinstance(item, dict) else item.product_id
            qty = item["quantity"] if isinstance(item, dict) else item.quantity
            bn = item.get("batch_number") if isinstance(item, dict) else getattr(item, "batch_number", None)
            transfer.items.append(
                StoreTransferItem(
                    product_id=p_id,
                    quantity=qty,
                    batch_number=bn.strip() if isinstance(bn, str) and bn.strip() else None,
                )
            )

        StoreTransferRepository.create(db, transfer)
        created = StoreTransferRepository.get_by_id(db, transfer.id, tenant_id=tenant_id)
        try:
            from app.services.notification_events import emit_transfer_event
            emit_transfer_event(db, transfer=created, tenant_id=tenant_id, event_type="requested")
        except Exception:
            pass
        return created

    @staticmethod
    def get_transfer(
        db: Session,
        transfer_id: int,
        tenant_id: int
    ):
        transfer = StoreTransferRepository.get_by_id(
            db,
            transfer_id,
            tenant_id=tenant_id
        )

        if not transfer:
            raise ValueError("Transfer not found")

        return transfer

    @staticmethod
    def get_transfers(
        db: Session,
        tenant_id: int,
        source_store_id: int | None = None,
        destination_store_id: int | None = None,
        store_id: int | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = 100,
        search: str | None = None,
    ):
        return StoreTransferRepository.get_all(
            db,
            tenant_id=tenant_id,
            source_store_id=source_store_id,
            destination_store_id=destination_store_id,
            store_id=store_id,
            status=status,
            skip=skip,
            limit=limit,
            search=search,
        )

    @staticmethod
    def approve_transfer(
        db: Session,
        transfer_id: int,
        approved_by: int,
        tenant_id: int
    ):
        transfer = StoreTransferService.get_transfer(
            db,
            transfer_id,
            tenant_id=tenant_id
        )

        if transfer.status not in ["Pending", "Draft"]:
            raise ValueError(
                "Only pending transfers can be approved"
            )

        source_store = db.query(Store).filter(Store.id == transfer.source_store_id).first()
        if not source_store or not source_store.is_active:
            raise ValueError("Source store is inactive or has been deleted")

        destination_store = db.query(Store).filter(Store.id == transfer.destination_store_id).first()
        if not destination_store or not destination_store.is_active:
            raise ValueError("Destination store is inactive or has been deleted")

        transfer.status = "Approved"
        transfer.approved_by = approved_by

        StoreTransferRepository.update(
            db,
            transfer
        )
        updated = StoreTransferRepository.get_by_id(db, transfer.id, tenant_id=tenant_id)
        try:
            from app.services.notification_events import emit_transfer_event
            emit_transfer_event(
                db,
                transfer=updated,
                tenant_id=tenant_id,
                event_type="approved",
                actor_user_id=approved_by,
            )
        except Exception:
            pass
        return updated

    @staticmethod
    def reject_transfer(
        db: Session,
        transfer_id: int,
        tenant_id: int,
        rejection_reason: str | None = None,
    ):
        transfer = StoreTransferService.get_transfer(
            db,
            transfer_id,
            tenant_id=tenant_id
        )

        if transfer.status not in ["Pending", "Draft"]:
            raise ValueError(
                "Only pending transfers can be rejected"
            )

        transfer.status = "Rejected"
        transfer.rejection_reason = rejection_reason

        StoreTransferRepository.update(
            db,
            transfer
        )
        updated = StoreTransferRepository.get_by_id(db, transfer.id, tenant_id=tenant_id)
        try:
            from app.services.notification_events import emit_transfer_event
            emit_transfer_event(
                db,
                transfer=updated,
                tenant_id=tenant_id,
                event_type="rejected",
                reason=rejection_reason,
            )
        except Exception:
            pass
        return updated

    @staticmethod
    def dispatch_transfer(
        db: Session,
        transfer_id: int,
        tenant_id: int,
        user_id: Optional[int] = None,
    ):
        # Authorization & existence pre-check
        StoreTransferService.get_transfer(
            db,
            transfer_id,
            tenant_id=tenant_id,
        )

        inv_svc = InventoryService(db)
        try:
            transfer = (
                db.query(StoreTransfer)
                .populate_existing()
                .filter(StoreTransfer.id == transfer_id)
                .with_for_update()
                .first()
            )
            if not transfer:
                raise ValueError("Transfer not found")

            if transfer.status != "Approved":
                raise ValueError("Only approved transfers can be dispatched")

            claimed = (
                db.query(StoreTransfer)
                .filter(StoreTransfer.id == transfer_id, StoreTransfer.status == "Approved")
                .update({StoreTransfer.status: "Dispatched"}, synchronize_session=False)
            )
            if claimed == 0:
                raise ValueError("Only approved transfers can be dispatched")
            transfer.status = "Dispatched"

            source_store = (
                db.query(Store)
                .filter(Store.id == transfer.source_store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not source_store or not source_store.is_active:
                raise ValueError("Source store is inactive or has been deleted")

            destination_store = (
                db.query(Store)
                .filter(Store.id == transfer.destination_store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not destination_store or not destination_store.is_active:
                raise ValueError("Destination store is inactive or has been deleted")

            sorted_items = sorted(
                transfer.items,
                key=lambda it: (it.product_id, it.id),
            )
            for item in sorted_items:
                qty_dec = Decimal(str(item.quantity))
                product = (
                    db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .with_for_update()
                    .first()
                )
                if not product:
                    raise ValueError(f"Product {item.product_id} not found")

                src_inv = (
                    db.query(Inventory)
                    .populate_existing()
                    .filter(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == transfer.source_store_id,
                        Inventory.product_id == item.product_id,
                        Inventory.batch_id.is_(None),
                    )
                    .order_by(Inventory.id.asc())
                    .with_for_update()
                    .first()
                )
                if src_inv is None:
                    raise ValueError(
                        f"Source inventory not found for product {item.product_id} at source store {transfer.source_store_id}"
                    )
                if src_inv.quantity < qty_dec:
                    raise ValueError(
                        f"Insufficient stock for product {item.product_id} at source store "
                        f"(Available: {src_inv.quantity}, Requested: {qty_dec})"
                    )

                prev_stock = src_inv.quantity
                if getattr(product, "track_batch", False):
                    try:
                        batch_chunks = inv_svc._deduct_product_batches(
                            tenant_id=tenant_id,
                            store_id=transfer.source_store_id,
                            product=product,
                            qty_dec=qty_dec,
                            batch_number=getattr(item, "batch_number", None),
                            allow_expired=False,
                        )
                    except Exception as exc:
                        raise ValueError(str(getattr(exc, "detail", str(exc)))) from exc

                    src_inv.quantity -= qty_dec
                    running_prev = prev_stock
                    for src_batch, take, _pr, _nr in batch_chunks:
                        db.add(
                            StoreTransferBatchAllocation(
                                transfer_item_id=item.id,
                                source_batch_id=src_batch.id,
                                batch_number=src_batch.batch_number,
                                expiry_date=src_batch.expiry_date,
                                unit_cost=src_batch.unit_cost,
                                dispatched_quantity=take,
                            )
                        )
                        running_new = running_prev - take
                        db.add(
                            StockMovement(
                                tenant_id=tenant_id,
                                product_id=item.product_id,
                                store_id=transfer.source_store_id,
                                batch_id=src_batch.id,
                                movement_type="transfer_out",
                                quantity=take,
                                previous_stock=running_prev,
                                new_stock=running_new,
                                reference_id=transfer.id,
                                reference_type="store_transfer",
                                notes=f"Dispatched batch {src_batch.batch_number} to store {transfer.destination_store_id}",
                                created_by=user_id,
                            )
                        )
                        running_prev = running_new
                else:
                    inv_svc._assert_no_residual_active_batches(tenant_id, transfer.source_store_id, product)
                    src_inv.quantity -= qty_dec
                    new_stock = src_inv.quantity
                    db.add(
                        StockMovement(
                            tenant_id=tenant_id,
                            product_id=item.product_id,
                            store_id=transfer.source_store_id,
                            batch_id=None,
                            movement_type="transfer_out",
                            quantity=qty_dec,
                            previous_stock=prev_stock,
                            new_stock=new_stock,
                            reference_id=transfer.id,
                            reference_type="store_transfer",
                            notes=f"Dispatched to store {transfer.destination_store_id}",
                            created_by=user_id,
                        )
                    )

            StoreTransferRepository.update(db, transfer)
        except Exception as exc:
            StoreTransferService._rollback_and_raise(db, exc)

        cache_delete_pattern(f"inventory:{tenant_id}:*")
        updated = StoreTransferRepository.get_by_id(db, transfer.id, tenant_id=tenant_id)
        try:
            from app.services.notification_events import emit_transfer_event
            emit_transfer_event(
                db,
                transfer=updated,
                tenant_id=tenant_id,
                event_type="dispatched",
                actor_user_id=user_id,
            )
        except Exception:
            pass
        return updated

    @staticmethod
    def receive_transfer(
        db: Session,
        transfer_id: int,
        tenant_id: int,
        user_id: Optional[int] = None,
    ):
        StoreTransferService.get_transfer(
            db,
            transfer_id,
            tenant_id=tenant_id,
        )

        inv_svc = InventoryService(db)
        try:
            transfer = (
                db.query(StoreTransfer)
                .populate_existing()
                .filter(StoreTransfer.id == transfer_id)
                .with_for_update()
                .first()
            )
            if not transfer:
                raise ValueError("Transfer not found")

            if transfer.status != "Dispatched":
                raise ValueError("Only dispatched transfers can be received")

            claimed = (
                db.query(StoreTransfer)
                .filter(StoreTransfer.id == transfer_id, StoreTransfer.status == "Dispatched")
                .update({StoreTransfer.status: "Received"}, synchronize_session=False)
            )
            if claimed == 0:
                raise ValueError("Only dispatched transfers can be received")
            transfer.status = "Received"

            destination_store = (
                db.query(Store)
                .filter(Store.id == transfer.destination_store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not destination_store or not destination_store.is_active:
                raise ValueError("Destination store is inactive or has been deleted")

            sorted_items = sorted(
                transfer.items,
                key=lambda it: (it.product_id, it.id),
            )
            for item in sorted_items:
                qty_dec = Decimal(str(item.quantity))
                product = (
                    db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .with_for_update()
                    .first()
                )
                if not product:
                    raise ValueError(f"Product {item.product_id} not found")

                dst_inv = inv_svc._get_or_create_inventory(
                    tenant_id,
                    transfer.destination_store_id,
                    item.product_id,
                    for_update=True,
                )
                prev_stock = dst_inv.quantity

                if getattr(product, "track_batch", False):
                    allocations = (
                        db.query(StoreTransferBatchAllocation)
                        .filter(StoreTransferBatchAllocation.transfer_item_id == item.id)
                        .order_by(StoreTransferBatchAllocation.id.asc())
                        .with_for_update()
                        .all()
                    )
                    if not allocations:
                        raise ValueError(
                            f"Missing source batch allocations for batch-tracked transfer item #{item.id} (product #{item.product_id}); "
                            "cannot create destination stock without source batch records."
                        )

                    running_prev = prev_stock
                    total_inward = Decimal("0")
                    for alloc in allocations:
                        take = alloc.dispatched_quantity
                        dst_batch = inv_svc._acquire_or_create_product_batch(
                            tenant_id=tenant_id,
                            store_id=transfer.destination_store_id,
                            product=product,
                            effective_batch_number=alloc.batch_number,
                            expiry_date=alloc.expiry_date,
                            unit_cost=alloc.unit_cost,
                            qty_dec=take,
                        )
                        inv_svc._sync_batch_mirror(
                            tenant_id=tenant_id,
                            store_id=transfer.destination_store_id,
                            product_id=item.product_id,
                            batch=dst_batch,
                        )
                        alloc.destination_batch_id = dst_batch.id
                        alloc.received_quantity = take
                        running_new = running_prev + take
                        total_inward += take
                        db.add(
                            StockMovement(
                                tenant_id=tenant_id,
                                product_id=item.product_id,
                                store_id=transfer.destination_store_id,
                                batch_id=dst_batch.id,
                                movement_type="transfer_in",
                                quantity=take,
                                previous_stock=running_prev,
                                new_stock=running_new,
                                reference_id=transfer.id,
                                reference_type="store_transfer",
                                notes=f"Received batch {dst_batch.batch_number} from store {transfer.source_store_id}",
                                created_by=user_id,
                            )
                        )
                        running_prev = running_new

                    dst_inv.quantity += total_inward
                else:
                    inv_svc._assert_no_residual_active_batches(tenant_id, transfer.destination_store_id, product)
                    dst_inv.quantity += qty_dec
                    db.add(
                        StockMovement(
                            tenant_id=tenant_id,
                            product_id=item.product_id,
                            store_id=transfer.destination_store_id,
                            batch_id=None,
                            movement_type="transfer_in",
                            quantity=qty_dec,
                            previous_stock=prev_stock,
                            new_stock=dst_inv.quantity,
                            reference_id=transfer.id,
                            reference_type="store_transfer",
                            notes=f"Received from store {transfer.source_store_id}",
                            created_by=user_id,
                        )
                    )

            StoreTransferRepository.update(db, transfer)
        except Exception as exc:
            StoreTransferService._rollback_and_raise(db, exc)

        cache_delete_pattern(f"inventory:{tenant_id}:*")
        updated = StoreTransferRepository.get_by_id(db, transfer.id, tenant_id=tenant_id)
        try:
            from app.services.notification_events import emit_transfer_event
            emit_transfer_event(
                db,
                transfer=updated,
                tenant_id=tenant_id,
                event_type="received",
                actor_user_id=user_id,
            )
        except Exception:
            pass
        return updated

    @staticmethod
    def receive_with_discrepancy(
        db: Session,
        transfer_id: int,
        discrepancy_data: StoreTransferDiscrepancyRequest,
        tenant_id: int,
        user_id: Optional[int] = None,
    ):
        StoreTransferService.get_transfer(
            db,
            transfer_id,
            tenant_id=tenant_id,
        )

        inv_svc = InventoryService(db)
        try:
            transfer = (
                db.query(StoreTransfer)
                .populate_existing()
                .filter(StoreTransfer.id == transfer_id)
                .with_for_update()
                .first()
            )
            if not transfer:
                raise ValueError("Transfer not found")

            if transfer.status != "Dispatched":
                raise ValueError("Only dispatched transfers can be received with discrepancy")

            claimed = (
                db.query(StoreTransfer)
                .filter(StoreTransfer.id == transfer_id, StoreTransfer.status == "Dispatched")
                .update({StoreTransfer.status: "Received"}, synchronize_session=False)
            )
            if claimed == 0:
                raise ValueError("Only dispatched transfers can be received with discrepancy")
            transfer.status = "Received"

            destination_store = (
                db.query(Store)
                .filter(Store.id == transfer.destination_store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not destination_store or not destination_store.is_active:
                raise ValueError("Destination store is inactive or has been deleted")

            transfer_items_map = {item.product_id: item for item in transfer.items}
            req_items_map = {item.product_id: item for item in discrepancy_data.items}

            for pid, d_item in req_items_map.items():
                if pid not in transfer_items_map:
                    raise ValueError(f"Product {pid} was not part of this transfer")
                orig_qty = Decimal(str(transfer_items_map[pid].quantity or 0))
                total_accounted = (
                    Decimal(str(d_item.received_quantity))
                    + Decimal(str(d_item.damaged_quantity))
                    + Decimal(str(d_item.missing_quantity))
                )
                if total_accounted != orig_qty:
                    raise ValueError(
                        f"Product {pid}: sum of received ({d_item.received_quantity}), "
                        f"damaged ({d_item.damaged_quantity}), and missing ({d_item.missing_quantity}) "
                        f"must equal dispatched quantity ({orig_qty})"
                    )

            for pid in transfer_items_map:
                if pid not in req_items_map:
                    raise ValueError(f"Product {pid} is missing from the discrepancy receipt details")

            items_response_data = []
            total_dispatched = Decimal("0")
            total_received = Decimal("0")
            total_damaged = Decimal("0")
            total_missing = Decimal("0")

            sorted_items = sorted(
                transfer.items,
                key=lambda it: (it.product_id, it.id),
            )
            for item in sorted_items:
                d_item = req_items_map[item.product_id]
                dispatched_qty = Decimal(str(item.quantity or 0))
                rcv_qty = Decimal(str(d_item.received_quantity))
                dmg_qty = Decimal(str(d_item.damaged_quantity))
                miss_qty = Decimal(str(d_item.missing_quantity))

                total_dispatched += dispatched_qty
                total_received += rcv_qty
                total_damaged += dmg_qty
                total_missing += miss_qty

                product = (
                    db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .with_for_update()
                    .first()
                )
                if not product:
                    raise ValueError(f"Product {item.product_id} not found")

                is_batch_tracked = bool(getattr(product, "track_batch", False))
                if is_batch_tracked:
                    allocations = (
                        db.query(StoreTransferBatchAllocation)
                        .filter(StoreTransferBatchAllocation.transfer_item_id == item.id)
                        .order_by(StoreTransferBatchAllocation.id.asc())
                        .with_for_update()
                        .all()
                    )
                    if not allocations:
                        raise ValueError(
                            f"Missing source batch allocations for batch-tracked transfer item #{item.id} (product #{item.product_id}); "
                            "cannot process receipt without source batch records."
                        )

                    dst_inv = inv_svc._get_or_create_inventory(
                        tenant_id,
                        transfer.destination_store_id,
                        item.product_id,
                        for_update=True,
                    )

                    alloc_outcomes: dict[int, tuple[Decimal, Decimal, Decimal]] = {}
                    breakdown_list = getattr(d_item, "batch_breakdown", None)
                    if breakdown_list:
                        alloc_by_bn = {a.batch_number: a for a in allocations}
                        sum_r = Decimal("0")
                        sum_d = Decimal("0")
                        sum_m = Decimal("0")
                        for entry in breakdown_list:
                            matched = alloc_by_bn.get(entry.batch_number)
                            if not matched:
                                raise ValueError(
                                    f"Batch '{entry.batch_number}' was not dispatched on transfer item #{item.id}"
                                )
                            er = Decimal(str(entry.received_quantity))
                            ed = Decimal(str(entry.damaged_quantity))
                            em = Decimal(str(entry.missing_quantity))
                            if er + ed + em != matched.dispatched_quantity:
                                raise ValueError(
                                    f"Batch '{entry.batch_number}': received+damaged+missing ({er+ed+em}) != dispatched ({matched.dispatched_quantity})"
                                )
                            alloc_outcomes[matched.id] = (er, ed, em)
                            sum_r += er
                            sum_d += ed
                            sum_m += em
                        if (
                            len(alloc_outcomes) != len(allocations)
                            or sum_r != Decimal(str(rcv_qty))
                            or sum_d != Decimal(str(dmg_qty))
                            or sum_m != Decimal(str(miss_qty))
                        ):
                            raise ValueError(
                                f"Product {item.product_id}: batch_breakdown totals must cover all dispatched batches and match item totals"
                            )
                    else:
                        rem_r = Decimal(str(rcv_qty))
                        rem_d = Decimal(str(dmg_qty))
                        rem_m = Decimal(str(miss_qty))
                        for alloc in allocations:
                            cap = alloc.dispatched_quantity
                            ar = min(cap, rem_r)
                            rem_r -= ar
                            cap -= ar
                            ad = min(cap, rem_d)
                            rem_d -= ad
                            cap -= ad
                            am = min(cap, rem_m)
                            rem_m -= am
                            alloc_outcomes[alloc.id] = (ar, ad, am)

                    running_dst = dst_inv.quantity
                    total_dst_added = Decimal("0")
                    for alloc in allocations:
                        ar, ad, am = alloc_outcomes[alloc.id]
                        alloc.received_quantity = ar
                        alloc.damaged_quantity = ad
                        alloc.missing_quantity = am

                        if ar > Decimal("0"):
                            dst_batch = inv_svc._acquire_or_create_product_batch(
                                tenant_id=tenant_id,
                                store_id=transfer.destination_store_id,
                                product=product,
                                effective_batch_number=alloc.batch_number,
                                expiry_date=alloc.expiry_date,
                                unit_cost=alloc.unit_cost,
                                qty_dec=ar,
                            )
                            inv_svc._sync_batch_mirror(
                                tenant_id=tenant_id,
                                store_id=transfer.destination_store_id,
                                product_id=item.product_id,
                                batch=dst_batch,
                            )
                            alloc.destination_batch_id = dst_batch.id
                            next_dst = running_dst + ar
                            total_dst_added += ar
                            db.add(
                                StockMovement(
                                    tenant_id=tenant_id,
                                    product_id=item.product_id,
                                    store_id=transfer.destination_store_id,
                                    batch_id=dst_batch.id,
                                    movement_type="transfer_in",
                                    quantity=ar,
                                    previous_stock=running_dst,
                                    new_stock=next_dst,
                                    reference_id=transfer.id,
                                    reference_type="store_transfer",
                                    notes=f"Received batch {dst_batch.batch_number} from store {transfer.source_store_id}",
                                    created_by=user_id,
                                )
                            )
                            running_dst = next_dst

                        if ad > Decimal("0"):
                            db.add(
                                StockMovement(
                                    tenant_id=tenant_id,
                                    product_id=item.product_id,
                                    store_id=transfer.destination_store_id,
                                    batch_id=alloc.source_batch_id,
                                    movement_type="damaged_in_transit",
                                    quantity=ad,
                                    previous_stock=Decimal("0.0000"),
                                    new_stock=Decimal("0.0000"),
                                    reference_id=transfer.id,
                                    reference_type="store_transfer",
                                    notes=d_item.remarks or f"Goods damaged in transit (batch {alloc.batch_number})",
                                    created_by=user_id,
                                )
                            )

                        if am > Decimal("0"):
                            db.add(
                                StockMovement(
                                    tenant_id=tenant_id,
                                    product_id=item.product_id,
                                    store_id=transfer.destination_store_id,
                                    batch_id=alloc.source_batch_id,
                                    movement_type="missing_in_transit",
                                    quantity=am,
                                    previous_stock=Decimal("0.0000"),
                                    new_stock=Decimal("0.0000"),
                                    reference_id=transfer.id,
                                    reference_type="store_transfer",
                                    notes=d_item.remarks or f"Goods missing in transit (batch {alloc.batch_number})",
                                    created_by=user_id,
                                )
                            )

                    if total_dst_added > Decimal("0"):
                        dst_inv.quantity += total_dst_added
                else:
                    if rcv_qty > 0:
                        dst_inv = inv_svc._get_or_create_inventory(
                            tenant_id,
                            transfer.destination_store_id,
                            item.product_id,
                            for_update=True,
                        )
                        inv_svc._assert_no_residual_active_batches(tenant_id, transfer.destination_store_id, product)
                        rcv_dec = Decimal(str(rcv_qty))
                        prev_stock = dst_inv.quantity
                        dst_inv.quantity += rcv_dec
                        db.add(
                            StockMovement(
                                tenant_id=tenant_id,
                                product_id=item.product_id,
                                store_id=transfer.destination_store_id,
                                batch_id=None,
                                movement_type="transfer_in",
                                quantity=rcv_dec,
                                previous_stock=prev_stock,
                                new_stock=dst_inv.quantity,
                                reference_id=transfer.id,
                                reference_type="store_transfer",
                                notes=f"Received from store {transfer.source_store_id}",
                                created_by=user_id,
                            )
                        )

                    if dmg_qty > 0:
                        db.add(
                            StockMovement(
                                tenant_id=tenant_id,
                                product_id=item.product_id,
                                store_id=transfer.destination_store_id,
                                movement_type="damaged_in_transit",
                                quantity=Decimal(str(dmg_qty)),
                                previous_stock=Decimal("0.0000"),
                                new_stock=Decimal("0.0000"),
                                reference_id=transfer.id,
                                reference_type="store_transfer",
                                notes=d_item.remarks or "Goods received damaged during inter-store transit",
                                created_by=user_id,
                            )
                        )

                    if miss_qty > 0:
                        db.add(
                            StockMovement(
                                tenant_id=tenant_id,
                                product_id=item.product_id,
                                store_id=transfer.destination_store_id,
                                movement_type="missing_in_transit",
                                quantity=Decimal(str(miss_qty)),
                                previous_stock=Decimal("0.0000"),
                                new_stock=Decimal("0.0000"),
                                reference_id=transfer.id,
                                reference_type="store_transfer",
                                notes=d_item.remarks or "Goods missing / short received during inter-store transit",
                                created_by=user_id,
                            )
                        )

                items_response_data.append({
                    "product_id": item.product_id,
                    "product_name": item.product.name if item.product else None,
                    "sku": item.product.sku if item.product else None,
                    "dispatched_quantity": dispatched_qty,
                    "received_quantity": rcv_qty,
                    "damaged_quantity": dmg_qty,
                    "missing_quantity": miss_qty,
                    "remarks": d_item.remarks,
                })

            StoreTransferRepository.update(db, transfer)
        except Exception as exc:
            StoreTransferService._rollback_and_raise(db, exc)

        cache_delete_pattern(f"inventory:{tenant_id}:*")
        has_disc = (total_damaged > 0) or (total_missing > 0)
        return {
            "transfer_id": transfer.id,
            "transfer_number": transfer.transfer_number,
            "source_store_id": transfer.source_store_id,
            "source_store_name": transfer.source_store.name if transfer.source_store else None,
            "destination_store_id": transfer.destination_store_id,
            "destination_store_name": transfer.destination_store.name if transfer.destination_store else None,
            "status": transfer.status,
            "has_discrepancy": has_disc,
            "total_dispatched_quantity": total_dispatched,
            "total_received_quantity": total_received,
            "total_damaged_quantity": total_damaged,
            "total_missing_quantity": total_missing,
            "discrepancy_notes": discrepancy_data.notes,
            "items": items_response_data,
            "message": "Transfer received with discrepancy logged successfully" if has_disc else "Transfer received successfully without discrepancy",
        }

    @staticmethod
    def get_summary(
        db: Session,
        tenant_id: int,
        store_id: int | None = None,
    ):
        query = (
            db.query(StoreTransfer)
            .options(
                joinedload(StoreTransfer.items).joinedload(StoreTransferItem.product),
                joinedload(StoreTransfer.source_store),
                joinedload(StoreTransfer.destination_store),
                joinedload(StoreTransfer.approver),
            )
            .join(Store, StoreTransfer.source_store_id == Store.id)
            .filter(Store.tenant_id == tenant_id)
        )

        if store_id is not None:
            query = query.filter(
                (StoreTransfer.source_store_id == store_id) | (StoreTransfer.destination_store_id == store_id)
            )

        all_transfers = query.order_by(StoreTransfer.id.desc()).all()

        total_transfers = len(all_transfers)
        pending_count = 0
        approved_count = 0
        dispatched_count = 0
        received_count = 0
        rejected_count = 0
        total_units = 0

        source_counts = Counter()
        dest_counts = Counter()
        store_names = {}
        prod_quantities = defaultdict(int)
        prod_meta = {}

        for t in all_transfers:
            s_val = (t.status or "").lower()
            if s_val == "pending":
                pending_count += 1
            elif s_val == "approved":
                approved_count += 1
            elif s_val == "dispatched":
                dispatched_count += 1
            elif s_val == "received":
                received_count += 1
            elif s_val == "rejected":
                rejected_count += 1

            if t.source_store_id:
                source_counts[t.source_store_id] += 1
                if t.source_store and t.source_store_id not in store_names:
                    store_names[t.source_store_id] = t.source_store.name

            if t.destination_store_id:
                dest_counts[t.destination_store_id] += 1
                if t.destination_store and t.destination_store_id not in store_names:
                    store_names[t.destination_store_id] = t.destination_store.name

            for item in t.items:
                qty = Decimal(str(item.quantity or 0))
                total_units += qty
                prod_quantities[item.product_id] += qty
                if item.product and item.product_id not in prod_meta:
                    prod_meta[item.product_id] = (item.product.name, item.product.sku)

        top_sources = [
            {
                "store_id": sid,
                "store_name": store_names.get(sid, f"Store {sid}"),
                "transfer_count": cnt,
            }
            for sid, cnt in source_counts.most_common(5)
        ]

        top_dests = [
            {
                "store_id": sid,
                "store_name": store_names.get(sid, f"Store {sid}"),
                "transfer_count": cnt,
            }
            for sid, cnt in dest_counts.most_common(5)
        ]

        sorted_prods = sorted(prod_quantities.items(), key=lambda x: x[1], reverse=True)[:5]
        top_products = []
        for pid, qty in sorted_prods:
            p_name, p_sku = prod_meta.get(pid, (f"Product {pid}", None))
            top_products.append({
                "product_id": pid,
                "product_name": p_name,
                "sku": p_sku,
                "total_quantity": qty,
            })

        recent_list = []
        for t in all_transfers[:5]:
            recent_list.append({
                "id": t.id,
                "transfer_number": t.transfer_number,
                "source_store_name": t.source_store.name if t.source_store else None,
                "destination_store_name": t.destination_store.name if t.destination_store else None,
                "status": t.status,
                "created_at": t.created_at,
                "total_items": len(t.items),
            })

        return {
            "total_transfers": total_transfers,
            "pending_transfers": pending_count,
            "approved_transfers": approved_count,
            "dispatched_transfers": dispatched_count,
            "received_transfers": received_count,
            "rejected_transfers": rejected_count,
            "in_transit_transfers": dispatched_count,
            "total_units_transferred": total_units,
            "top_source_stores": top_sources,
            "top_destination_stores": top_dests,
            "top_transferred_products": top_products,
            "recent_transfers": recent_list,
        }
