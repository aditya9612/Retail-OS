from datetime import datetime
from decimal import Decimal
from typing import Optional
import uuid

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictException
from app.core.security import enforce_single_store_access, resolve_effective_store_id

from app.models.customer import Customer, CustomerWallet, WalletTransaction
from app.models.inventory import Inventory, StockMovement
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.order_item_batch_allocation import OrderItemBatchAllocation
from app.models.order_return import OrderReturn, OrderReturnItem
from app.models.product import Product
from app.repositories.order_return_repo import OrderReturnRepository
from app.services.batch_allocation_service import BatchAllocationService
from app.schemas.order_return import (
    OrderReturnCreate,
    OrderReturnExchangeRequest,
    OrderReturnSlipItem,
    OrderReturnSlipResponse,
    OrderReturnStatusUpdate,
    OrderReturnUpdate,
)
from app.utils.constants import StockMovementType
from app.utils.validators import validate_quantity_for_uom


class OrderReturnService:

    VALID_STATUS_TRANSITIONS = {
        "requested": {"approved", "rejected"},
        "approved": {"completed"},
        "rejected": set(),
        "completed": set(),
    }

    @staticmethod
    def _notify_return_sms(
        db: Session,
        tenant_id: int,
        order_return: OrderReturn,
        status_label: str,
        reason: Optional[str] = None,
    ) -> None:
        order = getattr(order_return, "order", None)
        if not order:
            return
        try:
            from app.services.sms_service import SMSService

            SMSService(db).send_return_status_sms(
                tenant_id=tenant_id,
                store_id=order.store_id,
                customer_id=order.customer_id,
                order_id=order.id,
                order_number=order.order_number,
                return_number=getattr(order_return, "return_number", None),
                status_label=status_label,
                refund_amount=getattr(order_return, "refund_amount", None),
                reason=reason,
            )
        except Exception:
            pass

    @staticmethod
    def _build_validated_return_items(
        db: Session,
        tenant_id: int,
        order: Order,
        items_in: list,
        exclude_return_id: Optional[int] = None,
    ) -> tuple[list[OrderReturnItem], Decimal]:
        """Validate return items against order items and remaining returnable quantities."""
        return_items: list[OrderReturnItem] = []
        total_amount = Decimal("0.00")
        order_items_map = {item.id: item for item in order.items} if order.items else {}

        for item_in in items_in:
            if item_in.order_item_id not in order_items_map:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Order item with ID {item_in.order_item_id} does not belong to order {order.id}",
                )

            order_item = order_items_map[item_in.order_item_id]
            prod_obj = order_item.product or db.scalar(
                select(Product).where(Product.id == order_item.product_id, Product.tenant_id == tenant_id)
            )
            try:
                ret_qty_dec = validate_quantity_for_uom(
                    item_in.quantity,
                    unit=getattr(prod_obj, "unit", "pcs") if prod_obj else "pcs",
                    field_name=f"Return quantity (product {order_item.product_id})",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("100000"),
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(exc),
                ) from exc

            ret_qty_query = (
                select(func.coalesce(func.sum(OrderReturnItem.quantity), 0))
                .join(OrderReturn, OrderReturn.id == OrderReturnItem.order_return_id)
                .where(
                    OrderReturnItem.tenant_id == tenant_id,
                    OrderReturnItem.order_item_id == item_in.order_item_id,
                    OrderReturn.status.in_(["requested", "approved", "completed"]),
                )
            )
            if exclude_return_id is not None:
                ret_qty_query = ret_qty_query.where(OrderReturn.id != exclude_return_id)

            already_returned = Decimal(str(db.scalar(ret_qty_query) or 0))
            available_qty = Decimal(str(order_item.quantity or 0)) - already_returned
            if ret_qty_dec > available_qty:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Cannot return {ret_qty_dec} units for order item {item_in.order_item_id}. "
                        f"Only {max(Decimal('0'), available_qty)} units available for return."
                    ),
                )

            item_total = Decimal(str(order_item.unit_price)) * ret_qty_dec
            total_amount += item_total

            return_items.append(
                OrderReturnItem(
                    tenant_id=tenant_id,
                    order_item_id=order_item.id,
                    product_id=order_item.product_id,
                    quantity=ret_qty_dec,
                    unit_price=order_item.unit_price,
                    total_amount=item_total,
                    condition=item_in.condition or "sellable",
                    reason=None,
                )
            )

        return return_items, total_amount

    @staticmethod
    def create_return(
        db: Session,
        data: OrderReturnCreate,
        tenant_id: int,
        user_id: Optional[int] = None,
        user=None,
    ) -> OrderReturn:
        if not tenant_id or tenant_id <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid tenant ID",
            )

        order = db.scalar(
            select(Order).where(
                Order.id == data.order_id,
                Order.tenant_id == tenant_id,
            )
        )

        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID {data.order_id} not found",
            )

        if user is not None:
            enforce_single_store_access(
                db,
                user,
                order.store_id,
                cross_store_msg="Access denied: cannot create return for another store",
                not_found_msg=f"Order with ID {data.order_id} not found",
            )

        customer = db.scalar(
            select(Customer).where(
                Customer.id == data.customer_id,
                Customer.tenant_id == tenant_id,
            )
        )

        if not customer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Customer with ID {data.customer_id} not found",
            )

        if order.customer_id is not None and order.customer_id != data.customer_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order does not belong to the specified customer",
            )

        existing_return = db.scalar(
            select(OrderReturn).where(
                OrderReturn.order_id == data.order_id,
                OrderReturn.tenant_id == tenant_id,
                OrderReturn.status.in_(["requested", "approved"]),
            )
        )

        if existing_return:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Active return already exists for order {data.order_id}",
            )

        # Process return items
        return_items: list[OrderReturnItem] = []
        total_amount = Decimal("0.00")

        if data.items and len(data.items) > 0:
            return_items, total_amount = OrderReturnService._build_validated_return_items(
                db=db,
                tenant_id=tenant_id,
                order=order,
                items_in=data.items,
            )
        elif order.items and len(order.items) > 0:
            # Auto-populate all unreturned items from the order
            for order_item in order.items:
                already_returned = db.scalar(
                    select(func.coalesce(func.sum(OrderReturnItem.quantity), 0))
                    .join(OrderReturn, OrderReturn.id == OrderReturnItem.order_return_id)
                    .where(
                        OrderReturnItem.tenant_id == tenant_id,
                        OrderReturnItem.order_item_id == order_item.id,
                        OrderReturn.status.in_(["requested", "approved", "completed"]),
                    )
                ) or 0

                available_qty = order_item.quantity - already_returned
                if available_qty > 0:
                    item_total = Decimal(str(order_item.unit_price)) * Decimal(str(available_qty))
                    total_amount += item_total

                    return_item = OrderReturnItem(
                        tenant_id=tenant_id,
                        order_item_id=order_item.id,
                        product_id=order_item.product_id,
                        quantity=available_qty,
                        unit_price=order_item.unit_price,
                        total_amount=item_total,
                        condition="sellable",
                        reason=None,
                    )
                    return_items.append(return_item)

        return_number = f"RMA-{datetime.utcnow().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

        order_return = OrderReturn(
            tenant_id=tenant_id,
            order_id=data.order_id,
            customer_id=data.customer_id,
            return_number=return_number,
            return_type=data.return_type or "refund",
            reason=data.reason.strip(),
            remarks=data.remarks.strip() if data.remarks else None,
            status="requested",
            total_amount=total_amount,
            refund_amount=Decimal("0.00"),
            created_by_id=user_id,
            items=return_items,
        )

        return OrderReturnRepository.create(
            db,
            order_return,
        )

    @staticmethod
    def get_return(
        db: Session,
        return_id: int,
        tenant_id: int,
        user=None,
    ) -> OrderReturn:
        if return_id <= 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Return not found",
            )

        order_return = OrderReturnRepository.get_by_id(
            db,
            return_id,
            tenant_id,
        )

        if not order_return:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Return with ID {return_id} not found",
            )

        if user is not None:
            order_store_id = order_return.order.store_id if getattr(order_return, "order", None) else None
            if order_store_id is None and order_return.order_id:
                ord_row = db.query(Order.store_id).filter(Order.id == order_return.order_id, Order.tenant_id == tenant_id).first()
                order_store_id = ord_row[0] if ord_row else None
            enforce_single_store_access(
                db,
                user,
                order_store_id,
                cross_store_msg="Access denied: order return belongs to another store",
                not_found_msg=f"Return with ID {return_id} not found",
            )

        return order_return

    @staticmethod
    def list_returns(
        db: Session,
        tenant_id: int,
        skip: int = 0,
        limit: int = 20,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        customer_id: Optional[int] = None,
        order_id: Optional[int] = None,
        search: Optional[str] = None,
        user=None,
    ) -> list[OrderReturn]:
        if tenant_id <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid tenant ID",
            )

        if user is not None:
            store_id = resolve_effective_store_id(
                db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view order returns for another store",
            )

        if skip < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Skip cannot be negative",
            )

        if limit <= 0 or limit > 100:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Limit must be between 1 and 100",
            )

        return OrderReturnRepository.list(
            db,
            tenant_id=tenant_id,
            skip=skip,
            limit=limit,
            store_id=store_id,
            status=status,
            customer_id=customer_id,
            order_id=order_id,
            search=search,
        )

    @staticmethod
    def list_returns_with_counts(
        db: Session,
        tenant_id: int,
        skip: int = 0,
        limit: int = 20,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        customer_id: Optional[int] = None,
        order_id: Optional[int] = None,
        search: Optional[str] = None,
        user=None,
    ) -> dict:
        from app.models.order_return import OrderReturn
        from app.utils.pagination import compute_total_pages, count_by_status
        if user is not None:
            store_id = resolve_effective_store_id(
                db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view order returns for another store",
            )
        items = OrderReturnService.list_returns(
            db=db,
            tenant_id=tenant_id,
            skip=skip,
            limit=limit,
            store_id=store_id,
            status=status,
            customer_id=customer_id,
            order_id=order_id,
            search=search,
        )
        total = OrderReturnService.count_returns(
            db=db,
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            customer_id=customer_id,
            order_id=order_id,
            search=search,
        )
        counts = count_by_status(
            db,
            OrderReturn,
            tenant_id,
            OrderReturn.status,
            statuses=("requested", "approved", "completed", "rejected"),
            extra_filters=[Order.store_id == store_id] if store_id is not None else None,
            joins=[(Order, OrderReturn.order_id == Order.id)] if store_id is not None else None,
        )
        page = (skip // limit) + 1 if limit > 0 else 1
        return {
            "success": True,
            "message": "Order returns retrieved successfully" if items else "No order returns found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": limit,
            "total_pages": compute_total_pages(total, limit),
            "counts": counts,
        }

    @staticmethod
    def count_returns(
        db: Session,
        tenant_id: int,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        customer_id: Optional[int] = None,
        order_id: Optional[int] = None,
        search: Optional[str] = None,
        user=None,
    ) -> int:
        if user is not None:
            store_id = resolve_effective_store_id(
                db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view order returns for another store",
            )
        return OrderReturnRepository.count(
            db,
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            customer_id=customer_id,
            order_id=order_id,
            search=search,
        )

    @staticmethod
    def get_stats(
        db: Session,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        if user is not None:
            store_id = resolve_effective_store_id(
                db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view order return stats for another store",
            )
        return OrderReturnRepository.get_stats(
            db,
            tenant_id=tenant_id,
            store_id=store_id,
        )

    @staticmethod
    def update_return(
        db: Session,
        return_id: int,
        data: OrderReturnUpdate,
        tenant_id: int,
        user=None,
    ) -> OrderReturn:
        order_return = OrderReturnService.get_return(
            db,
            return_id,
            tenant_id,
            user=user,
        )

        if order_return.status in {"completed", "rejected"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Return cannot be updated when status is '{order_return.status}'",
            )

        if (
            data.reason is None
            and data.remarks is None
            and data.return_type is None
            and data.items is None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one field is required for update",
            )

        if order_return.status != "requested" and (data.return_type is not None or data.items is not None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot modify return_type or items when return status is '{order_return.status}'",
            )

        if data.reason is not None:
            order_return.reason = data.reason.strip()

        if data.remarks is not None:
            order_return.remarks = data.remarks.strip()

        if data.return_type is not None:
            order_return.return_type = data.return_type

        if data.items is not None:
            order = order_return.order or db.scalar(
                select(Order).where(Order.id == order_return.order_id, Order.tenant_id == tenant_id)
            )
            if not order:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Associated order {order_return.order_id} not found",
                )
            new_items, new_total = OrderReturnService._build_validated_return_items(
                db=db,
                tenant_id=tenant_id,
                order=order,
                items_in=data.items,
                exclude_return_id=order_return.id,
            )
            order_return.items.clear()
            order_return.items.extend(new_items)
            order_return.total_amount = new_total

        return OrderReturnRepository.update(
            db,
            order_return,
        )

    @staticmethod
    def update_status(
        db: Session,
        return_id: int,
        data: OrderReturnStatusUpdate,
        tenant_id: int,
        user_id: Optional[int] = None,
        user=None,
    ) -> OrderReturn:
        new_status = data.status.strip().lower()

        if new_status == "approved":
            return OrderReturnService.approve_return(
                db=db,
                return_id=return_id,
                tenant_id=tenant_id,
                user_id=user_id,
                user=user,
            )
        elif new_status == "rejected":
            return OrderReturnService.reject_return(
                db=db,
                return_id=return_id,
                tenant_id=tenant_id,
                remarks=data.remarks,
                user_id=user_id,
                user=user,
            )
        elif new_status == "completed":
            return OrderReturnService.complete_return(
                db=db,
                return_id=return_id,
                tenant_id=tenant_id,
                user_id=user_id,
                user=user,
            )

        order_return = OrderReturnService.get_return(
            db,
            return_id,
            tenant_id,
            user=user,
        )
        current_status = order_return.status

        if current_status == new_status:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Return is already in '{current_status}' status",
            )

        allowed_statuses = OrderReturnService.VALID_STATUS_TRANSITIONS.get(
            current_status,
            set(),
        )

        if new_status not in allowed_statuses:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid status transition: {current_status} -> {new_status}",
            )

        order_return.status = new_status
        order_return.remarks = data.remarks.strip()

        return OrderReturnRepository.update(
            db,
            order_return,
        )

    @staticmethod
    def approve_return(
        db: Session,
        return_id: int,
        tenant_id: int,
        user_id: Optional[int] = None,
        user=None,
    ) -> OrderReturn:
        order_return = OrderReturnService.get_return(
            db,
            return_id,
            tenant_id,
            user=user,
        )

        if order_return.status != "requested":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only requested returns can be approved",
            )

        order_return.status = "approved"
        order_return.approved_by_id = user_id
        order_return.approved_at = datetime.utcnow()

        updated = OrderReturnRepository.update(
            db,
            order_return,
        )
        OrderReturnService._notify_return_sms(db, tenant_id, updated, "approved")
        try:
            from app.services.notification_events import emit_return_event
            emit_return_event(db, order_return=updated, event_type="approved", actor_user_id=user_id)
        except Exception:
            pass
        return updated

    @staticmethod
    def reject_return(
        db: Session,
        return_id: int,
        tenant_id: int,
        remarks: str,
        user_id: Optional[int] = None,
        user=None,
    ) -> OrderReturn:
        order_return = OrderReturnService.get_return(
            db,
            return_id,
            tenant_id,
            user=user,
        )

        if order_return.status != "requested":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only requested returns can be rejected",
            )

        remarks = remarks.strip()
        if not remarks:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Rejection remarks are required",
            )

        order_return.status = "rejected"
        order_return.remarks = remarks
        order_return.rejection_reason = remarks
        order_return.rejected_by_id = user_id
        order_return.rejected_at = datetime.utcnow()

        updated = OrderReturnRepository.update(
            db,
            order_return,
        )
        OrderReturnService._notify_return_sms(db, tenant_id, updated, "rejected", reason=remarks)
        try:
            from app.services.notification_events import emit_return_event
            emit_return_event(
                db,
                order_return=updated,
                event_type="rejected",
                actor_user_id=user_id,
                reason=remarks,
            )
        except Exception:
            pass
        return updated

    @staticmethod
    def complete_return(
        db: Session,
        return_id: int,
        tenant_id: int,
        user_id: Optional[int] = None,
        user=None,
    ) -> OrderReturn:
        from app.services.inventory_service import InventoryService

        # Pre-lock read for tenant/store isolation (404 / 403) and parent order_id lookup
        pre_return = OrderReturnService.get_return(
            db,
            return_id,
            tenant_id,
            user=user,
        )
        order_id = pre_return.order_id
        actor_id = user_id or (getattr(user, "id", None) if user else None)

        try:
            # Global lock hierarchy:
            # Order -> OrderReturn -> sorted Product -> canonical Inventory ->
            # OrderItemBatchAllocation -> ProductBatch -> Customer -> CustomerWallet
            locked_order = None
            if order_id is not None:
                locked_order = (
                    db.query(Order)
                    .populate_existing()
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == tenant_id,
                    )
                    .with_for_update()
                    .first()
                )

            order_return = (
                db.query(OrderReturn)
                .populate_existing()
                .filter(
                    OrderReturn.id == return_id,
                    OrderReturn.tenant_id == tenant_id,
                )
                .with_for_update()
                .first()
            )
            if not order_return:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Return with ID {return_id} not found",
                )

            store_id = locked_order.store_id if locked_order else (
                order_return.order.store_id if getattr(order_return, "order", None) else None
            )
            if user is not None:
                enforce_single_store_access(
                    db,
                    user,
                    store_id,
                    cross_store_msg="Access denied: order return belongs to another store",
                    not_found_msg=f"Return with ID {return_id} not found",
                )

            current_status = (order_return.status or "").strip().lower()
            if current_status == "completed":
                raise ConflictException("Order return is already completed")
            if current_status != "approved":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Only approved returns can be completed",
                )

            completed_at = datetime.utcnow()
            refund_amount = Decimal(str(order_return.total_amount or 0))
            claimed = (
                db.query(OrderReturn)
                .filter(
                    OrderReturn.id == return_id,
                    OrderReturn.tenant_id == tenant_id,
                    func.lower(OrderReturn.status) == "approved",
                )
                .update(
                    {
                        OrderReturn.status: "completed",
                        OrderReturn.completed_by_id: user_id,
                        OrderReturn.completed_at: completed_at,
                        OrderReturn.refund_amount: refund_amount,
                    },
                    synchronize_session=False,
                )
            )
            if claimed == 0:
                raise ConflictException("Order return was already transitioned by another request")

            order_return.status = "completed"
            order_return.completed_by_id = user_id
            order_return.completed_at = completed_at
            order_return.refund_amount = refund_amount

            # 1. Pre-lock Product and canonical Inventory BEFORE locking allocations/batches
            if store_id and order_return.items:
                inv_svc = InventoryService(db)
                batch_alloc_svc = BatchAllocationService(db, user=user)
                sorted_pids = sorted({int(it.product_id) for it in order_return.items if it.product_id is not None})
                if sorted_pids:
                    (
                        db.query(Product)
                        .filter(
                            Product.tenant_id == tenant_id,
                            Product.id.in_(sorted_pids),
                        )
                        .order_by(Product.id.asc())
                        .with_for_update()
                        .all()
                    )
                    (
                        db.query(Inventory)
                        .filter(
                            Inventory.tenant_id == tenant_id,
                            Inventory.store_id == store_id,
                            Inventory.product_id.in_(sorted_pids),
                            Inventory.batch_id.is_(None),
                        )
                        .order_by(Inventory.store_id.asc(), Inventory.product_id.asc(), Inventory.id.asc())
                        .with_for_update()
                        .all()
                    )

                sorted_return_items = sorted(
                    order_return.items,
                    key=lambda it: (store_id, it.product_id, it.id or 0),
                )
                for item in sorted_return_items:
                    item_cond = (item.condition or "sellable").strip().lower()
                    allocations = []
                    if getattr(item, "order_item_id", None):
                        allocations = (
                            db.query(OrderItemBatchAllocation)
                            .filter(OrderItemBatchAllocation.order_item_id == item.order_item_id)
                            .order_by(OrderItemBatchAllocation.id.asc())
                            .with_for_update()
                            .all()
                        )

                    if allocations:
                        batch_alloc_svc.restore_batch_allocation(
                            tenant_id=tenant_id,
                            store_id=store_id,
                            order_item_id=item.order_item_id,
                            quantity_to_restore=Decimal(str(item.quantity)),
                            condition=item_cond,
                            reference_id=order_return.id,
                            reference_type="order_return",
                            notes=f"Restocked from Return {order_return.return_number}",
                            commit=False,
                            created_by=actor_id,
                        )
                    elif item_cond == "sellable":
                        prod = (
                            db.query(Product)
                            .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                            .with_for_update()
                            .first()
                        )
                        if prod and getattr(prod, "track_batch", False):
                            raise ConflictException(
                                f"Cannot safely restore stock for batch-tracked product #{item.product_id} "
                                f"on return #{order_return.return_number} without batch allocation records."
                            )
                        inventory = inv_svc._get_or_create_inventory(
                            tenant_id,
                            store_id,
                            item.product_id,
                            for_update=True,
                        )
                        if prod is not None:
                            inv_svc._assert_no_residual_active_batches(tenant_id, store_id, prod)
                        qty_dec = Decimal(str(item.quantity))
                        prev_stock = Decimal(str(inventory.quantity or 0))
                        inventory.quantity = prev_stock + qty_dec
                        new_stock = inventory.quantity

                        movement = StockMovement(
                            tenant_id=tenant_id,
                            store_id=store_id,
                            product_id=item.product_id,
                            batch_id=None,
                            movement_type=StockMovementType.RETURN.value,
                            quantity=qty_dec,
                            previous_stock=prev_stock,
                            new_stock=new_stock,
                            reference_id=order_return.id,
                            reference_type="order_return",
                            notes=f"Restocked from Return {order_return.return_number}",
                            created_by=actor_id,
                        )
                        db.add(movement)

            # 2. Wallet credit for store_credit returns: lock Customer -> CustomerWallet
            if order_return.return_type == "store_credit" and order_return.refund_amount > Decimal("0.00"):
                (
                    db.query(Customer)
                    .filter(
                        Customer.id == order_return.customer_id,
                        Customer.tenant_id == tenant_id,
                    )
                    .with_for_update()
                    .first()
                )
                wallet = (
                    db.query(CustomerWallet)
                    .filter(CustomerWallet.customer_id == order_return.customer_id)
                    .with_for_update()
                    .first()
                )
                if not wallet:
                    wallet = CustomerWallet(
                        customer_id=order_return.customer_id,
                        current_balance=Decimal("0.00"),
                    )
                    db.add(wallet)
                    db.flush()

                wallet.current_balance = Decimal(str(wallet.current_balance or 0)) + order_return.refund_amount
                tx = WalletTransaction(
                    wallet_id=wallet.id,
                    transaction_type="CREDIT",
                    amount=order_return.refund_amount,
                    reference_no=f"RET-{order_return.return_number}",
                    remarks=f"Store credit for return {order_return.return_number}",
                )
                db.add(tx)

            # 3. Synchronize Order Status (returned or partially_returned) under Order lock
            target_order = locked_order or order_return.order
            if target_order and target_order.items:
                total_order_qty = sum(it.quantity for it in target_order.items)
                prior_qty_rows = db.execute(
                    select(OrderReturnItem.quantity)
                    .join(OrderReturn, OrderReturn.id == OrderReturnItem.order_return_id)
                    .where(
                        OrderReturnItem.tenant_id == tenant_id,
                        OrderReturn.order_id == target_order.id,
                        OrderReturn.status == "completed",
                        OrderReturn.id != order_return.id,
                    )
                    .with_for_update()
                ).scalars().all()
                completed_returns_qty = sum(prior_qty_rows, 0)

                current_return_qty = sum(it.quantity for it in order_return.items)
                total_returned_qty = completed_returns_qty + current_return_qty

                if total_returned_qty >= total_order_qty and total_order_qty > 0:
                    target_order.status = "returned"
                elif total_returned_qty > 0:
                    target_order.status = "partially_returned"

            OrderReturnRepository.update(db, order_return, commit=False)
            db.commit()
            db.refresh(order_return)
            OrderReturnService._notify_return_sms(db, tenant_id, order_return, "completed")
            try:
                from app.services.notification_events import emit_return_event
                emit_return_event(db, order_return=order_return, event_type="completed")
            except Exception:
                pass
            return order_return
        except OperationalError as exc:
            db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            db.rollback()
            raise

    @staticmethod
    def process_exchange(
        db: Session,
        return_id: int,
        data: OrderReturnExchangeRequest,
        tenant_id: int,
        user_id: Optional[int] = None,
        user=None,
    ) -> OrderReturn:
        order_return = OrderReturnService.get_return(
            db,
            return_id,
            tenant_id,
            user=user,
        )

        if order_return.status not in {"approved", "completed"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot process exchange for return with status '{order_return.status}'. Must be approved or completed.",
            )

        if order_return.exchange_order_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Exchange order already created (Order ID {order_return.exchange_order_id})",
            )

        original_order = order_return.order
        if not original_order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Original order not found",
            )

        exchange_order_items: list[OrderItem] = []
        exchange_total = Decimal("0.00")

        for ex_item in data.exchange_items:
            product = db.query(Product).filter(
                Product.id == ex_item.product_id,
                Product.tenant_id == tenant_id,
            ).first()

            if not product:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Exchange product ID {ex_item.product_id} not found",
                )
            if not getattr(product, "is_active", True):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Exchange product '{product.name}' is inactive",
                )

            try:
                ex_qty_dec = validate_quantity_for_uom(
                    ex_item.quantity,
                    unit=getattr(product, "unit", None) or "pcs",
                    field_name=f"Exchange quantity (product {product.id})",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("100000"),
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(exc),
                ) from exc

            from app.services.inventory_service import InventoryService

            inv_svc = InventoryService(db)
            inv = (
                db.query(Inventory)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == original_order.store_id,
                    Inventory.product_id == product.id,
                    Inventory.batch_id.is_(None),
                )
                .with_for_update()
                .first()
            )
            if not inv:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"No inventory found in store for exchange product '{product.name}'",
                )
            if inv.quantity < ex_qty_dec:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for exchange product '{product.name}'. Available: {inv.quantity}, Required: {ex_qty_dec}",
                )

            prev_qty = inv.quantity
            if getattr(product, "track_batch", False):
                batch_chunks = inv_svc._deduct_product_batches(
                    tenant_id=tenant_id,
                    store_id=original_order.store_id,
                    product=product,
                    qty_dec=ex_qty_dec,
                    allow_expired=False,
                )
                inv.quantity -= ex_qty_dec
                running_prev = prev_qty
                for src_batch, take, _pr, _nr in batch_chunks:
                    running_new = running_prev - take
                    db.add(
                        StockMovement(
                            tenant_id=tenant_id,
                            store_id=original_order.store_id,
                            product_id=product.id,
                            batch_id=src_batch.id,
                            movement_type="stock_out",
                            quantity=take,
                            previous_stock=running_prev,
                            new_stock=running_new,
                            reference_id=order_return.id,
                            reference_type="EXCHANGE_ORDER",
                            notes=f"Exchange order stock deduction for return {order_return.return_number}",
                            created_by=user_id,
                        )
                    )
                    running_prev = running_new
            else:
                inv_svc._assert_no_residual_active_batches(tenant_id, original_order.store_id, product)
                inv.quantity -= ex_qty_dec
                db.add(
                    StockMovement(
                        tenant_id=tenant_id,
                        store_id=original_order.store_id,
                        product_id=product.id,
                        batch_id=None,
                        movement_type="stock_out",
                        quantity=ex_qty_dec,
                        previous_stock=prev_qty,
                        new_stock=inv.quantity,
                        reference_id=order_return.id,
                        reference_type="EXCHANGE_ORDER",
                        notes=f"Exchange order stock deduction for return {order_return.return_number}",
                        created_by=user_id,
                    )
                )

            unit_price = ex_item.unit_price if ex_item.unit_price is not None else product.selling_price
            item_total = Decimal(str(unit_price)) * ex_qty_dec
            exchange_total += item_total

            exchange_order_items.append(
                OrderItem(
                    product_id=product.id,
                    variant_id=ex_item.variant_id,
                    quantity=ex_qty_dec,
                    unit_price=unit_price,
                    total_amount=item_total,
                )
            )

        exchange_order_number = f"EXCH-{datetime.utcnow().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

        exchange_order = Order(
            tenant_id=tenant_id,
            store_id=original_order.store_id,
            customer_id=order_return.customer_id,
            user_id=user_id,
            order_number=exchange_order_number,
            order_type="exchange",
            status="confirmed",
            subtotal=exchange_total,
            total_amount=exchange_total,
            notes=data.notes or f"Exchange replacement for return {order_return.return_number}",
            items=exchange_order_items,
        )

        db.add(exchange_order)
        db.flush()

        order_return.exchange_order_id = exchange_order.id
        order_return.return_type = "exchange"

        db.commit()
        db.refresh(order_return)
        return order_return

    @staticmethod
    def get_return_slip(
        db: Session,
        return_id: int,
        tenant_id: int,
        user=None,
    ) -> OrderReturnSlipResponse:
        order_return = OrderReturnService.get_return(
            db,
            return_id,
            tenant_id,
            user=user,
        )

        slip_items = []
        for item in order_return.items:
            slip_items.append(
                OrderReturnSlipItem(
                    order_item_id=item.order_item_id,
                    product_id=item.product_id,
                    product_name=item.product_name,
                    sku=item.sku,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    total_amount=item.total_amount,
                    condition=item.condition,
                )
            )

        order = order_return.order
        customer = order_return.customer
        store_id = order.store_id if order else None

        branding = None
        try:
            from app.services.document_settings_service import DocumentSettingsService
            branding = DocumentSettingsService(db).resolve_branding(
                tenant_id=tenant_id,
                store_id=store_id,
            )
        except Exception:
            branding = None

        raw_store_name = order.store.name if order and getattr(order, "store", None) else None
        resolved_store_name = (
            getattr(branding, "business_name", None)
            or raw_store_name
        )

        return OrderReturnSlipResponse(
            return_id=order_return.id,
            return_number=order_return.return_number or f"RMA-{order_return.id}",
            status=order_return.status,
            return_type=order_return.return_type,
            created_at=order_return.created_at,
            order_id=order_return.order_id,
            order_number=order.order_number if order else None,
            customer_id=order_return.customer_id,
            customer_name=customer.name if customer else None,
            customer_phone=customer.phone if customer else None,
            store_id=store_id,
            store_name=resolved_store_name,
            business_name=getattr(branding, "business_name", None),
            store_address=getattr(branding, "address", None),
            store_phone=getattr(branding, "phone", None),
            gstin=(branding.gstin if branding and branding.show_gstin else None),
            footer_text=getattr(branding, "footer_text", None),
            total_amount=order_return.total_amount,
            refund_amount=order_return.refund_amount,
            reason=order_return.reason,
            remarks=order_return.remarks,
            items=slip_items,
        )

    @staticmethod
    def get_return_slip_image(
        db: Session,
        return_id: int,
        tenant_id: int,
        user=None,
    ) -> bytes:
        from app.utils.barcode_generator import generate_order_return_slip_image

        slip = OrderReturnService.get_return_slip(db, return_id, tenant_id, user=user)
        return generate_order_return_slip_image(
            return_number=slip.return_number,
            order_number=slip.order_number or f"ORD-{slip.order_id}",
            customer_name=slip.customer_name or "Retail Customer",
            customer_phone=slip.customer_phone or "N/A",
            store_name=slip.store_name or "Main Store",
            return_date=slip.created_at.strftime("%d-%b-%Y %H:%M") if slip.created_at else "N/A",
            status=slip.status.upper(),
            return_type=slip.return_type.upper(),
            items=[
                {
                    "name": it.product_name,
                    "sku": it.sku,
                    "quantity": it.quantity,
                    "condition": it.condition,
                    "total_amount": float(it.total_amount),
                }
                for it in slip.items
            ],
            total_amount=float(slip.total_amount),
            refund_amount=float(slip.refund_amount),
            reason=slip.reason,
            store_address=slip.store_address,
            store_phone=slip.store_phone,
            gstin=slip.gstin,
            footer_text=slip.footer_text,
        )

    @staticmethod
    def get_return_slip_pdf(
        db: Session,
        return_id: int,
        tenant_id: int,
        user=None,
    ) -> bytes:
        import io
        from PIL import Image
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas

        img_bytes = OrderReturnService.get_return_slip_image(db, return_id, tenant_id, user=user)
        pil_img = Image.open(io.BytesIO(img_bytes))
        img_w, img_h = pil_img.size

        page_w, page_h = A4
        max_w = page_w - 72
        max_h = page_h - 72
        scale = min(max_w / float(img_w), max_h / float(img_h))
        draw_w = img_w * scale
        draw_h = img_h * scale

        pdf_buf = io.BytesIO()
        c = canvas.Canvas(pdf_buf, pagesize=A4)
        c.drawImage(
            ImageReader(io.BytesIO(img_bytes)),
            (page_w - draw_w) / 2.0,
            (page_h - draw_h) / 2.0,
            width=draw_w,
            height=draw_h,
        )
        c.showPage()
        c.save()
        return pdf_buf.getvalue()
