import calendar
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundException
from app.models.credit_note import CreditNote
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.invoice import Invoice
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.order_return import OrderReturn
from app.models.payment import Payment
from app.models.product import Product
from app.models.refund import Refund
from app.models.store import Store
from app.models.store_expense import StoreExpense
from app.models.store_target import StoreTarget
from app.repositories.purchase_order_repo import PurchaseOrderRepository
from app.services.inventory_service import InventoryService


class DashboardRepository:
    # Unpaid pending, returned, refunded, and failed orders are excluded from sales/revenue KPIs.
    EXCLUDED_SALES_STATUSES = (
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

    # Recent transactions list shows active operational orders (including pending/returned) while hiding drafts/voids.
    EXCLUDED_TRANSACTION_STATUSES = (
        "draft",
        "cancelled",
        "canceled",
        "void",
        "deleted",
    )

    TARGET_TYPES = {
        "sales": {"sales", "total sales", "revenue", "sales target", "sales revenue"},
        "cost": {"cost", "cogs", "total cost", "total cogs", "cost of goods sold", "purchase cost"},
        "products": {"products sold", "quantity", "quantity sold", "units sold", "units", "product quantity"},
    }

    TARGET_PERIOD_ALIASES = {
        "day": {"day", "daily", "this_day"},
        "week": {"week", "weekly"},
        "15_days": {"15_days", "15 days"},
        "month": {"month", "monthly", "this_month"},
        "quarter": {"quarter", "quarterly"},
        "year": {"year", "yearly", "annual", "annually", "this_year"},
        "all": {"all"},
    }

    MONTH_NAMES = (
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    )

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
    def _period_dates(period: str) -> Tuple[date, date]:
        today = date.today()
        if period == "this_month":
            start_date = today.replace(day=1)
            end_date = today + timedelta(days=1)
        elif period == "last_month":
            end_date = today.replace(day=1)
            start_date = (end_date - timedelta(days=1)).replace(day=1)
        elif period == "this_year":
            start_date = today.replace(month=1, day=1)
            end_date = today + timedelta(days=1)
        else:
            raise ValueError("Invalid period. Use this_month, last_month, or this_year.")
        return start_date, end_date

    @staticmethod
    def _previous_period_dates(period: str) -> Tuple[date, date]:
        today = date.today()
        if period == "this_month":
            end_date = today.replace(day=1)
            start_date = (end_date - timedelta(days=1)).replace(day=1)
        elif period == "last_month":
            last_month_end = today.replace(day=1)
            end_date = (last_month_end - timedelta(days=1)).replace(day=1)
            start_date = (end_date - timedelta(days=1)).replace(day=1)
        elif period == "this_year":
            start_date = date(today.year - 1, 1, 1)
            end_date = date(today.year, 1, 1)
        else:
            raise ValueError("Invalid period. Use this_month, last_month, or this_year.")
        return start_date, end_date

    @staticmethod
    def _datetime_bounds(start_date: date, end_date: date) -> Tuple[datetime, datetime]:
        return (
            datetime.combine(start_date, time.min),
            datetime.combine(end_date, time.min),
        )

    @staticmethod
    def _normalize_target_type(val: Optional[str]) -> str:
        return " ".join((val or "").strip().lower().replace("_", " ").split())

    def _sales_orders_query(self, tenant_id: int):
        return self.db.query(Order).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
        )

    def _load_active_targets(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> List[StoreTarget]:
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        query = (
            self.db.query(StoreTarget)
            .join(Store, Store.id == StoreTarget.store_id)
            .filter(
                Store.tenant_id == tenant_id,
                func.lower(StoreTarget.status) == "active",
                StoreTarget.start_date < end_dt,
                StoreTarget.end_date >= start_dt,
            )
        )
        if store_id is not None:
            query = query.filter(StoreTarget.store_id == store_id)
        return query.all()

    def _resolve_store_target_for_window(
        self,
        targets: List[StoreTarget],
        target_category: str,
        desired_bucket: str,
        window_days: int,
        window_start: datetime,
        window_end: datetime,
    ) -> float:
        """
        Compute target value from pre-loaded StoreTarget rows with per-store fallback
        so stores configured with annual/quarterly targets are combined cleanly with
        stores configured with monthly/daily targets.
        """
        type_aliases = self.TARGET_TYPES[target_category]
        matching = [
            t
            for t in targets
            if self._normalize_target_type(t.target_type) in type_aliases
            and t.start_date < window_end
            and t.end_date >= window_start
        ]
        if not matching:
            return 0.0

        by_store: Dict[int, List[StoreTarget]] = {}
        for t in matching:
            by_store.setdefault(t.store_id, []).append(t)

        def _matches_period(p_str: Optional[str], bucket: str) -> bool:
            return (p_str or "").strip().lower() in self.TARGET_PERIOD_ALIASES[bucket]

        total = 0.0
        for store_targets in by_store.values():
            exact = sum(
                float(t.target_value or 0)
                for t in store_targets
                if _matches_period(t.period, desired_bucket)
            )
            if exact > 0:
                total += exact
                continue

            if desired_bucket == "day":
                monthly_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "month")
                )
                if monthly_val > 0 and window_days > 0:
                    total += monthly_val / window_days
                    continue
                yearly_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "year")
                )
                if yearly_val > 0:
                    total += yearly_val / 365.0
                    continue

            elif desired_bucket == "month":
                yearly_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "year")
                )
                if yearly_val > 0:
                    total += yearly_val / 12.0
                    continue
                quarterly_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "quarter")
                )
                if quarterly_val > 0:
                    total += quarterly_val / 3.0
                    continue
                weekly_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "week")
                )
                if weekly_val > 0:
                    total += weekly_val * (30.0 / 7.0)
                    continue
                daily_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "day")
                )
                if daily_val > 0 and window_days > 0:
                    total += daily_val * window_days
                    continue

            elif desired_bucket == "year":
                monthly_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "month")
                )
                if monthly_val > 0:
                    total += monthly_val
                    continue
                quarterly_val = sum(
                    float(t.target_value or 0)
                    for t in store_targets
                    if _matches_period(t.period, "quarter")
                )
                if quarterly_val > 0:
                    total += quarterly_val
                    continue

            all_val = sum(
                float(t.target_value or 0)
                for t in store_targets
                if _matches_period(t.period, "all")
            )
            if all_val > 0:
                total += all_val

        return round(total, 2)

    @staticmethod
    def _achievement(actual: float, target: float) -> float:
        if target <= 0:
            return 0.0
        return round((actual / target) * 100, 2)

    def _base_settled_refunds_query(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
        *,
        exclude_excluded_orders: bool = False,
    ):
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        query = (
            self.db.query(Refund)
            .join(Invoice, Refund.invoice_id == Invoice.id)
            .join(Order, Invoice.order_id == Order.id)
            .filter(
                Refund.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                func.lower(Refund.status) == "approved",
                func.coalesce(func.lower(Refund.refund_status), "completed") == "completed",
                Refund.created_at >= start_dt,
                Refund.created_at < end_dt,
            )
        )
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)
        if exclude_excluded_orders:
            query = query.filter(
                func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES)
            )
        return query

    @staticmethod
    def _extract_verified_refund_gst(
        refund_amt: Decimal,
        credit_note_id: Optional[int],
        credit_note_notes: Optional[str],
        cgst: Optional[Decimal],
        sgst: Optional[Decimal],
        igst: Optional[Decimal],
    ) -> Decimal:
        """Return verified Credit Note GST reversal, or 0.00 when allocation is unavailable."""
        if credit_note_id is None:
            return Decimal("0.00")
        notes_clean = (credit_note_notes or "").strip()
        if notes_clean.startswith("GST allocation unavailable:"):
            return Decimal("0.00")
        tax_sum = (
            Decimal(str(cgst or 0))
            + Decimal(str(sgst or 0))
            + Decimal(str(igst or 0))
        )
        if tax_sum <= Decimal("0.00"):
            return Decimal("0.00")
        return min(refund_amt, tax_sum)

    def _get_deductible_refund_totals(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> Tuple[Decimal, Decimal, Decimal]:
        """Return (gross_deduct, net_deduct, gst_deduct) only for refunds on active orders."""
        rows = (
            self._base_settled_refunds_query(
                tenant_id,
                store_id,
                start_date,
                end_date,
                exclude_excluded_orders=True,
            )
            .outerjoin(
                CreditNote,
                and_(
                    CreditNote.refund_id == Refund.id,
                    CreditNote.tenant_id == tenant_id,
                    func.coalesce(func.lower(CreditNote.status), "issued") != "cancelled",
                ),
            )
            .with_entities(
                Refund.refund_amount,
                CreditNote.id,
                CreditNote.notes,
                CreditNote.cgst_amount,
                CreditNote.sgst_amount,
                CreditNote.igst_amount,
            )
            .all()
        )
        gross_deduct = Decimal("0.00")
        net_deduct = Decimal("0.00")
        gst_deduct = Decimal("0.00")
        for r_amt, cn_id, cn_notes, cgst, sgst, igst in rows:
            r_dec = Decimal(str(r_amt or 0))
            if r_dec <= Decimal("0.00"):
                continue
            gst_rev = self._extract_verified_refund_gst(
                r_dec, cn_id, cn_notes, cgst, sgst, igst
            )
            gross_deduct += r_dec
            gst_deduct += gst_rev
            net_deduct += max(Decimal("0.00"), r_dec - gst_rev)
        return gross_deduct, net_deduct, gst_deduct

    def _get_approved_refund_map_by_store(
        self,
        tenant_id: int,
        start_date: date,
        end_date: date,
    ) -> Dict[int, float]:
        rows = (
            self._base_settled_refunds_query(
                tenant_id,
                None,
                start_date,
                end_date,
                exclude_excluded_orders=True,
            )
            .with_entities(
                Order.store_id,
                func.coalesce(func.sum(Refund.refund_amount), 0),
            )
            .group_by(Order.store_id)
            .all()
        )
        return {int(r[0]): float(r[1] or 0) for r in rows if r[0] is not None}

    def _get_approved_refund_map_by_date(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
        *,
        net_of_verified_gst: bool = False,
    ) -> Dict[date, float]:
        base_q = self._base_settled_refunds_query(
            tenant_id,
            store_id,
            start_date,
            end_date,
            exclude_excluded_orders=True,
        )
        by_date: Dict[date, Decimal] = {}
        if net_of_verified_gst:
            rows = (
                base_q.outerjoin(
                    CreditNote,
                    and_(
                        CreditNote.refund_id == Refund.id,
                        CreditNote.tenant_id == tenant_id,
                        func.coalesce(func.lower(CreditNote.status), "issued") != "cancelled",
                    ),
                )
                .with_entities(
                    Refund.created_at,
                    Refund.refund_amount,
                    CreditNote.id,
                    CreditNote.notes,
                    CreditNote.cgst_amount,
                    CreditNote.sgst_amount,
                    CreditNote.igst_amount,
                )
                .all()
            )
            for created_at, r_amt, cn_id, cn_notes, cgst, sgst, igst in rows:
                r_dec = Decimal(str(r_amt or 0))
                if r_dec <= Decimal("0.00"):
                    continue
                gst_rev = self._extract_verified_refund_gst(
                    r_dec, cn_id, cn_notes, cgst, sgst, igst
                )
                d = created_at.date()
                by_date[d] = by_date.get(d, Decimal("0.00")) + max(Decimal("0.00"), r_dec - gst_rev)
        else:
            rows = base_q.with_entities(Refund.created_at, Refund.refund_amount).all()
            for created_at, amt in rows:
                d = created_at.date()
                by_date[d] = by_date.get(d, Decimal("0.00")) + Decimal(str(amt or 0))
        return {d: float(val) for d, val in by_date.items()}

    def _get_approved_refund_total(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> float:
        scalar_val = (
            self._base_settled_refunds_query(
                tenant_id,
                store_id,
                start_date,
                end_date,
                exclude_excluded_orders=False,
            )
            .with_entities(func.coalesce(func.sum(Refund.refund_amount), 0))
            .scalar()
        )
        return float(scalar_val or 0)

    def _get_sales_breakdown(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> dict:
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        # Tax-exclusive line/order value: fall back cleanly to total_amount - tax_amount if synthetic row had subtotal=0.
        net_ex_tax_expr = case(
            ((Order.subtotal == 0) & (Order.total_amount > 0), Order.total_amount - Order.tax_amount),
            else_=Order.subtotal - Order.discount_amount,
        )
        q = self.db.query(
            func.coalesce(func.sum(Order.total_amount), 0),
            func.coalesce(func.sum(Order.tax_amount), 0),
            func.coalesce(func.sum(net_ex_tax_expr), 0),
        ).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        if store_id is not None:
            q = q.filter(Order.store_id == store_id)
        row = q.first()
        gross_total = Decimal(str(row[0] or 0))
        tax_total = Decimal(str(row[1] or 0))
        net_before_refunds = Decimal(str(row[2] or 0))
        display_refund_total = self._get_approved_refund_total(tenant_id, store_id, start_date, end_date)
        deduct_gross, deduct_net, deduct_gst = self._get_deductible_refund_totals(
            tenant_id, store_id, start_date, end_date
        )

        total_sales = round(float(max(Decimal("0.00"), gross_total - deduct_gross)), 2)
        net_revenue = round(float(max(Decimal("0.00"), net_before_refunds - deduct_net)), 2)
        tax_amount = round(float(max(Decimal("0.00"), tax_total - deduct_gst)), 2)
        return {
            "total_sales": total_sales,
            "net_revenue": net_revenue,
            "tax_amount": tax_amount,
            "refund_amount": round(float(display_refund_total), 2),
        }

    def _get_sales_total(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> float:
        return self._get_sales_breakdown(tenant_id, store_id, start_date, end_date)["total_sales"]

    def _get_cost_total(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> float:
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        query = (
            self.db.query(
                func.coalesce(
                    func.sum(OrderItem.quantity * func.coalesce(Product.cost_price, 0)),
                    0,
                )
            )
            .join(Order, Order.id == OrderItem.order_id)
            .join(Product, Product.id == OrderItem.product_id)
            .filter(
                Order.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
            )
        )
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)
        return round(float(query.scalar() or 0), 2)

    def _get_products_sold(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> int:
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        query = (
            self.db.query(func.coalesce(func.sum(OrderItem.quantity), 0))
            .join(Order, Order.id == OrderItem.order_id)
            .join(Product, Product.id == OrderItem.product_id)
            .filter(
                Order.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
            )
        )
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)
        return int(query.scalar() or 0)

    @staticmethod
    def _active_non_expired_product_filter(tenant_id: int, today: date):
        return (
            (Product.tenant_id == tenant_id)
            & Product.is_active.is_(True)
            & or_(
                Product.track_expiry.is_(False),
                Product.track_batch.is_(True),
                Product.expiry_date.is_(None),
                Product.expiry_date >= today,
            )
        )

    def _get_low_stock_map(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> Dict[int, int]:
        """
        Count distinct low-stock products per store using canonical Inventory
        (`batch_id IS NULL`) rows and active, non-expired product rules.
        """
        today = date.today()
        threshold_expr = case(
            (Inventory.min_stock_level > 0, Inventory.min_stock_level),
            (Inventory.reorder_point > 0, Inventory.reorder_point),
            else_=func.coalesce(Product.min_stock_alert, 5),
        )
        subq = (
            self.db.query(
                Inventory.store_id.label("store_id"),
                Inventory.product_id.label("product_id"),
                func.coalesce(func.sum(Inventory.quantity), 0).label("total_qty"),
                func.max(threshold_expr).label("threshold"),
            )
            .join(Product, Product.id == Inventory.product_id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                self._active_non_expired_product_filter(tenant_id, today),
            )
        )
        if store_id is not None:
            subq = subq.filter(Inventory.store_id == store_id)

        rows = (
            subq.group_by(Inventory.store_id, Inventory.product_id)
            .having(func.coalesce(func.sum(Inventory.quantity), 0) <= func.max(threshold_expr))
            .all()
        )
        counts: Dict[int, int] = {}
        for r in rows:
            counts[r.store_id] = counts.get(r.store_id, 0) + 1
        return counts

    def _get_total_customers(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> int:
        order_q = self.db.query(Order.customer_id).filter(
            Order.tenant_id == tenant_id,
            Order.customer_id.isnot(None),
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
        )
        cust_q = self.db.query(Customer.id).filter(
            Customer.tenant_id == tenant_id,
            func.lower(Customer.status) != "deleted",
        )
        if store_id is not None:
            order_ids = {r[0] for r in order_q.filter(Order.store_id == store_id).distinct().all()}
            store_cust_ids = {r[0] for r in cust_q.filter(Customer.store_id == store_id).all()}
            return len(order_ids | store_cust_ids)

        order_ids = {r[0] for r in order_q.distinct().all()}
        tenant_cust_ids = {r[0] for r in cust_q.all()}
        return len(order_ids | tenant_cust_ids)

    def _get_orders_count(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> int:
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        q = self.db.query(func.count(Order.id)).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        if store_id is not None:
            q = q.filter(Order.store_id == store_id)
        return int(q.scalar() or 0)

    def _get_operating_expenses(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> float:
        q = (
            self.db.query(func.coalesce(func.sum(StoreExpense.amount), 0))
            .join(Store, StoreExpense.store_id == Store.id)
            .filter(
                Store.tenant_id == tenant_id,
                func.lower(StoreExpense.status) == "active",
                StoreExpense.expense_date >= start_date,
                StoreExpense.expense_date < end_date,
            )
        )
        if store_id is not None:
            q = q.filter(StoreExpense.store_id == store_id)
        return round(float(q.scalar() or 0), 2)

    def _get_channel_sales(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> Tuple[float, float, float]:
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        order_q = self.db.query(
            func.lower(Order.order_type),
            func.coalesce(func.sum(Order.total_amount), 0),
        ).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        if store_id is not None:
            order_q = order_q.filter(Order.store_id == store_id)
        order_rows = order_q.group_by(func.lower(Order.order_type)).all()

        refund_rows = (
            self._base_settled_refunds_query(
                tenant_id,
                store_id,
                start_date,
                end_date,
                exclude_excluded_orders=True,
            )
            .with_entities(
                func.lower(Order.order_type),
                func.coalesce(func.sum(Refund.refund_amount), 0),
            )
            .group_by(func.lower(Order.order_type))
            .all()
        )

        pos_gross = 0.0
        online_gross = 0.0
        exchange_gross = 0.0
        for o_type, amt in order_rows:
            t = (o_type or "pos").strip().lower()
            if t in ("online", "ecommerce"):
                online_gross += float(amt or 0)
            elif t == "exchange":
                exchange_gross += float(amt or 0)
            else:
                pos_gross += float(amt or 0)

        pos_ref = 0.0
        online_ref = 0.0
        exchange_ref = 0.0
        for o_type, amt in refund_rows:
            t = (o_type or "pos").strip().lower()
            if t in ("online", "ecommerce"):
                online_ref += float(amt or 0)
            elif t == "exchange":
                exchange_ref += float(amt or 0)
            else:
                pos_ref += float(amt or 0)

        return (
            round(max(0.0, pos_gross - pos_ref), 2),
            round(max(0.0, online_gross - online_ref), 2),
            round(max(0.0, exchange_gross - exchange_ref), 2),
        )

    def _get_inventory_health(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> Tuple[int, int, float]:
        today = date.today()
        oos_q = (
            self.db.query(Inventory.store_id, Inventory.product_id)
            .join(Product, Product.id == Inventory.product_id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                self._active_non_expired_product_filter(tenant_id, today),
            )
        )
        if store_id is not None:
            oos_q = oos_q.filter(Inventory.store_id == store_id)
        out_of_stock_products = len(
            oos_q.group_by(Inventory.store_id, Inventory.product_id)
            .having(func.coalesce(func.sum(Inventory.quantity), 0) <= 0)
            .all()
        )

        inv_service = InventoryService(self.db)
        near_expiry_products = int(
            inv_service.get_near_expiry_inventory(
                tenant_id=tenant_id,
                days=30,
                store_id=store_id,
            ).get("count")
            or 0
        )
        operational_stock_value, _ = inv_service.get_operational_stock_valuation(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        total_inventory_value = round(float(operational_stock_value), 2)

        return out_of_stock_products, near_expiry_products, total_inventory_value

    @staticmethod
    def _bucket_payment_method(method: Optional[str]) -> str:
        m = (method or "").strip().lower()
        if m == "cash":
            return "cash"
        if m in ("upi", "qr"):
            return "upi"
        if m == "card":
            return "card"
        return "other"

    def _get_payment_summary(
        self,
        tenant_id: int,
        store_id: Optional[int],
        start_date: date,
        end_date: date,
    ) -> dict:
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        ord_q = self.db.query(
            Order.id,
            Order.total_amount,
            Order.payment_status,
            Order.payment_method,
        ).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        if store_id is not None:
            ord_q = ord_q.filter(Order.store_id == store_id)
        orders = ord_q.all()

        pay_q = (
            self.db.query(
                Payment.order_id,
                Payment.payment_method,
                Payment.amount,
            )
            .join(Order, Payment.order_id == Order.id)
            .filter(
                Payment.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
                func.lower(Payment.status).in_(("completed", "success")),
            )
        )
        if store_id is not None:
            pay_q = pay_q.filter(Order.store_id == store_id)
        payments = pay_q.all()

        refund_q = (
            self.db.query(
                Invoice.order_id,
                Refund.refund_method,
                func.coalesce(func.sum(Refund.refund_amount), 0),
            )
            .join(Invoice, Refund.invoice_id == Invoice.id)
            .join(Order, Invoice.order_id == Order.id)
            .filter(
                Refund.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
                func.lower(Refund.status) == "approved",
                func.coalesce(func.lower(Refund.refund_status), "completed") == "completed",
            )
        )
        if store_id is not None:
            refund_q = refund_q.filter(Order.store_id == store_id)
        refund_rows = refund_q.group_by(Invoice.order_id, Refund.refund_method).all()

        order_refunds: Dict[int, float] = {}
        order_refund_methods: Dict[int, List[Tuple[str, float]]] = {}
        for o_id, r_method, r_amt in refund_rows:
            amt = float(r_amt or 0)
            if amt <= 0:
                continue
            order_refunds[o_id] = order_refunds.get(o_id, 0.0) + amt
            order_refund_methods.setdefault(o_id, []).append(
                (self._bucket_payment_method(r_method), amt)
            )

        order_buckets: Dict[int, Dict[str, float]] = {}
        paid_by_order: Dict[int, float] = {}
        for o_id, p_method, p_amt in payments:
            amt = float(p_amt or 0)
            if amt <= 0:
                continue
            paid_by_order[o_id] = paid_by_order.get(o_id, 0.0) + amt
            b_map = order_buckets.setdefault(
                o_id, {"cash": 0.0, "upi": 0.0, "card": 0.0, "other": 0.0}
            )
            b_map[self._bucket_payment_method(p_method)] += amt

        buckets = {"cash": 0.0, "upi": 0.0, "card": 0.0, "other": 0.0}
        pending_amount = 0.0
        for o_id, total_amt, p_status, o_method in orders:
            ord_total = float(total_amt or 0)
            effective_total = max(0.0, ord_total - order_refunds.get(o_id, 0.0))

            if o_id in paid_by_order:
                b_map = order_buckets[o_id]
                raw_paid = paid_by_order[o_id]
            elif (p_status or "").strip().lower() in ("paid", "completed", "success"):
                raw_paid = ord_total
                b_map = {"cash": 0.0, "upi": 0.0, "card": 0.0, "other": 0.0}
                b_map[self._bucket_payment_method(o_method or "cash")] = ord_total
            else:
                raw_paid = 0.0
                b_map = {"cash": 0.0, "upi": 0.0, "card": 0.0, "other": 0.0}

            if raw_paid > effective_total:
                to_deduct = raw_paid - effective_total
                for r_bucket, _ in order_refund_methods.get(o_id, []):
                    if to_deduct <= 0:
                        break
                    take = min(b_map[r_bucket], to_deduct)
                    b_map[r_bucket] -= take
                    to_deduct -= take
                if to_deduct > 0:
                    for key in ("cash", "upi", "card", "other"):
                        if to_deduct <= 0:
                            break
                        take = min(b_map[key], to_deduct)
                        b_map[key] -= take
                        to_deduct -= take
            elif effective_total > raw_paid:
                pending_amount += effective_total - raw_paid

            for key in buckets:
                buckets[key] += b_map[key]

        collected_amount = sum(buckets.values())

        return {
            "collected_amount": round(collected_amount, 2),
            "pending_amount": round(pending_amount, 2),
            "cash": round(buckets["cash"], 2),
            "upi": round(buckets["upi"], 2),
            "card": round(buckets["card"], 2),
            "other": round(buckets["other"], 2),
        }

    def _get_pending_alerts(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> dict:
        unpaid_q = self.db.query(func.count(Order.id)).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
            func.lower(Order.payment_status).in_(("pending", "partial", "unpaid")),
        )
        if store_id is not None:
            unpaid_q = unpaid_q.filter(Order.store_id == store_id)

        returns_q = (
            self.db.query(func.count(OrderReturn.id))
            .join(Order, OrderReturn.order_id == Order.id)
            .filter(
                OrderReturn.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                func.lower(OrderReturn.status) == "requested",
            )
        )
        if store_id is not None:
            returns_q = returns_q.filter(Order.store_id == store_id)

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
            "unpaid_orders": int(unpaid_q.scalar() or 0),
            "pending_returns": int(returns_q.scalar() or 0),
            "pending_purchase_orders": pending_purchase_orders,
        }

    def get_recent_transactions(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        limit: int = 10,
    ):
        self._validate_store(tenant_id, store_id)
        query = self.db.query(Order).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_TRANSACTION_STATUSES),
        )
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)

        rows = (
            query.order_by(Order.created_at.desc(), Order.id.desc())
            .limit(limit)
            .all()
        )

        store_ids = {row.store_id for row in rows if getattr(row, "store_id", None) is not None}
        store_name_map: Dict[int, str] = {}
        if store_ids:
            store_rows = (
                self.db.query(Store.id, Store.name)
                .filter(Store.tenant_id == tenant_id, Store.id.in_(store_ids))
                .all()
            )
            store_name_map = {r[0]: r[1] for r in store_rows}

        return {
            "store_id": store_id,
            "transactions": [
                {
                    "order_id": row.id,
                    "order_number": row.order_number or f"ORD-{row.id}",
                    "store_id": row.store_id,
                    "store_name": store_name_map.get(row.store_id),
                    "amount": float(row.total_amount or 0),
                    "order_status": str(row.status or "unknown"),
                    "payment_status": str(row.payment_status or "pending"),
                    "created_at": row.created_at,
                }
                for row in rows
            ],
        }

    def get_dashboard(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: str = "this_month",
        overview_period: str = "this_year",
        top_products_limit: int = 10,
    ):
        store = self._validate_store(tenant_id, store_id)

        today = date.today()
        tomorrow = today + timedelta(days=1)
        month_start = today.replace(day=1)

        today_sales = self._get_sales_total(tenant_id, store_id, today, tomorrow)
        monthly_sales = self._get_sales_total(tenant_id, store_id, month_start, tomorrow)
        total_revenue = self._get_sales_total(tenant_id, store_id, date(2000, 1, 1), tomorrow)

        total_customers = self._get_total_customers(tenant_id, store_id)
        low_stock_map = self._get_low_stock_map(tenant_id, store_id)
        low_stock_products = sum(low_stock_map.values())

        start_date, end_date = self._period_dates(period)
        period_sales_info = self._get_sales_breakdown(tenant_id, store_id, start_date, end_date)
        total_sales = period_sales_info["total_sales"]
        net_revenue = period_sales_info["net_revenue"]
        tax_amount = period_sales_info["tax_amount"]
        refund_amount = period_sales_info["refund_amount"]
        total_cost = self._get_cost_total(tenant_id, store_id, start_date, end_date)
        products_sold = self._get_products_sold(tenant_id, store_id, start_date, end_date)

        gross_profit = round(net_revenue - total_cost, 2)
        gross_margin_percentage = (
            round((gross_profit / net_revenue) * 100, 2)
            if net_revenue > 0
            else 0.0
        )

        # Resolve per-store targets cleanly without cross-store fallback drop
        targets = self._load_active_targets(tenant_id, store_id, start_date, end_date)
        target_bucket = "year" if period == "this_year" else "month"
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)
        window_days = max(1, (end_date - start_date).days)

        sales_target = self._resolve_store_target_for_window(
            targets, "sales", target_bucket, window_days, start_dt, end_dt
        )
        cost_target = self._resolve_store_target_for_window(
            targets, "cost", target_bucket, window_days, start_dt, end_dt
        )
        products_target = self._resolve_store_target_for_window(
            targets, "products", target_bucket, window_days, start_dt, end_dt
        )

        stores_summary = None
        if store_id is None:
            stores = (
                self.db.query(Store)
                .filter(Store.tenant_id == tenant_id)
                .order_by(Store.id)
                .all()
            )
            today_rows = (
                self.db.query(
                    Order.store_id,
                    func.coalesce(func.sum(Order.total_amount), 0).label("sales"),
                )
                .filter(
                    Order.tenant_id == tenant_id,
                    func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                    Order.created_at >= datetime.combine(today, time.min),
                    Order.created_at < datetime.combine(tomorrow, time.min),
                )
                .group_by(Order.store_id)
                .all()
            )
            today_map = {row.store_id: float(row.sales) for row in today_rows}

            month_rows = (
                self.db.query(
                    Order.store_id,
                    func.coalesce(func.sum(Order.total_amount), 0).label("sales"),
                )
                .filter(
                    Order.tenant_id == tenant_id,
                    func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                    Order.created_at >= datetime.combine(month_start, time.min),
                    Order.created_at < datetime.combine(tomorrow, time.min),
                )
                .group_by(Order.store_id)
                .all()
            )
            month_map = {row.store_id: float(row.sales) for row in month_rows}

            period_rows = (
                self.db.query(
                    Order.store_id,
                    func.coalesce(func.sum(Order.total_amount), 0).label("sales"),
                    func.count(Order.id).label("orders"),
                )
                .filter(
                    Order.tenant_id == tenant_id,
                    func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                    Order.created_at >= start_dt,
                    Order.created_at < end_dt,
                )
                .group_by(Order.store_id)
                .all()
            )
            period_map = {row.store_id: (float(row.sales), int(row.orders)) for row in period_rows}

            today_refund_map = self._get_approved_refund_map_by_store(tenant_id, today, tomorrow)
            month_refund_map = self._get_approved_refund_map_by_store(tenant_id, month_start, tomorrow)
            period_refund_map = self._get_approved_refund_map_by_store(tenant_id, start_date, end_date)

            stores_summary = []
            for current_store in stores:
                p_sales, p_orders = period_map.get(current_store.id, (0.0, 0))
                t_sales = max(0.0, today_map.get(current_store.id, 0.0) - today_refund_map.get(current_store.id, 0.0))
                m_sales = max(0.0, month_map.get(current_store.id, 0.0) - month_refund_map.get(current_store.id, 0.0))
                p_net = max(0.0, p_sales - period_refund_map.get(current_store.id, 0.0))
                stores_summary.append(
                    {
                        "store_id": current_store.id,
                        "store_name": current_store.name,
                        "today_sales": round(t_sales, 2),
                        "monthly_sales": round(m_sales, 2),
                        "period_sales": round(p_net, 2),
                        "orders_count": p_orders,
                        "low_stock_count": low_stock_map.get(current_store.id, 0),
                        "is_active": current_store.is_active,
                    }
                )

        recent = self.get_recent_transactions(
            tenant_id=tenant_id,
            store_id=store_id,
            limit=10,
        )["transactions"]

        orders_count = self._get_orders_count(tenant_id, store_id, start_date, end_date)
        average_order_value = (
            round(total_sales / orders_count, 2) if orders_count > 0 else 0.0
        )

        prev_start, prev_end = self._previous_period_dates(period)
        prev_sales = self._get_sales_total(tenant_id, store_id, prev_start, prev_end)
        if prev_sales > 0:
            sales_growth_percentage = round(
                ((total_sales - prev_sales) / prev_sales) * 100, 2
            )
        else:
            sales_growth_percentage = 100.0 if total_sales > 0 else 0.0

        operating_expenses = self._get_operating_expenses(
            tenant_id, store_id, start_date, end_date
        )
        net_profit = round(gross_profit - operating_expenses, 2)

        pos_sales, online_sales, exchange_sales = self._get_channel_sales(
            tenant_id, store_id, start_date, end_date
        )
        (
            out_of_stock_products,
            near_expiry_products,
            total_inventory_value,
        ) = self._get_inventory_health(tenant_id, store_id)
        payment_summary = self._get_payment_summary(
            tenant_id, store_id, start_date, end_date
        )
        pending_alerts = self._get_pending_alerts(tenant_id, store_id)

        sales_overview = self.get_dashboard_overview(
            tenant_id=tenant_id,
            store_id=store_id,
            period=overview_period,
        )["overview"]
        revenue_vs_cost_monthly = self.get_revenue_vs_cost(
            tenant_id=tenant_id,
            store_id=store_id,
            period=period,
        )["monthly"]
        top_products = self.get_top_products(
            tenant_id=tenant_id,
            store_id=store_id,
            limit=top_products_limit,
            period=period,
        )["top_products"]

        return {
            "mode": "single_store" if store else "all_stores",
            "period": period,
            "store_id": store.id if store else None,
            "store_name": store.name if store else None,
            "today_sales": today_sales,
            "monthly_sales": monthly_sales,
            "total_customers": total_customers,
            "total_revenue": total_revenue,
            "low_stock_products": low_stock_products,
            "stores_summary": stores_summary,
            "total_sales": total_sales,
            "net_revenue": net_revenue,
            "tax_amount": tax_amount,
            "refund_amount": refund_amount,
            "sales_target": sales_target,
            "sales_achievement_percentage": self._achievement(total_sales, sales_target),
            "total_cost": total_cost,
            "cost_target": cost_target,
            "cost_achievement_percentage": self._achievement(total_cost, cost_target),
            "products_sold": products_sold,
            "products_target": products_target,
            "products_achievement_percentage": self._achievement(products_sold, products_target),
            "gross_profit": gross_profit,
            "gross_margin_percentage": gross_margin_percentage,
            "recent_transactions": recent,
            "orders_count": orders_count,
            "average_order_value": average_order_value,
            "sales_growth_percentage": sales_growth_percentage,
            "operating_expenses": operating_expenses,
            "net_profit": net_profit,
            "pos_sales": pos_sales,
            "online_sales": online_sales,
            "exchange_sales": exchange_sales,
            "out_of_stock_products": out_of_stock_products,
            "near_expiry_products": near_expiry_products,
            "total_inventory_value": total_inventory_value,
            "payment_summary": payment_summary,
            "pending_alerts": pending_alerts,
            "sales_overview": sales_overview,
            "revenue_vs_cost_monthly": revenue_vs_cost_monthly,
            "top_products": top_products,
        }

    def get_dashboard_overview(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: str = "this_year",
    ):
        self._validate_store(tenant_id, store_id)
        start_date, end_date = self._period_dates(period)
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)

        query = (
            self._sales_orders_query(tenant_id)
            .with_entities(Order.created_at, Order.total_amount)
            .filter(Order.created_at >= start_dt, Order.created_at < end_dt)
        )
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)

        rows = query.order_by(Order.created_at).all()
        sales_by_date: Dict[date, float] = {}
        for row in rows:
            order_date = row.created_at.date()
            sales_by_date[order_date] = sales_by_date.get(order_date, 0.0) + float(row.total_amount or 0)
        refund_by_date = self._get_approved_refund_map_by_date(
            tenant_id, store_id, start_date, end_date
        )
        for ref_date, ref_amt in refund_by_date.items():
            sales_by_date[ref_date] = max(0.0, sales_by_date.get(ref_date, 0.0) - ref_amt)

        # Single bulk load of targets instead of N+1 loop queries
        targets = self._load_active_targets(tenant_id, store_id, start_date, end_date)
        overview = []

        if period in ("this_month", "last_month"):
            current_day = start_date
            month_days = calendar.monthrange(start_date.year, start_date.month)[1]
            while current_day < end_date:
                d_start, d_end = self._datetime_bounds(current_day, current_day + timedelta(days=1))
                daily_target = self._resolve_store_target_for_window(
                    targets, "sales", "day", month_days, d_start, d_end
                )
                overview.append(
                    {
                        "month": current_day.strftime("%d %b"),
                        "sales": round(sales_by_date.get(current_day, 0.0), 2),
                        "target": round(daily_target, 2),
                    }
                )
                current_day += timedelta(days=1)
        else:
            for month_number in range(1, 13):
                month_start = date(start_date.year, month_number, 1)
                month_end = (
                    date(start_date.year + 1, 1, 1)
                    if month_number == 12
                    else date(start_date.year, month_number + 1, 1)
                )
                month_sales = sum(
                    value
                    for sale_date, value in sales_by_date.items()
                    if month_start <= sale_date < month_end
                )
                m_start_dt, m_end_dt = self._datetime_bounds(month_start, month_end)
                m_days = (month_end - month_start).days
                month_target = self._resolve_store_target_for_window(
                    targets, "sales", "month", m_days, m_start_dt, m_end_dt
                )
                overview.append(
                    {
                        "month": self.MONTH_NAMES[month_number - 1],
                        "sales": round(month_sales, 2),
                        "target": round(month_target, 2),
                    }
                )

        return {
            "store_id": store_id,
            "period": period,
            "overview": overview,
        }

    def get_revenue_vs_cost(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: str = "this_month",
    ):
        self._validate_store(tenant_id, store_id)
        start_date, end_date = self._period_dates(period)
        start_dt, end_dt = self._datetime_bounds(start_date, end_date)

        sales_info = self._get_sales_breakdown(tenant_id, store_id, start_date, end_date)
        revenue = sales_info["total_sales"]
        net_revenue = sales_info["net_revenue"]
        cost = self._get_cost_total(tenant_id, store_id, start_date, end_date)

        gross_profit = round(net_revenue - cost, 2)
        gross_margin_percentage = (
            round((gross_profit / net_revenue) * 100, 2)
            if net_revenue > 0
            else 0.0
        )

        # Build bucketed series (monthly for this_year, daily for this_month/last_month)
        net_ex_tax_expr = case(
            ((Order.subtotal == 0) & (Order.total_amount > 0), Order.total_amount - Order.tax_amount),
            else_=Order.subtotal - Order.discount_amount,
        )
        rev_q = self.db.query(Order.created_at, net_ex_tax_expr).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        cost_q = (
            self.db.query(
                Order.created_at,
                (OrderItem.quantity * func.coalesce(Product.cost_price, 0)),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .join(Product, Product.id == OrderItem.product_id)
            .filter(
                Order.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
                Order.created_at >= start_dt,
                Order.created_at < end_dt,
            )
        )
        if store_id is not None:
            rev_q = rev_q.filter(Order.store_id == store_id)
            cost_q = cost_q.filter(Order.store_id == store_id)

        rev_by_date: Dict[date, float] = {}
        for created_at, val in rev_q.all():
            d = created_at.date()
            rev_by_date[d] = rev_by_date.get(d, 0.0) + float(val or 0)
        refund_by_date = self._get_approved_refund_map_by_date(
            tenant_id, store_id, start_date, end_date, net_of_verified_gst=True
        )
        for ref_d, ref_amt in refund_by_date.items():
            rev_by_date[ref_d] = max(0.0, rev_by_date.get(ref_d, 0.0) - ref_amt)

        cost_by_date: Dict[date, float] = {}
        for created_at, val in cost_q.all():
            d = created_at.date()
            cost_by_date[d] = cost_by_date.get(d, 0.0) + float(val or 0)

        monthly = []
        if period in ("this_month", "last_month"):
            cur = start_date
            while cur < end_date:
                r_val = round(rev_by_date.get(cur, 0.0), 2)
                c_val = round(cost_by_date.get(cur, 0.0), 2)
                monthly.append(
                    {
                        "month": cur.strftime("%d %b"),
                        "revenue": r_val,
                        "cost": c_val,
                        "gross_profit": round(r_val - c_val, 2),
                    }
                )
                cur += timedelta(days=1)
        else:
            for month_num in range(1, 13):
                m_start = date(start_date.year, month_num, 1)
                m_end = (
                    date(start_date.year + 1, 1, 1)
                    if month_num == 12
                    else date(start_date.year, month_num + 1, 1)
                )
                r_val = round(sum(v for d, v in rev_by_date.items() if m_start <= d < m_end), 2)
                c_val = round(sum(v for d, v in cost_by_date.items() if m_start <= d < m_end), 2)
                monthly.append(
                    {
                        "month": self.MONTH_NAMES[month_num - 1],
                        "revenue": r_val,
                        "cost": c_val,
                        "gross_profit": round(r_val - c_val, 2),
                    }
                )

        return {
            "store_id": store_id,
            "period": period,
            "revenue": revenue,
            "net_revenue": net_revenue,
            "tax_amount": sales_info["tax_amount"],
            "refund_amount": sales_info["refund_amount"],
            "cost": cost,
            "gross_profit": gross_profit,
            "gross_margin_percentage": gross_margin_percentage,
            "monthly": monthly,
        }

    def get_top_products(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        limit: int = 10,
        period: Optional[str] = None,
    ):
        self._validate_store(tenant_id, store_id)

        query = (
            self.db.query(
                OrderItem.product_id,
                Product.name.label("product_name"),
                OrderItem.quantity,
                OrderItem.total_amount,
                Order.id.label("order_id"),
                Order.discount_amount.label("order_discount"),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .join(Product, Product.id == OrderItem.product_id)
            .filter(
                Product.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                func.lower(Order.status).notin_(self.EXCLUDED_SALES_STATUSES),
            )
        )
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)

        if period:
            start_date, end_date = self._period_dates(period)
            start_dt, end_dt = self._datetime_bounds(start_date, end_date)
            query = query.filter(Order.created_at >= start_dt, Order.created_at < end_dt)

        raw_rows = query.all()

        # Allocate order-level discount proportionally across each order's line items
        # so product revenue sums accurately without overstating discounted orders.
        order_items_total: Dict[int, float] = {}
        for r in raw_rows:
            order_items_total[r.order_id] = order_items_total.get(r.order_id, 0.0) + float(r.total_amount or 0)

        agg: Dict[int, dict] = {}
        for r in raw_rows:
            line_rev = float(r.total_amount or 0)
            ord_disc = float(r.order_discount or 0)
            ord_sum = order_items_total.get(r.order_id, 0.0)
            if ord_disc > 0 and ord_sum > 0:
                line_rev = max(0.0, line_rev - (ord_disc * (line_rev / ord_sum)))

            entry = agg.get(r.product_id)
            if entry is None:
                entry = {
                    "product_id": r.product_id,
                    "product_name": r.product_name or "Unknown Product",
                    "quantity_sold": Decimal("0"),
                    "revenue": 0.0,
                }
                agg[r.product_id] = entry
            entry["quantity_sold"] += Decimal(str(r.quantity or 0))
            entry["revenue"] += line_rev

        sorted_products = sorted(agg.values(), key=lambda x: x["revenue"], reverse=True)[:limit]
        for item in sorted_products:
            item["revenue"] = round(item["revenue"], 2)

        return {
            "store_id": store_id,
            "period": period,
            "top_products": sorted_products,
        }
