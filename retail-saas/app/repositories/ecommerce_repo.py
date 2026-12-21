from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import desc, distinct, extract, func
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import NotFoundException
from app.models.category import Category
from app.models.customer import Customer
from app.models.delivery import Delivery
from app.models.inventory import Inventory
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.product import Product
from app.models.refund import Refund
from app.models.store import Store
from app.schemas.ecommerce import (
    EcommerceDashboardResponse,
    EcommerceKPIItem,
    EcommerceKPIsResponse,
    MonthlyRevenuePoint,
    OrderStatusBreakdownResponse,
    OrderStatusItem,
    RecentOnlineOrderItem,
    RecentOnlineOrdersResponse,
    RevenueComparisonResponse,
    RevenueComparisonSummary,
    TopSellingProductItem,
    TopSellingProductsResponse,
)


class EcommerceRepository:
    # Matches DashboardRepository.EXCLUDED_SALES_STATUSES for zero revenue mismatch across dashboards
    EXCLUDED_REVENUE_STATUSES = (
        "draft",
        "pending",
        "cancelled",
        "canceled",
        "void",
        "deleted",
        "returned",
        "refunded",
        "failed",
    )

    EXCLUDED_ORDER_STATUSES = (
        "draft",
        "deleted",
    )

    ABANDONED_ATTEMPT_STATUSES = (
        "draft",
        "cancelled",
        "canceled",
        "failed",
    )

    PENDING_DELIVERY_STATUSES = (
        "pending",
        "assigned",
        "ready_for_pickup",
        "picked_up",
        "in_transit",
        "out_for_delivery",
        "processing",
        "dispatched",
    )

    ONLINE_ORDER_TYPES = ("online", "ecommerce", "web", "app", "storefront")

    MONTH_NAMES = (
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    )

    STATUS_COLORS = {
        "processing": "#f59e0b",
        "confirmed": "#3b82f6",
        "shipped": "#06b6d4",
        "delivered": "#10b981",
        "cancelled": "#ef4444",
        "canceled": "#ef4444",
        "returned": "#8b5cf6",
        "partially_returned": "#a855f7",
        "refunded": "#ec4899",
        "pending": "#eab308",
        "completed": "#10b981",
        "failed": "#dc2626",
    }

    def __init__(self, db: Session):
        self.db = db

    def _validate_store(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> Optional[Store]:
        if store_id is None:
            return None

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

        return store

    @staticmethod
    def _period_dates(period: str):
        today = date.today()

        if period == "today":
            start_date = today
            end_date = today + timedelta(days=1)
            prev_start_date = today - timedelta(days=1)
            prev_end_date = today
            comp_text = "vs yesterday"

        elif period == "this_week":
            start_date = today - timedelta(days=today.weekday())
            end_date = today + timedelta(days=1)
            prev_start_date = start_date - timedelta(days=7)
            prev_end_date = start_date
            comp_text = "vs last week"

        elif period == "this_month":
            start_date = today.replace(day=1)
            end_date = today + timedelta(days=1)
            first_this_month = today.replace(day=1)
            last_day_prev_month = first_this_month - timedelta(days=1)
            prev_start_date = last_day_prev_month.replace(day=1)
            prev_end_date = first_this_month
            comp_text = "vs last month"

        elif period == "last_month":
            end_date = today.replace(day=1)
            prev_month_end = end_date - timedelta(days=1)
            start_date = prev_month_end.replace(day=1)
            prev_prev_end = start_date - timedelta(days=1)
            prev_start_date = prev_prev_end.replace(day=1)
            prev_end_date = start_date
            comp_text = "vs prior month"

        elif period == "all_time":
            start_date = date(2000, 1, 1)
            end_date = today + timedelta(days=1)
            prev_start_date = date(1990, 1, 1)
            prev_end_date = date(2000, 1, 1)
            comp_text = "all time"

        else:  # default "this_year"
            start_date = today.replace(month=1, day=1)
            end_date = today + timedelta(days=1)
            prev_start_date = today.replace(year=today.year - 1, month=1, day=1)
            prev_end_date = today.replace(year=today.year - 1, month=12, day=31) + timedelta(days=1)
            comp_text = "vs last year"

        start_dt = datetime.combine(start_date, time.min)
        end_dt = datetime.combine(end_date, time.min)
        prev_start_dt = datetime.combine(prev_start_date, time.min)
        prev_end_dt = datetime.combine(prev_end_date, time.min)

        return start_dt, end_dt, prev_start_dt, prev_end_dt, comp_text

    @staticmethod
    def _calc_change_pct(curr: float, prev: float, period: str) -> float:
        if period == "all_time":
            return 0.0
        if prev > 0:
            return round((curr - prev) / prev * 100, 1)
        return 100.0 if curr > 0 else 0.0

    def _base_online_filter(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> list:
        filters = [
            Order.tenant_id == tenant_id,
            func.lower(Order.order_type).in_(self.ONLINE_ORDER_TYPES),
        ]
        if store_id is not None:
            filters.append(Order.store_id == store_id)
        return filters

    def _get_channel_net_revenue(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_dt: datetime,
        end_dt: datetime,
    ) -> tuple[Decimal, Decimal]:
        """Return net (online, offline) revenue after deducting approved refunds."""
        order_q = self.db.query(
            func.lower(Order.order_type),
            func.coalesce(func.sum(Order.total_amount), 0),
        ).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_REVENUE_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        if store_id is not None:
            order_q = order_q.filter(Order.store_id == store_id)
        order_rows = order_q.group_by(func.lower(Order.order_type)).all()

        refund_q = (
            self.db.query(
                func.lower(Order.order_type),
                func.coalesce(func.sum(Refund.refund_amount), 0),
            )
            .join(Invoice, Refund.invoice_id == Invoice.id)
            .join(Order, Invoice.order_id == Order.id)
            .filter(
                Refund.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                func.lower(Refund.status) == "approved",
                Refund.created_at >= start_dt,
                Refund.created_at < end_dt,
            )
        )
        if store_id is not None:
            refund_q = refund_q.filter(Order.store_id == store_id)
        refund_rows = refund_q.group_by(func.lower(Order.order_type)).all()

        online_gross = Decimal("0.00")
        offline_gross = Decimal("0.00")
        for o_type, amt in order_rows:
            t = (o_type or "pos").strip().lower()
            val = Decimal(str(amt or 0))
            if t in self.ONLINE_ORDER_TYPES:
                online_gross += val
            else:
                offline_gross += val

        online_ref = Decimal("0.00")
        offline_ref = Decimal("0.00")
        for o_type, amt in refund_rows:
            t = (o_type or "pos").strip().lower()
            val = Decimal(str(amt or 0))
            if t in self.ONLINE_ORDER_TYPES:
                online_ref += val
            else:
                offline_ref += val

        return (
            max(Decimal("0.00"), online_gross - online_ref),
            max(Decimal("0.00"), offline_gross - offline_ref),
        )

    def _count_active_products(
        self,
        tenant_id: int,
        store_id: Optional[int],
        created_before: Optional[datetime] = None,
    ) -> int:
        if store_id is not None:
            q = (
                self.db.query(func.count(func.distinct(Product.id)))
                .join(
                    Inventory,
                    (Inventory.product_id == Product.id)
                    & (Inventory.tenant_id == tenant_id)
                    & (Inventory.store_id == store_id),
                )
                .filter(
                    Product.tenant_id == tenant_id,
                    Product.is_active.is_(True),
                )
            )
        else:
            q = self.db.query(func.count(Product.id)).filter(
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
            )

        if created_before is not None:
            q = q.filter(Product.created_at < created_before)

        return int(q.scalar() or 0)

    def _get_checkout_rates(
        self,
        online_order_filter: list,
        start_dt: datetime,
        end_dt: datetime,
    ) -> tuple[float, float]:
        """Compute conversion and abandonment rates from real online checkout attempts."""
        rows = (
            self.db.query(
                func.lower(Order.status),
                func.count(Order.id),
            )
            .filter(
                *online_order_filter,
                func.lower(Order.status).notin_(("void", "deleted")),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
            )
            .group_by(func.lower(Order.status))
            .all()
        )
        total_attempts = sum(int(r[1] or 0) for r in rows)
        if total_attempts == 0:
            return 0.0, 0.0

        abandoned_count = sum(
            int(r[1] or 0)
            for r in rows
            if (r[0] or "") in self.ABANDONED_ATTEMPT_STATUSES
        )
        converted_count = total_attempts - abandoned_count
        conv_rate = round(converted_count / total_attempts * 100, 1)
        abandon_rate = round(abandoned_count / total_attempts * 100, 1)
        return conv_rate, abandon_rate

    def get_kpis(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: str = "this_year",
    ) -> EcommerceKPIsResponse:
        self._validate_store(tenant_id, store_id)
        start_dt, end_dt, prev_start_dt, prev_end_dt, comp_text = self._period_dates(period)
        online_order_filter = self._base_online_filter(tenant_id, store_id)

        # 1. Net Online Revenue (shared with Revenue Comparison so totals always match)
        curr_rev, _ = self._get_channel_net_revenue(tenant_id, store_id, start_dt, end_dt)
        prev_rev, _ = (
            (Decimal("0.00"), Decimal("0.00"))
            if period == "all_time"
            else self._get_channel_net_revenue(tenant_id, store_id, prev_start_dt, prev_end_dt)
        )
        rev_change = self._calc_change_pct(float(curr_rev), float(prev_rev), period)

        # 2. Total Online Orders (all non-draft/non-deleted online orders)
        curr_orders_count = int(
            self.db.query(func.count(Order.id))
            .filter(
                *online_order_filter,
                func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
            )
            .scalar() or 0
        )
        prev_orders_count = (
            0
            if period == "all_time"
            else int(
                self.db.query(func.count(Order.id))
                .filter(
                    *online_order_filter,
                    func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
                    Order.created_at >= prev_start_dt,
                    Order.created_at < prev_end_dt,
                )
                .scalar() or 0
            )
        )
        orders_change = self._calc_change_pct(curr_orders_count, prev_orders_count, period)

        today_start = datetime.combine(date.today(), time.min)
        today_end = today_start + timedelta(days=1)
        today_orders_count = int(
            self.db.query(func.count(Order.id))
            .filter(
                *online_order_filter,
                func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
                Order.created_at >= today_start,
                Order.created_at < today_end,
            )
            .scalar() or 0
        )

        # 3. Active Products (store-scoped via Inventory when store_id is set)
        active_products_count = self._count_active_products(tenant_id, store_id)
        prev_active_products = (
            0
            if period == "all_time"
            else self._count_active_products(tenant_id, store_id, created_before=start_dt)
        )
        products_change = self._calc_change_pct(active_products_count, prev_active_products, period)

        # 4 & 5. Conversion Rate & Cart Abandonment Rate (from real online order attempts)
        conv_rate, cart_abandonment_rate = self._get_checkout_rates(
            online_order_filter, start_dt, end_dt
        )
        if period == "all_time":
            conv_change = 0.0
            abandon_change = 0.0
        else:
            prev_conv_rate, prev_abandon_rate = self._get_checkout_rates(
                online_order_filter, prev_start_dt, prev_end_dt
            )
            conv_change = self._calc_change_pct(conv_rate, prev_conv_rate, period)
            abandon_change = self._calc_change_pct(cart_abandonment_rate, prev_abandon_rate, period)

        # 6. Avg. Order Value (AOV) using revenue-eligible orders so numerator & denominator match
        curr_rev_orders_count = int(
            self.db.query(func.count(Order.id))
            .filter(
                *online_order_filter,
                func.lower(Order.status).notin_(self.EXCLUDED_REVENUE_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
            )
            .scalar() or 0
        )
        prev_rev_orders_count = (
            0
            if period == "all_time"
            else int(
                self.db.query(func.count(Order.id))
                .filter(
                    *online_order_filter,
                    func.lower(Order.status).notin_(self.EXCLUDED_REVENUE_STATUSES),
                    Order.created_at >= prev_start_dt,
                    Order.created_at < prev_end_dt,
                )
                .scalar() or 0
            )
        )
        aov = round(float(curr_rev) / curr_rev_orders_count, 2) if curr_rev_orders_count > 0 else 0.0
        prev_aov = round(float(prev_rev) / prev_rev_orders_count, 2) if prev_rev_orders_count > 0 else 0.0
        aov_change = self._calc_change_pct(aov, prev_aov, period)

        # 7. Online Customers (distinct customers with non-draft/non-deleted online orders)
        online_customers_count = int(
            self.db.query(func.count(distinct(Order.customer_id)))
            .filter(
                *online_order_filter,
                func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
                Order.customer_id.isnot(None),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
            )
            .scalar() or 0
        )
        prev_online_customers = (
            0
            if period == "all_time"
            else int(
                self.db.query(func.count(distinct(Order.customer_id)))
                .filter(
                    *online_order_filter,
                    func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
                    Order.customer_id.isnot(None),
                    Order.created_at >= prev_start_dt,
                    Order.created_at < prev_end_dt,
                )
                .scalar() or 0
            )
        )
        cust_change = self._calc_change_pct(online_customers_count, prev_online_customers, period)

        first_of_month = datetime.combine(date.today().replace(day=1), time.min)
        first_order_sub = (
            self.db.query(
                Order.customer_id.label("cid"),
                func.min(Order.created_at).label("first_order_at"),
            )
            .filter(
                *online_order_filter,
                func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
                Order.customer_id.isnot(None),
            )
            .group_by(Order.customer_id)
            .subquery()
        )
        new_customers_this_month = int(
            self.db.query(func.count(first_order_sub.c.cid))
            .filter(first_order_sub.c.first_order_at >= first_of_month)
            .scalar() or 0
        )

        # 8. Pending Deliveries (live in-flight online deliveries, scoped by store)
        delivery_filter = [
            Delivery.tenant_id == tenant_id,
            Order.tenant_id == tenant_id,
            func.lower(Order.order_type).in_(self.ONLINE_ORDER_TYPES),
            func.lower(Order.status).notin_(self.EXCLUDED_REVENUE_STATUSES),
            func.lower(Delivery.status).in_(self.PENDING_DELIVERY_STATUSES),
        ]
        if store_id is not None:
            delivery_filter.append(Order.store_id == store_id)

        pending_deliveries_count = int(
            self.db.query(func.count(Delivery.id))
            .join(Order, Delivery.order_id == Order.id)
            .filter(*delivery_filter)
            .scalar() or 0
        )
        curr_period_deliveries = int(
            self.db.query(func.count(Delivery.id))
            .join(Order, Delivery.order_id == Order.id)
            .filter(
                *delivery_filter,
                Delivery.created_at >= start_dt,
                Delivery.created_at < end_dt,
            )
            .scalar() or 0
        )
        prev_period_deliveries = (
            0
            if period == "all_time"
            else int(
                self.db.query(func.count(Delivery.id))
                .join(Order, Delivery.order_id == Order.id)
                .filter(
                    *delivery_filter,
                    Delivery.created_at >= prev_start_dt,
                    Delivery.created_at < prev_end_dt,
                )
                .scalar() or 0
            )
        )
        deliveries_change = self._calc_change_pct(
            curr_period_deliveries, prev_period_deliveries, period
        )

        return EcommerceKPIsResponse(
            online_revenue=EcommerceKPIItem(
                value=round(float(curr_rev), 2),
                change_percentage=rev_change,
                comparison_text=comp_text,
            ),
            total_online_orders=EcommerceKPIItem(
                value=curr_orders_count,
                change_percentage=orders_change,
                today_count=today_orders_count,
            ),
            active_products=EcommerceKPIItem(
                value=active_products_count,
                change_percentage=products_change,
                subtext="in store catalog" if store_id is not None else "in product catalog",
            ),
            conversion_rate=EcommerceKPIItem(
                value=conv_rate,
                change_percentage=conv_change,
                subtext="Completed / total online attempts",
            ),
            cart_abandonment=EcommerceKPIItem(
                value=cart_abandonment_rate,
                change_percentage=abandon_change,
                subtext="Cancelled & draft / total attempts",
            ),
            avg_order_value=EcommerceKPIItem(
                value=aov,
                change_percentage=aov_change,
                subtext=f"₹{aov:,.2f} per order",
            ),
            online_customers=EcommerceKPIItem(
                value=online_customers_count,
                change_percentage=cust_change,
                new_this_month=new_customers_this_month,
            ),
            pending_deliveries=EcommerceKPIItem(
                value=pending_deliveries_count,
                change_percentage=deliveries_change,
                subtext="Awaiting dispatch",
            ),
        )

    def get_revenue_comparison(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: str = "this_year",
    ) -> RevenueComparisonResponse:
        self._validate_store(tenant_id, store_id)
        start_dt, end_dt, _, _, _ = self._period_dates(period)

        total_online, total_offline = self._get_channel_net_revenue(
            tenant_id, store_id, start_dt, end_dt
        )

        # Monthly breakdown constrained strictly to [start_dt, end_dt) so sum matches summary
        month_expr = extract("month", Order.created_at)
        order_q = self.db.query(
            month_expr.label("m"),
            func.lower(Order.order_type).label("otype"),
            func.coalesce(func.sum(Order.total_amount), 0).label("amt"),
        ).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_REVENUE_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        if store_id is not None:
            order_q = order_q.filter(Order.store_id == store_id)
        order_rows = order_q.group_by(month_expr, func.lower(Order.order_type)).all()

        ref_month_expr = extract("month", Refund.created_at)
        refund_q = (
            self.db.query(
                ref_month_expr.label("m"),
                func.lower(Order.order_type).label("otype"),
                func.coalesce(func.sum(Refund.refund_amount), 0).label("amt"),
            )
            .join(Invoice, Refund.invoice_id == Invoice.id)
            .join(Order, Invoice.order_id == Order.id)
            .filter(
                Refund.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                func.lower(Refund.status) == "approved",
                Refund.created_at >= start_dt,
                Refund.created_at < end_dt,
            )
        )
        if store_id is not None:
            refund_q = refund_q.filter(Order.store_id == store_id)
        refund_rows = refund_q.group_by(ref_month_expr, func.lower(Order.order_type)).all()

        online_by_month = {m: Decimal("0.00") for m in range(1, 13)}
        offline_by_month = {m: Decimal("0.00") for m in range(1, 13)}

        for m_val, o_type, amt in order_rows:
            if m_val is None:
                continue
            m_idx = int(m_val)
            if 1 <= m_idx <= 12:
                val = Decimal(str(amt or 0))
                t = (o_type or "pos").strip().lower()
                if t in self.ONLINE_ORDER_TYPES:
                    online_by_month[m_idx] += val
                else:
                    offline_by_month[m_idx] += val

        for m_val, o_type, amt in refund_rows:
            if m_val is None:
                continue
            m_idx = int(m_val)
            if 1 <= m_idx <= 12:
                val = Decimal(str(amt or 0))
                t = (o_type or "pos").strip().lower()
                if t in self.ONLINE_ORDER_TYPES:
                    online_by_month[m_idx] -= val
                else:
                    offline_by_month[m_idx] -= val

        monthly_data: list[MonthlyRevenuePoint] = []
        for month_idx, month_name in enumerate(self.MONTH_NAMES, start=1):
            m_online = max(Decimal("0.00"), online_by_month[month_idx])
            m_offline = max(Decimal("0.00"), offline_by_month[month_idx])
            monthly_data.append(
                MonthlyRevenuePoint(
                    month=month_name,
                    online=round(float(m_online), 2),
                    offline=round(float(m_offline), 2),
                )
            )

        return RevenueComparisonResponse(
            summary=RevenueComparisonSummary(
                total_online=round(float(total_online), 2),
                total_offline=round(float(total_offline), 2),
            ),
            period=period,
            monthly_data=monthly_data,
        )

    def get_order_status_breakdown(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: str = "this_year",
    ) -> OrderStatusBreakdownResponse:
        self._validate_store(tenant_id, store_id)
        start_dt, end_dt, _, _, _ = self._period_dates(period)
        online_order_filter = self._base_online_filter(tenant_id, store_id)

        rows = (
            self.db.query(
                func.lower(Order.status),
                func.count(Order.id).label("status_count"),
            )
            .filter(
                *online_order_filter,
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
                func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
            )
            .group_by(func.lower(Order.status))
            .all()
        )

        total_orders = sum(int(r[1] or 0) for r in rows) if rows else 0
        standard_statuses = ["delivered", "shipped", "processing", "cancelled", "returned"]
        counts_by_status: dict[str, int] = {}
        for status_key, cnt in rows:
            key = (status_key or "unknown").strip().lower()
            counts_by_status[key] = counts_by_status.get(key, 0) + int(cnt or 0)

        breakdown: list[OrderStatusItem] = []
        for st in standard_statuses:
            cnt = counts_by_status.get(st, 0)
            if st == "cancelled":
                cnt += counts_by_status.get("canceled", 0)
            pct = round((cnt / total_orders * 100), 1) if total_orders > 0 else 0.0
            breakdown.append(
                OrderStatusItem(
                    status=st,
                    label=st.replace("_", " ").title(),
                    count=cnt,
                    percentage=pct,
                    color=self.STATUS_COLORS.get(st, "#6b7280"),
                )
            )

        for st, cnt in sorted(counts_by_status.items()):
            if st not in standard_statuses and st not in ("canceled",):
                pct = round((cnt / total_orders * 100), 1) if total_orders > 0 else 0.0
                breakdown.append(
                    OrderStatusItem(
                        status=st,
                        label=st.replace("_", " ").title(),
                        count=cnt,
                        percentage=pct,
                        color=self.STATUS_COLORS.get(st, "#6b7280"),
                    )
                )

        return OrderStatusBreakdownResponse(
            total_orders=total_orders,
            breakdown=breakdown,
        )

    def get_recent_online_orders(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        limit: int = 10,
        period: str = "this_year",
    ) -> RecentOnlineOrdersResponse:
        self._validate_store(tenant_id, store_id)
        start_dt, end_dt, _, _, _ = self._period_dates(period)
        online_order_filter = self._base_online_filter(tenant_id, store_id)

        filter_args = [
            *online_order_filter,
            func.lower(Order.status).notin_(self.EXCLUDED_ORDER_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        ]

        orders = (
            self.db.query(Order)
            .options(
                joinedload(Order.customer),
                joinedload(Order.items),
                joinedload(Order.payments),
            )
            .filter(*filter_args)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(limit)
            .all()
        )
        total_count = int(
            self.db.query(func.count(Order.id))
            .filter(*filter_args)
            .scalar() or 0
        )

        results: list[RecentOnlineOrderItem] = []
        for o in orders:
            cust_name = o.customer.name if o.customer else "Guest Customer"
            items_qty = int(round(sum(float(item.quantity or 0) for item in o.items))) if o.items else 1
            if o.payments and len(o.payments) > 0 and o.payments[0].payment_method:
                pmode = o.payments[0].payment_method.upper()
            elif o.payment_method:
                pmode = o.payment_method.upper()
            elif o.payment_status:
                pmode = o.payment_status.upper()
            else:
                pmode = "ONLINE"

            results.append(
                RecentOnlineOrderItem(
                    order_id=o.order_number,
                    customer_name=cust_name,
                    amount=round(float(o.total_amount), 2),
                    items_count=items_qty,
                    payment_mode=pmode,
                    status=o.status.replace("_", " ").capitalize(),
                    created_at=o.created_at.isoformat() if o.created_at else "",
                )
            )

        return RecentOnlineOrdersResponse(
            orders=results,
            total=total_count,
        )

    def get_top_selling_products(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        limit: int = 10,
        period: str = "this_year",
    ) -> TopSellingProductsResponse:
        self._validate_store(tenant_id, store_id)
        start_dt, end_dt, _, _, _ = self._period_dates(period)

        base_filters = [
            Order.tenant_id == tenant_id,
            Product.tenant_id == tenant_id,
            func.lower(Order.order_type).in_(self.ONLINE_ORDER_TYPES),
            func.lower(Order.status).notin_(self.EXCLUDED_REVENUE_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        ]
        if store_id is not None:
            base_filters.append(Order.store_id == store_id)

        total_distinct = int(
            self.db.query(func.count(distinct(Product.id)))
            .join(OrderItem, Product.id == OrderItem.product_id)
            .join(Order, OrderItem.order_id == Order.id)
            .filter(*base_filters)
            .scalar() or 0
        )

        rows = (
            self.db.query(
                Product.id.label("product_id"),
                Product.name.label("product_name"),
                Category.name.label("category_name"),
                func.sum(OrderItem.quantity).label("units_sold"),
                func.sum(OrderItem.total_amount).label("revenue"),
            )
            .join(OrderItem, Product.id == OrderItem.product_id)
            .join(Order, OrderItem.order_id == Order.id)
            .outerjoin(Category, Product.category_id == Category.id)
            .filter(*base_filters)
            .group_by(Product.id, Product.name, Category.name)
            .order_by(desc("revenue"), Product.id.asc())
            .limit(limit)
            .all()
        )

        max_rev = float(rows[0][4]) if rows and rows[0][4] else 0.0

        products: list[TopSellingProductItem] = []
        for idx, r in enumerate(rows, start=1):
            rev = float(r[4]) if r[4] else 0.0
            prog = round((rev / max_rev * 100), 1) if max_rev > 0 else 0.0
            products.append(
                TopSellingProductItem(
                    rank=idx,
                    product_id=r[0],
                    product_name=r[1],
                    category=r[2] or "General",
                    orders_count=int(round(float(r[3] or 0))),
                    revenue=round(rev, 2),
                    progress_percentage=prog,
                )
            )

        return TopSellingProductsResponse(
            products=products,
            total=total_distinct,
        )

    def get_full_dashboard(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: str = "this_year",
        recent_orders_limit: int = 10,
        top_products_limit: int = 10,
    ) -> EcommerceDashboardResponse:
        self._validate_store(tenant_id, store_id)
        kpis = self.get_kpis(tenant_id, store_id, period)
        revenue_comparison = self.get_revenue_comparison(tenant_id, store_id, period)
        order_status = self.get_order_status_breakdown(tenant_id, store_id, period)
        recent_orders = self.get_recent_online_orders(
            tenant_id, store_id, limit=recent_orders_limit, period=period
        )
        top_products = self.get_top_selling_products(
            tenant_id, store_id, limit=top_products_limit, period=period
        )

        return EcommerceDashboardResponse(
            store_id=store_id,
            period=period,
            kpis=kpis,
            revenue_comparison=revenue_comparison,
            order_status_breakdown=order_status,
            recent_orders=recent_orders.orders,
            recent_orders_total=recent_orders.total,
            top_products=top_products.products,
            top_products_total=top_products.total,
        )
