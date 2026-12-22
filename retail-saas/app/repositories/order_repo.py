from datetime import datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.models.customer import Customer
from app.models.order import Order
from app.utils.pagination import escape_like, normalize_date_bounds


class OrderRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_by_id(self, order_id: int, tenant_id: int) -> Optional[Order]:
        return (
            self.db.query(Order)
            .options(joinedload(Order.items))
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )

    def get_by_number(self, order_number: str, tenant_id: int) -> Optional[Order]:
        return (
            self.db.query(Order)
            .options(joinedload(Order.items))
            .filter(Order.order_number == order_number, Order.tenant_id == tenant_id)
            .first()
        )

    @staticmethod
    def _apply_filters(
        query,
        tenant_id: int,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        payment_status: Optional[str] = None,
        payment_method: Optional[str] = None,
        customer_id: Optional[int] = None,
        order_type: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        search: Optional[str] = None,
    ):
        query = query.filter(Order.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)
        if status is not None:
            norm_status = status.strip().lower()
            status_col = func.lower(func.trim(func.coalesce(Order.status, "")))
            if norm_status == "completed":
                query = query.filter(status_col.in_(["delivered", "completed"]))
            else:
                query = query.filter(status_col == norm_status)
        if payment_status is not None:
            norm_ps = payment_status.strip().lower()
            query = query.filter(func.lower(func.trim(func.coalesce(Order.payment_status, ""))) == norm_ps)
        if payment_method is not None:
            norm_pm = payment_method.strip().lower()
            query = query.filter(func.lower(func.trim(func.coalesce(Order.payment_method, ""))) == norm_pm)
        if customer_id is not None:
            query = query.filter(Order.customer_id == customer_id)
        if order_type is not None:
            query = query.filter(func.lower(func.trim(func.coalesce(Order.order_type, ""))) == order_type.strip().lower())
        start_dt, end_dt = normalize_date_bounds(date_from, date_to)
        if start_dt is not None:
            query = query.filter(Order.created_at >= start_dt)
        if end_dt is not None:
            query = query.filter(Order.created_at <= end_dt)
        if search and search.strip():
            search_pattern = f"%{escape_like(search.strip())}%"
            query = query.outerjoin(Customer, Order.customer_id == Customer.id).filter(
                or_(
                    Order.order_number.ilike(search_pattern, escape="\\"),
                    Order.notes.ilike(search_pattern, escape="\\"),
                    Order.coupon_code.ilike(search_pattern, escape="\\"),
                    Customer.name.ilike(search_pattern, escape="\\"),
                    Customer.phone.ilike(search_pattern, escape="\\"),
                )
            )
        return query

    def list_orders(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        payment_status: Optional[str] = None,
        payment_method: Optional[str] = None,
        customer_id: Optional[int] = None,
        order_type: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        search: Optional[str] = None,
        skip: int = 0,
        limit: int = 20,
    ) -> List[Order]:
        query = self._apply_filters(
            self.db.query(Order).options(joinedload(Order.items)),
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            customer_id=customer_id,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
            search=search,
        )
        return query.order_by(Order.created_at.desc(), Order.id.desc()).offset(skip).limit(limit).all()

    def list_orders_for_export(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        order_type: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        limit: int = 10000,
    ) -> List[Order]:
        """Load orders with customer, store, and items eager-loaded for export."""
        query = self._apply_filters(
            self.db.query(Order).options(
                joinedload(Order.items),
                joinedload(Order.customer),
                joinedload(Order.store),
            ),
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
        )
        return query.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit).all()

    def get_paid_amounts_for_orders(
        self,
        tenant_id: int,
        order_ids: list[int],
    ) -> dict[int, Decimal]:
        """Batch-aggregate completed Payment amounts per order_id to prevent N+1 queries."""
        if not order_ids:
            return {}
        from app.models.payment import Payment

        completed_statuses = ("completed", "paid", "captured", "success")
        rows = (
            self.db.query(
                Payment.order_id,
                func.coalesce(func.sum(Payment.amount), Decimal("0.00")),
            )
            .filter(
                Payment.tenant_id == tenant_id,
                Payment.order_id.in_(order_ids),
                func.lower(func.trim(func.coalesce(Payment.status, ""))).in_(completed_statuses),
            )
            .group_by(Payment.order_id)
            .all()
        )
        return {int(oid): Decimal(str(amt or 0)) for oid, amt in rows}

    def count_orders(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        payment_status: Optional[str] = None,
        payment_method: Optional[str] = None,
        customer_id: Optional[int] = None,
        order_type: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        search: Optional[str] = None,
    ) -> int:
        query = self._apply_filters(
            self.db.query(Order),
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            customer_id=customer_id,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
            search=search,
        )
        return query.count()

    def get_order_counts(self, tenant_id: int, store_id: Optional[int] = None) -> dict[str, int]:
        """Return order status breakdown counts in a single grouped query."""
        query = self.db.query(Order.status, func.count(Order.id)).filter(Order.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)
        rows = query.group_by(Order.status).all()
        by_status = {str(s).lower(): int(c) for s, c in rows if s is not None}
        return {
            "total": sum(by_status.values()),
            "draft": by_status.get("draft", 0),
            "pending": by_status.get("pending", 0),
            "confirmed": by_status.get("confirmed", 0),
            "processing": by_status.get("processing", 0),
            "packed": by_status.get("packed", 0),
            "dispatched": by_status.get("dispatched", 0),
            "out_for_delivery": by_status.get("out_for_delivery", 0),
            "delivered": by_status.get("delivered", 0),
            "completed": by_status.get("completed", 0),
            "cancelled": by_status.get("cancelled", 0),
        }

    def create(self, order: Order, commit: bool = True) -> Order:
        self.db.add(order)
        if commit:
            self.db.commit()
            self.db.refresh(order)
        else:
            self.db.flush()
        return order

    def update(self, order: Order) -> Order:
        self.db.commit()
        self.db.refresh(order)
        return order
