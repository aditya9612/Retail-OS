from app.core.exceptions import NotFoundException
from app.core.security import resolve_effective_store_id
import csv
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import io
from typing import Any, Dict, List, Optional, Union

from fastapi import HTTPException, status
from fastapi.responses import Response, StreamingResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import case, distinct, func, or_
from sqlalchemy.orm import Session

from app.services.excel_export_service import ExcelExportService

from app.models.audit_log import AuditLog
from app.models.category import Category
from app.models.customer import Customer
from app.models.inventory import Inventory
from app.models.invoice import Invoice
from app.models.invoice_item import InvoiceItem
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.order_item_batch_allocation import OrderItemBatchAllocation
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.product_variant import ProductVariant
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.models.refund import Refund
from app.models.store import Store
from app.models.store_expense import StoreExpense
from app.models.user import User
from app.schemas.report import (
    CurrentStockItem,
    CurrentStockResponse,
    CustomerLifetimeValueItem,
    CustomerLifetimeValueResponse,
    CustomerOverviewResponse,
    CustomerRetentionResponse,
    CustomerSegmentsResponse,
    DailySalesResponse,
    GSTSalesResponse,
    GSTSummaryResponse,
    InventoryValuationResponse,
    LowStockItem,
    LowStockResponse,
    MonthlySalesResponse,
    MonthlySalesTopProduct,
    ProductProfitabilityItem,
    ProductProfitabilityResponse,
    ProductVelocityItem,
    ProfitLossResponse,
    ReportExportRequest,
    SlowMovingProductsResponse,
    TopSellingProductsResponse,
    YearlySalesMonthItem,
    YearlySalesResponse,
)
from app.utils.constants import OrderStatus, PaymentStatus, RefundStatus


class ReportService:
    def __init__(self, db: Session):
        self.db = db

    # =========================================================================
    # TENANT & STORE RESOLUTION HELPERS
    # =========================================================================

    def _resolve_tenant_and_store(
        self,
        user_or_tenant: Union[User, int],
        requested_store_id: Optional[int] = None,
    ) -> tuple[int, Optional[int]]:
        """
        Derives tenant_id and resolves store_id based on role and assignment:
        - Store Manager / Staff (user.store_id is set):
            - omitted store_id => force user.store_id
            - requested foreign store_id => 403 Forbidden
        - Tenant Owner / Tenant Admin (user.store_id is None):
            - omitted store_id => tenant-wide (None), or active X-Store-Id context
            - requested store_id => verify Store.tenant_id == current_user.tenant_id; foreign/invalid => 404 Not Found
        """
        if isinstance(user_or_tenant, int):
            return user_or_tenant, requested_store_id

        user: User = user_or_tenant
        if not user.tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User has no tenant assigned",
            )

        resolved_store_id = resolve_effective_store_id(
            self.db,
            user,
            requested_store_id,
            cross_store_msg="Access denied to requested store",
            not_found_msg="Store not found",
        )
        return user.tenant_id, resolved_store_id

    def _scoped_customer_ids_subquery(self, tenant_id: int, store_id: int):
        """Returns distinct customer IDs assigned to the store OR having placed an order in the given store."""
        order_subq = (
            self.db.query(Order.customer_id)
            .filter(
                Order.tenant_id == tenant_id,
                Order.store_id == store_id,
                Order.customer_id.isnot(None),
            )
        )
        return (
            self.db.query(Customer.id.label("customer_id"))
            .filter(
                Customer.tenant_id == tenant_id,
                or_(
                    Customer.store_id == store_id,
                    Customer.id.in_(order_subq),
                ),
            )
            .distinct()
            .subquery()
        )

    _MIN_REPORT_DATE = date(2000, 1, 1)
    _IST_OFFSET = timezone(timedelta(hours=5, minutes=30))

    def _validate_date_range(self, start_date: date, end_date: date) -> None:
        if start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="start_date must be before or equal to end_date",
            )

    def _validate_optional_report_date_range(
        self,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        disallow_future: bool = True,
    ) -> None:
        """Validate optional report start/end dates against ordering, historical bounds, and future IST dates."""
        if start_date is not None and end_date is not None:
            self._validate_date_range(start_date, end_date)
        today_ist = datetime.now(self._IST_OFFSET).date()
        if start_date is not None and start_date < self._MIN_REPORT_DATE:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"start_date cannot be earlier than {self._MIN_REPORT_DATE.isoformat()}",
            )
        if end_date is not None and end_date < self._MIN_REPORT_DATE:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"end_date cannot be earlier than {self._MIN_REPORT_DATE.isoformat()}",
            )
        if disallow_future:
            if start_date is not None and start_date > today_ist:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="start_date cannot be a future date",
                )
            if end_date is not None and end_date > today_ist:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="end_date cannot be a future date",
                )

    # =========================================================================
    # A. SALES REPORTS
    # =========================================================================

    def daily_sales(
        self,
        user_or_tenant: Union[User, int],
        target_date: Optional[date] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        target_date = target_date or date.today()
        start = datetime.combine(target_date, datetime.min.time())
        end = datetime.combine(target_date, datetime.max.time())

        # Orders aggregation
        order_query = self.db.query(
            func.count(Order.id),
            func.coalesce(func.sum(Order.subtotal), Decimal("0.00")),
            func.coalesce(func.sum(Order.discount_amount), Decimal("0.00")),
            func.coalesce(func.sum(Order.tax_amount), Decimal("0.00")),
            func.coalesce(func.sum(Order.total_amount), Decimal("0.00")),
        ).filter(
            Order.tenant_id == tenant_id,
            Order.created_at >= start,
            Order.created_at <= end,
            Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
        )
        if resolved_store_id is not None:
            order_query = order_query.filter(Order.store_id == resolved_store_id)

        res = order_query.first()
        order_count = int(res[0] or 0)
        gross_sales = Decimal(str(res[1] or "0.00"))
        discount_amount = Decimal(str(res[2] or "0.00"))
        tax_amount = Decimal(str(res[3] or "0.00"))
        total_sales = Decimal(str(res[4] or "0.00"))

        # Refunds aggregation (only settled payouts / completed store credit)
        refund_query = self.db.query(
            func.coalesce(func.sum(Refund.refund_amount), Decimal("0.00"))
        ).filter(
            Refund.tenant_id == tenant_id,
            Refund.status == RefundStatus.APPROVED.value,
            func.coalesce(func.lower(Refund.refund_status), "completed") == "completed",
            Refund.created_at >= start,
            Refund.created_at <= end,
        )
        if resolved_store_id is not None:
            refund_query = (
                refund_query.join(Invoice, Refund.invoice_id == Invoice.id)
                .join(Order, Invoice.order_id == Order.id)
                .filter(Order.store_id == resolved_store_id)
            )
        refund_amount = Decimal(str(refund_query.scalar() or "0.00"))

        net_sales = total_sales - refund_amount
        average_order_value = (
            (total_sales / order_count).quantize(Decimal("0.01"))
            if order_count > 0
            else Decimal("0.00")
        )

        # Payment breakdown (sum + transaction count per method)
        payment_query = (
            self.db.query(
                Payment.payment_method,
                func.coalesce(func.sum(Payment.amount), Decimal("0.00")),
                func.count(Payment.id),
            )
            .join(Order, Payment.order_id == Order.id)
            .filter(
                Payment.tenant_id == tenant_id,
                Payment.status == PaymentStatus.COMPLETED.value,
                Payment.created_at >= start,
                Payment.created_at <= end,
            )
        )
        if resolved_store_id is not None:
            payment_query = payment_query.filter(Order.store_id == resolved_store_id)

        payment_rows = payment_query.group_by(Payment.payment_method).all()
        payment_methods = {r[0]: Decimal(str(r[1])) for r in payment_rows}
        payment_method_counts = {r[0]: int(r[2] or 0) for r in payment_rows}

        return {
            "date": str(target_date),
            "order_count": order_count,
            "gross_sales": gross_sales,
            "discount_amount": discount_amount,
            "tax_amount": tax_amount,
            "total_sales": total_sales,
            "refund_amount": refund_amount,
            "net_sales": net_sales,
            "average_order_value": average_order_value,
            "payment_methods": payment_methods,
            "payment_method_counts": payment_method_counts,
            "store_id": resolved_store_id,
        }

    def monthly_sales(
        self,
        user_or_tenant: Union[User, int],
        year: int,
        month: int,
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        start = datetime(year, month, 1)
        next_month = (
            datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
        )
        end = next_month - timedelta(microseconds=1)

        # Orders aggregation
        order_query = self.db.query(
            func.count(Order.id),
            func.coalesce(func.sum(Order.subtotal), Decimal("0.00")),
            func.coalesce(func.sum(Order.discount_amount), Decimal("0.00")),
            func.coalesce(func.sum(Order.tax_amount), Decimal("0.00")),
            func.coalesce(func.sum(Order.total_amount), Decimal("0.00")),
        ).filter(
            Order.tenant_id == tenant_id,
            Order.created_at >= start,
            Order.created_at <= end,
            Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
        )
        if resolved_store_id is not None:
            order_query = order_query.filter(Order.store_id == resolved_store_id)

        res = order_query.first()
        order_count = int(res[0] or 0)
        gross_sales = Decimal(str(res[1] or "0.00"))
        discount_amount = Decimal(str(res[2] or "0.00"))
        tax_amount = Decimal(str(res[3] or "0.00"))
        total_sales = Decimal(str(res[4] or "0.00"))

        # Refunds aggregation (only settled payouts / completed store credit)
        refund_query = self.db.query(
            func.coalesce(func.sum(Refund.refund_amount), Decimal("0.00"))
        ).filter(
            Refund.tenant_id == tenant_id,
            Refund.status == RefundStatus.APPROVED.value,
            func.coalesce(func.lower(Refund.refund_status), "completed") == "completed",
            Refund.created_at >= start,
            Refund.created_at <= end,
        )
        if resolved_store_id is not None:
            refund_query = (
                refund_query.join(Invoice, Refund.invoice_id == Invoice.id)
                .join(Order, Invoice.order_id == Order.id)
                .filter(Order.store_id == resolved_store_id)
            )
        refund_amount = Decimal(str(refund_query.scalar() or "0.00"))
        net_sales = total_sales - refund_amount

        # Previous month sales for growth rate
        if month == 1:
            prev_start = datetime(year - 1, 12, 1)
            prev_end = datetime(year, 1, 1) - timedelta(microseconds=1)
        else:
            prev_start = datetime(year, month - 1, 1)
            prev_end = datetime(year, month, 1) - timedelta(microseconds=1)

        prev_sales_q = self.db.query(
            func.coalesce(func.sum(Order.total_amount), Decimal("0.00"))
        ).filter(
            Order.tenant_id == tenant_id,
            Order.created_at >= prev_start,
            Order.created_at <= prev_end,
            Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
        )
        if resolved_store_id is not None:
            prev_sales_q = prev_sales_q.filter(Order.store_id == resolved_store_id)
        prev_total = Decimal(str(prev_sales_q.scalar() or "0.00"))

        growth_rate_pct: Optional[float] = None
        if prev_total > Decimal("0.00"):
            growth_rate_pct = round(
                float((total_sales - prev_total) / prev_total * 100), 2
            )

        # Top products (group by product_id + name + sku so case-variants on separate product IDs never merge)
        top_products_q = (
            self.db.query(
                OrderItem.product_id,
                Product.name,
                Product.sku,
                func.coalesce(func.sum(OrderItem.quantity), 0),
                func.coalesce(func.sum(OrderItem.total_amount), Decimal("0.00")),
            )
            .join(Order, OrderItem.order_id == Order.id)
            .join(Product, OrderItem.product_id == Product.id)
            .filter(
                Order.tenant_id == tenant_id,
                Order.created_at >= start,
                Order.created_at <= end,
                Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
            )
        )
        if resolved_store_id is not None:
            top_products_q = top_products_q.filter(Order.store_id == resolved_store_id)

        top_rows = (
            top_products_q.group_by(OrderItem.product_id, Product.name, Product.sku)
            .order_by(func.sum(OrderItem.total_amount).desc(), OrderItem.product_id.asc())
            .limit(5)
            .all()
        )
        top_products = [
            {
                "product_id": r[0],
                "product_name": r[1],
                "sku": r[2],
                "quantity_sold": Decimal(str(r[3] or 0)),
                "revenue": Decimal(str(r[4])),
            }
            for r in top_rows
        ]

        return {
            "year": year,
            "month": month,
            "order_count": order_count,
            "gross_sales": gross_sales,
            "discount_amount": discount_amount,
            "tax_amount": tax_amount,
            "total_sales": total_sales,
            "refund_amount": refund_amount,
            "net_sales": net_sales,
            "growth_rate_pct": growth_rate_pct,
            "top_products": top_products,
            "store_id": resolved_store_id,
        }

    def yearly_sales(
        self,
        user_or_tenant: Union[User, int],
        year: int,
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        month_names = [
            "", "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December"
        ]

        monthly_breakdown: List[dict] = []
        total_year_orders = 0
        total_year_gross = Decimal("0.00")
        total_year_sales = Decimal("0.00")
        total_year_net = Decimal("0.00")

        for m in range(1, 13):
            m_start = datetime(year, m, 1)
            m_next = datetime(year + 1, 1, 1) if m == 12 else datetime(year, m + 1, 1)
            m_end = m_next - timedelta(microseconds=1)

            order_q = self.db.query(
                func.count(Order.id),
                func.coalesce(func.sum(Order.subtotal), Decimal("0.00")),
                func.coalesce(func.sum(Order.total_amount), Decimal("0.00")),
            ).filter(
                Order.tenant_id == tenant_id,
                Order.created_at >= m_start,
                Order.created_at <= m_end,
                Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
            )
            if resolved_store_id is not None:
                order_q = order_q.filter(Order.store_id == resolved_store_id)
            res = order_q.first()
            m_orders = int(res[0] or 0)
            m_gross = Decimal(str(res[1] or "0.00"))
            m_total = Decimal(str(res[2] or "0.00"))

            ref_q = self.db.query(
                func.coalesce(func.sum(Refund.refund_amount), Decimal("0.00"))
            ).filter(
                Refund.tenant_id == tenant_id,
                Refund.status == RefundStatus.APPROVED.value,
                func.coalesce(func.lower(Refund.refund_status), "completed") == "completed",
                Refund.created_at >= m_start,
                Refund.created_at <= m_end,
            )
            if resolved_store_id is not None:
                ref_q = (
                    ref_q.join(Invoice, Refund.invoice_id == Invoice.id)
                    .join(Order, Invoice.order_id == Order.id)
                    .filter(Order.store_id == resolved_store_id)
                )
            m_refund = Decimal(str(ref_q.scalar() or "0.00"))
            m_net = m_total - m_refund

            monthly_breakdown.append({
                "month": m,
                "month_name": month_names[m],
                "order_count": m_orders,
                "gross_sales": m_gross,
                "total_sales": m_total,
                "net_sales": m_net,
            })

            total_year_orders += m_orders
            total_year_gross += m_gross
            total_year_sales += m_total
            total_year_net += m_net

        return {
            "year": year,
            "total_orders": total_year_orders,
            "gross_sales": total_year_gross,
            "total_sales": total_year_sales,
            "net_sales": total_year_net,
            "total_gross_sales": total_year_gross,
            "total_net_sales": total_year_net,
            "monthly_breakdown": monthly_breakdown,
            "store_id": resolved_store_id,
        }

    # =========================================================================
    # B. GST REPORTS
    # =========================================================================

    def gst_sales(
        self,
        user_or_tenant: Union[User, int],
        start_date: date,
        end_date: date,
        store_id: Optional[int] = None,
    ) -> dict:
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=False)
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        start = datetime.combine(start_date, datetime.min.time())
        end = datetime.combine(end_date, datetime.max.time())

        inv_query = self.db.query(
            func.count(Invoice.id),
            func.coalesce(func.sum(Invoice.subtotal - Invoice.discount_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.cgst_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.sgst_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.igst_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.tax_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.total_amount), Decimal("0.00")),
        ).filter(
            Invoice.tenant_id == tenant_id,
            Invoice.created_at >= start,
            Invoice.created_at <= end,
        )
        if resolved_store_id is not None:
            inv_query = inv_query.join(Order, Invoice.order_id == Order.id).filter(
                Order.store_id == resolved_store_id
            )

        res = inv_query.first()
        invoice_count = int(res[0] or 0)
        taxable_amount = Decimal(str(res[1] or "0.00"))
        cgst_amount = Decimal(str(res[2] or "0.00"))
        sgst_amount = Decimal(str(res[3] or "0.00"))
        igst_amount = Decimal(str(res[4] or "0.00"))
        total_tax = Decimal(str(res[5] or "0.00"))
        total_amount = Decimal(str(res[6] or "0.00"))

        # Rate breakdown by joining InvoiceItem
        item_q = (
            self.db.query(
                InvoiceItem.gst_rate,
                func.coalesce(
                    func.sum(InvoiceItem.unit_price * InvoiceItem.quantity - InvoiceItem.discount_amount),
                    Decimal("0.00"),
                ),
                func.coalesce(func.sum(InvoiceItem.gst_amount), Decimal("0.00")),
            )
            .join(Invoice, InvoiceItem.invoice_id == Invoice.id)
            .filter(
                Invoice.tenant_id == tenant_id,
                Invoice.created_at >= start,
                Invoice.created_at <= end,
            )
        )
        if resolved_store_id is not None:
            item_q = item_q.join(Order, Invoice.order_id == Order.id).filter(
                Order.store_id == resolved_store_id
            )

        rate_rows = item_q.group_by(InvoiceItem.gst_rate).all()
        rate_breakdown = {
            f"{r[0]}%": {
                "taxable_amount": Decimal(str(r[1])),
                "tax_amount": Decimal(str(r[2])),
            }
            for r in rate_rows
        }

        data_found = invoice_count > 0
        message = (
            "Data not found: No GST sales records found for the selected date range"
            if not data_found
            else "GST sales register report retrieved successfully"
        )

        return {
            "message": message,
            "data_found": data_found,
            "start_date": str(start_date),
            "end_date": str(end_date),
            "invoice_count": invoice_count,
            "taxable_amount": taxable_amount,
            "cgst_amount": cgst_amount,
            "sgst_amount": sgst_amount,
            "igst_amount": igst_amount,
            "total_tax": total_tax,
            "total_amount": total_amount,
            "rate_breakdown": rate_breakdown,
            "store_id": resolved_store_id,
        }

    def gst_summary(
        self,
        user_or_tenant: Union[User, int],
        start_date: date,
        end_date: date,
        store_id: Optional[int] = None,
    ) -> dict:
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=False)
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        start = datetime.combine(start_date, datetime.min.time())
        end = datetime.combine(end_date, datetime.max.time())

        inv_query = self.db.query(
            func.count(Invoice.id),
            func.coalesce(func.sum(Invoice.cgst_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.sgst_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.igst_amount), Decimal("0.00")),
            func.coalesce(func.sum(Invoice.tax_amount), Decimal("0.00")),
        ).filter(
            Invoice.tenant_id == tenant_id,
            Invoice.created_at >= start,
            Invoice.created_at <= end,
        )
        if resolved_store_id is not None:
            inv_query = inv_query.join(Order, Invoice.order_id == Order.id).filter(
                Order.store_id == resolved_store_id
            )

        res = inv_query.first()
        invoice_count = int(res[0] or 0)
        output_cgst = Decimal(str(res[1] or "0.00"))
        output_sgst = Decimal(str(res[2] or "0.00"))
        output_igst = Decimal(str(res[3] or "0.00"))
        total_output_tax = Decimal(str(res[4] or "0.00"))

        input_tax_credit = Decimal("0.00")
        net_tax_liability = total_output_tax - input_tax_credit

        data_found = invoice_count > 0
        message = (
            "Data not found: No GST tax summary records found for the selected date range"
            if not data_found
            else "GST tax summary report retrieved successfully"
        )

        return {
            "message": message,
            "data_found": data_found,
            "start_date": str(start_date),
            "end_date": str(end_date),
            "invoice_count": invoice_count,
            "output_cgst": output_cgst,
            "output_sgst": output_sgst,
            "output_igst": output_igst,
            "total_output_tax": total_output_tax,
            "input_tax_credit": input_tax_credit,
            "net_tax_liability": net_tax_liability,
            "store_id": resolved_store_id,
            "note": "Input Tax Credit (ITC) tracking is not supported in current database schema. Net liability equals total output tax.",
        }

    # =========================================================================
    # C. INVENTORY REPORTS
    # =========================================================================

    def current_stock(
        self,
        user_or_tenant: Union[User, int],
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        q = (
            self.db.query(Inventory, Product)
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                Product.is_active == True,
            )
        )
        if resolved_store_id is not None:
            q = q.filter(Inventory.store_id == resolved_store_id)

        rows = q.all()
        items = []
        total_quantity = 0

        for inv, prod in rows:
            qty = inv.quantity
            total_quantity += qty
            if qty <= 0:
                status_str = "out_of_stock"
            elif qty <= inv.min_stock_level:
                status_str = "low_stock"
            else:
                status_str = "in_stock"

            items.append({
                "product_id": prod.id,
                "product_name": prod.name,
                "sku": prod.sku,
                "store_id": inv.store_id,
                "quantity": qty,
                "min_stock_level": inv.min_stock_level,
                "reorder_point": inv.reorder_point,
                "stock_status": status_str,
            })

        return {
            "total_items": len(items),
            "total_quantity": total_quantity,
            "items": items,
            "store_id": resolved_store_id,
        }

    def low_stock(
        self,
        user_or_tenant: Union[User, int],
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        q = (
            self.db.query(Inventory, Product)
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                Product.is_active == True,
                Inventory.quantity <= Inventory.min_stock_level,
            )
        )
        if resolved_store_id is not None:
            q = q.filter(Inventory.store_id == resolved_store_id)

        rows = q.all()
        items = [
            {
                "product_id": prod.id,
                "product_name": prod.name,
                "sku": prod.sku,
                "store_id": inv.store_id,
                "quantity": inv.quantity,
                "min_stock_level": inv.min_stock_level,
                "reorder_point": inv.reorder_point,
                "deficit": max(Decimal("0"), Decimal(str(inv.min_stock_level or 0)) - Decimal(str(inv.quantity or 0))),
            }
            for inv, prod in rows
        ]

        return {
            "total_low_stock_products": len(items),
            "items": items,
            "store_id": resolved_store_id,
        }

    def inventory_valuation(
        self,
        user_or_tenant: Union[User, int],
        store_id: Optional[int] = None,
    ) -> dict:
        from app.models.category import Category
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )

        items_query = (
            self.db.query(
                Product.id,
                Product.name,
                Product.sku,
                Product.hsn_code,
                Category.name.label("category_name"),
                Inventory.quantity,
                Inventory.min_stock_level,
                Product.cost_price,
                Product.selling_price,
            )
            .join(Inventory, Product.id == Inventory.product_id)
            .outerjoin(Category, Product.category_id == Category.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
                Product.is_active == True,
            )
        )
        if resolved_store_id is not None:
            items_query = items_query.filter(Inventory.store_id == resolved_store_id)

        rows = items_query.all()

        total_units = Decimal("0")
        cost_valuation = Decimal("0.00")
        retail_valuation = Decimal("0.00")
        seen_products = set()

        category_data: Dict[str, Dict[str, Any]] = {}
        items_list: List[Dict[str, Any]] = []
        low_stock_list: List[Dict[str, Any]] = []

        for r in rows:
            p_id = r[0]
            p_name = r[1]
            p_sku = r[2]
            p_hsn = r[3] or ""
            cat_name = r[4] or "Grocery"
            qty = Decimal(str(r[5] or 0))
            min_stock = int(r[6] or 0)
            c_price = Decimal(str(r[7] or "0.00"))
            s_price = Decimal(str(r[8] or "0.00"))

            seen_products.add(p_id)
            total_units += qty
            item_cost_val = (qty * c_price).quantize(Decimal("0.01"))
            item_retail_val = (qty * s_price).quantize(Decimal("0.01"))
            cost_valuation += item_cost_val
            retail_valuation += item_retail_val

            items_list.append({
                "product_id": p_id,
                "product_name": p_name,
                "sku": p_sku,
                "hsn_sac": p_hsn or "-",
                "category": cat_name,
                "stock_qty": qty,
                "cost_price": c_price,
                "retail_price": s_price,
                "total_cost_value": item_cost_val,
                "total_retail_value": item_retail_val,
            })

            # Category aggregation
            if cat_name not in category_data:
                category_data[cat_name] = {
                    "category": cat_name,
                    "products_set": set(),
                    "units": Decimal("0"),
                    "cost_value": Decimal("0.00"),
                    "retail_value": Decimal("0.00"),
                }
            category_data[cat_name]["products_set"].add(p_id)
            category_data[cat_name]["units"] += qty
            category_data[cat_name]["cost_value"] += item_cost_val
            category_data[cat_name]["retail_value"] += item_retail_val

            if qty <= min_stock:
                low_stock_list.append({
                    "product_name": p_name,
                    "sku": p_sku,
                    "category": cat_name,
                    "current_stock": qty,
                    "minimum_stock": min_stock,
                    "status": "Critical" if qty == 0 else "Low Stock",
                })

        category_summary = []
        for cat_name, c_info in category_data.items():
            c_ret_val = c_info["retail_value"]
            share_pct = round(float(c_ret_val / retail_valuation * 100), 2) if retail_valuation > Decimal("0.00") else 0.0
            category_summary.append({
                "category": cat_name,
                "products_count": len(c_info["products_set"]),
                "units": c_info["units"],
                "cost_value": c_info["cost_value"],
                "retail_value": c_ret_val,
                "share_pct": share_pct,
            })
        category_summary.sort(key=lambda x: x["retail_value"], reverse=True)
        items_list.sort(key=lambda x: x["total_retail_value"], reverse=True)

        return {
            "total_products": len(seen_products),
            "total_units": total_units,
            "cost_valuation": cost_valuation,
            "retail_valuation": retail_valuation,
            "items": items_list,
            "category_summary": category_summary,
            "top_products": items_list[:15],
            "low_stock_items": low_stock_list,
            "store_id": resolved_store_id,
            "data_limitation_note": "Valuation reflects current product cost_price; historical cost fluctuations are not tracked.",
        }

    # =========================================================================
    # D. PRODUCT ANALYTICS
    # =========================================================================

    def top_selling_products(
        self,
        user_or_tenant: Union[User, int],
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        limit: int = 10,
        store_id: Optional[int] = None,
    ) -> dict:
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=True)
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )

        q = (
            self.db.query(
                OrderItem.product_id,
                Product.name,
                Product.sku,
                func.coalesce(func.sum(OrderItem.quantity), 0),
                func.coalesce(func.sum(OrderItem.total_amount), Decimal("0.00")),
                func.count(distinct(Order.id)),
            )
            .join(Order, OrderItem.order_id == Order.id)
            .join(Product, OrderItem.product_id == Product.id)
            .filter(
                Order.tenant_id == tenant_id,
                Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
            )
        )
        if resolved_store_id is not None:
            q = q.filter(Order.store_id == resolved_store_id)
        if start_date:
            q = q.filter(Order.created_at >= datetime.combine(start_date, datetime.min.time()))
        if end_date:
            q = q.filter(Order.created_at <= datetime.combine(end_date, datetime.max.time()))

        rows = (
            q.group_by(OrderItem.product_id, Product.name, Product.sku)
            .order_by(func.sum(OrderItem.quantity).desc())
            .limit(limit)
            .all()
        )

        products = [
            {
                "product_id": r[0],
                "product_name": r[1],
                "sku": r[2],
                "quantity_sold": Decimal(str(r[3] or 0)),
                "revenue": Decimal(str(r[4])),
                "orders_count": int(r[5]),
            }
            for r in rows
        ]

        return {
            "limit": limit,
            "data_found": bool(products),
            "message": (
                "Top selling products retrieved successfully"
                if products
                else "No data found"
            ),
            "products": products,
            "store_id": resolved_store_id,
        }

    def slow_moving_products(
        self,
        user_or_tenant: Union[User, int],
        threshold: int,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        store_id: Optional[int] = None,
        include_zero_sales: bool = False,
    ) -> dict:
        """
        Returns products with sales quantity <= caller-supplied threshold.
        By default excludes zero-sales catalog items unless include_zero_sales=True.
        """
        if threshold is None or threshold < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Threshold must be a non-negative integer",
            )
        if threshold > 100000:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Threshold cannot exceed 100000",
            )
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=True)
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )

        sold_q = (
            self.db.query(
                OrderItem.product_id,
                func.coalesce(func.sum(OrderItem.quantity), 0).label("qty_sold"),
                func.coalesce(func.sum(OrderItem.total_amount), Decimal("0.00")).label("rev"),
                func.count(distinct(Order.id)).label("ord_cnt"),
            )
            .join(Order, OrderItem.order_id == Order.id)
            .filter(
                Order.tenant_id == tenant_id,
                Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
            )
        )
        if resolved_store_id is not None:
            sold_q = sold_q.filter(Order.store_id == resolved_store_id)
        if start_date:
            sold_q = sold_q.filter(Order.created_at >= datetime.combine(start_date, datetime.min.time()))
        if end_date:
            sold_q = sold_q.filter(Order.created_at <= datetime.combine(end_date, datetime.max.time()))

        sold_subq = sold_q.group_by(OrderItem.product_id).subquery()

        filters = [
            Product.tenant_id == tenant_id,
            Product.is_active == True,
            func.coalesce(sold_subq.c.qty_sold, 0) <= threshold,
        ]
        if not include_zero_sales:
            filters.append(func.coalesce(sold_subq.c.qty_sold, 0) > 0)

        if resolved_store_id is not None:
            from app.models.inventory import Inventory
            prod_q = (
                self.db.query(
                    Product.id,
                    Product.name,
                    Product.sku,
                    func.coalesce(sold_subq.c.qty_sold, 0),
                    func.coalesce(sold_subq.c.rev, Decimal("0.00")),
                    func.coalesce(sold_subq.c.ord_cnt, 0),
                )
                .join(
                    Inventory,
                    (Inventory.product_id == Product.id)
                    & (Inventory.tenant_id == tenant_id)
                    & (Inventory.store_id == resolved_store_id),
                )
                .outerjoin(sold_subq, Product.id == sold_subq.c.product_id)
                .filter(*filters)
                .order_by(func.coalesce(sold_subq.c.qty_sold, 0).asc())
            )
        else:
            prod_q = (
                self.db.query(
                    Product.id,
                    Product.name,
                    Product.sku,
                    func.coalesce(sold_subq.c.qty_sold, 0),
                    func.coalesce(sold_subq.c.rev, Decimal("0.00")),
                    func.coalesce(sold_subq.c.ord_cnt, 0),
                )
                .outerjoin(sold_subq, Product.id == sold_subq.c.product_id)
                .filter(*filters)
                .order_by(func.coalesce(sold_subq.c.qty_sold, 0).asc())
            )

        rows = prod_q.all()
        products = [
            {
                "product_id": r[0],
                "product_name": r[1],
                "sku": r[2],
                "quantity_sold": Decimal(str(r[3] or 0)),
                "revenue": Decimal(str(r[4])),
                "orders_count": int(r[5]),
            }
            for r in rows
        ]

        return {
            "threshold": threshold,
            "data_found": bool(products),
            "message": (
                "Slow moving products retrieved successfully"
                if products
                else "No data found"
            ),
            "products": products,
            "store_id": resolved_store_id,
        }

    def _resolve_fallback_product_cost_map(
        self, tenant_id: int, product_ids: set[int]
    ) -> dict[int, Decimal]:
        """Resolve latest positive unit cost from batches or purchase orders for products missing cost_price."""
        cost_map: dict[int, Decimal] = {}
        if not product_ids:
            return cost_map

        batch_rows = (
            self.db.query(ProductBatch.product_id, ProductBatch.unit_cost)
            .filter(
                ProductBatch.tenant_id == tenant_id,
                ProductBatch.product_id.in_(product_ids),
                ProductBatch.unit_cost > 0,
            )
            .order_by(ProductBatch.id.desc())
            .all()
        )
        for pid, ucost in batch_rows:
            if pid not in cost_map and ucost is not None:
                cost_map[pid] = Decimal(str(ucost))

        missing_ids = product_ids - set(cost_map.keys())
        if missing_ids:
            po_rows = (
                self.db.query(PurchaseOrderItem.product_id, PurchaseOrderItem.unit_cost)
                .join(PurchaseOrder, PurchaseOrderItem.purchase_order_id == PurchaseOrder.id)
                .filter(
                    PurchaseOrder.tenant_id == tenant_id,
                    PurchaseOrderItem.product_id.in_(missing_ids),
                    PurchaseOrderItem.unit_cost > 0,
                )
                .order_by(PurchaseOrderItem.id.desc())
                .all()
            )
            for pid, ucost in po_rows:
                if pid not in cost_map and ucost is not None:
                    cost_map[pid] = Decimal(str(ucost))

        return cost_map

    def product_profitability(
        self,
        user_or_tenant: Union[User, int],
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        """
        Computes product-level profitability using batch allocation unit_cost when present,
        else variant/product cost_price, with fallback to latest batch or PO purchase cost.
        """
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=True)
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )

        q = (
            self.db.query(
                OrderItem.id,
                Product.id,
                Product.name,
                Product.sku,
                Product.cost_price,
                ProductVariant.cost_price,
                OrderItem.quantity,
                OrderItem.total_amount,
            )
            .join(Order, OrderItem.order_id == Order.id)
            .join(Product, OrderItem.product_id == Product.id)
            .outerjoin(ProductVariant, OrderItem.variant_id == ProductVariant.id)
            .filter(
                Order.tenant_id == tenant_id,
                Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
            )
        )
        if resolved_store_id is not None:
            q = q.filter(Order.store_id == resolved_store_id)
        if start_date:
            q = q.filter(Order.created_at >= datetime.combine(start_date, datetime.min.time()))
        if end_date:
            q = q.filter(Order.created_at <= datetime.combine(end_date, datetime.max.time()))

        item_rows = q.all()

        order_item_ids = [r[0] for r in item_rows]
        alloc_map: dict[int, tuple[Decimal, Decimal]] = {}
        if order_item_ids:
            alloc_rows = (
                self.db.query(
                    OrderItemBatchAllocation.order_item_id,
                    OrderItemBatchAllocation.quantity,
                    OrderItemBatchAllocation.returned_quantity,
                    OrderItemBatchAllocation.unit_cost,
                )
                .filter(OrderItemBatchAllocation.order_item_id.in_(order_item_ids))
                .all()
            )
            for oi_id, alloc_qty, ret_qty, alloc_cost in alloc_rows:
                net_qty = max(Decimal("0"), Decimal(str(alloc_qty or 0)) - Decimal(str(ret_qty or 0)))
                prev_qty, prev_cost = alloc_map.get(oi_id, (Decimal("0"), Decimal("0.00")))
                alloc_map[oi_id] = (
                    prev_qty + net_qty,
                    prev_cost + (net_qty * Decimal(str(alloc_cost or 0))),
                )

        zero_cost_pids = {
            r[1]
            for r in item_rows
            if Decimal(str(r[4] or "0.00")) <= Decimal("0.00")
            and Decimal(str(r[5] or "0.00")) <= Decimal("0.00")
        }
        fallback_cost_map = self._resolve_fallback_product_cost_map(tenant_id, zero_cost_pids)

        agg: dict[int, dict] = {}
        for oi_id, p_id, p_name, p_sku, prod_cost, var_cost, qty_sold, rev in item_rows:
            qty = Decimal(str(qty_sold or 0))
            revenue = Decimal(str(rev or "0.00"))

            if var_cost is not None and Decimal(str(var_cost)) > Decimal("0.00"):
                fallback_unit_cost = Decimal(str(var_cost))
            elif prod_cost is not None and Decimal(str(prod_cost)) > Decimal("0.00"):
                fallback_unit_cost = Decimal(str(prod_cost))
            else:
                fallback_unit_cost = fallback_cost_map.get(p_id, Decimal("0.00"))

            alloc_qty, alloc_cost_sum = alloc_map.get(oi_id, (Decimal("0"), Decimal("0.00")))
            if alloc_qty > Decimal("0"):
                unallocated_qty = max(Decimal("0"), Decimal(qty) - alloc_qty)
                item_cost = alloc_cost_sum + (unallocated_qty * fallback_unit_cost)
            else:
                item_cost = fallback_unit_cost * Decimal(qty)

            entry = agg.setdefault(
                p_id,
                {
                    "product_id": p_id,
                    "product_name": p_name,
                    "sku": p_sku,
                    "quantity_sold": 0,
                    "revenue": Decimal("0.00"),
                    "estimated_cost": Decimal("0.00"),
                },
            )
            entry["quantity_sold"] += qty
            entry["revenue"] += revenue
            entry["estimated_cost"] += item_cost

        total_revenue = Decimal("0.00")
        total_estimated_cost = Decimal("0.00")
        total_estimated_profit = Decimal("0.00")
        products = []

        for entry in agg.values():
            revenue = entry["revenue"].quantize(Decimal("0.01"))
            est_cost = entry["estimated_cost"].quantize(Decimal("0.01"))
            est_profit = (revenue - est_cost).quantize(Decimal("0.01"))
            margin_pct = (
                round(float(est_profit / revenue * 100), 2)
                if revenue > Decimal("0.00")
                else None
            )

            total_revenue += revenue
            total_estimated_cost += est_cost
            total_estimated_profit += est_profit

            products.append({
                "product_id": entry["product_id"],
                "product_name": entry["product_name"],
                "sku": entry["sku"],
                "quantity_sold": entry["quantity_sold"],
                "revenue": revenue,
                "estimated_cost": est_cost,
                "estimated_gross_profit": est_profit,
                "margin_pct": margin_pct,
            })

        return {
            "total_revenue": total_revenue,
            "total_estimated_cost": total_estimated_cost,
            "total_estimated_profit": total_estimated_profit,
            "products": products,
            "store_id": resolved_store_id,
            "data_limitation_note": (
                "Estimated cost uses FIFO/FEFO batch allocations when recorded, "
                "else variant/product cost_price or latest purchase cost."
            ),
        }

    # =========================================================================
    # E. CUSTOMER ANALYTICS
    # =========================================================================

    def customers_overview(
        self,
        user_or_tenant: Union[User, int],
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )

        cust_filters = [Customer.tenant_id == tenant_id]
        if resolved_store_id is not None:
            scoped_subq = self._scoped_customer_ids_subquery(tenant_id, resolved_store_id)
            cust_filters.append(Customer.id.in_(self.db.query(scoped_subq.c.customer_id)))

        total_customers = (
            self.db.query(func.count(Customer.id))
            .filter(*cust_filters)
            .scalar()
            or 0
        )
        active_customers = (
            self.db.query(func.count(Customer.id))
            .filter(*cust_filters, Customer.status == "active")
            .scalar()
            or 0
        )
        inactive_customers = total_customers - active_customers

        total_points = int(
            self.db.query(func.coalesce(func.sum(Customer.loyalty_points), 0))
            .filter(*cust_filters)
            .scalar()
            or 0
        )
        if resolved_store_id is not None:
            valid_statuses = [
                OrderStatus.CONFIRMED.value,
                OrderStatus.PROCESSING.value,
                OrderStatus.SHIPPED.value,
                OrderStatus.DELIVERED.value,
            ]
            spend_val = (
                self.db.query(func.coalesce(func.sum(Order.total_amount), Decimal("0.00")))
                .filter(
                    Order.tenant_id == tenant_id,
                    Order.store_id == resolved_store_id,
                    Order.customer_id.isnot(None),
                    Order.status.in_(valid_statuses),
                )
                .scalar()
            )
            total_spend = Decimal(str(spend_val or "0.00"))
        else:
            spend_val = (
                self.db.query(func.coalesce(func.sum(Customer.total_spend), 0))
                .filter(Customer.tenant_id == tenant_id)
                .scalar()
            )
            total_spend = Decimal(str(spend_val or "0.00"))

        return {
            "store_id": resolved_store_id,
            "total_customers": total_customers,
            "active_customers": active_customers,
            "inactive_customers": inactive_customers,
            "total_loyalty_points": total_points,
            "total_spend_all_customers": total_spend,
        }

    def customers_retention(
        self,
        user_or_tenant: Union[User, int],
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        """
        Uses authoritative Customer.status == 'active'.
        Does not invent an unapproved rolling time window.
        When store_id and/or start_date/end_date are provided, scopes retention
        metrics to customers who have confirmed/delivered orders in that store
        and/or reporting period.
        """
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=False)

        if store_id is not None and store_id <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="store_id must be a positive integer",
            )

        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant,
            requested_store_id=store_id,
        )

        valid_statuses = [OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]
        order_filters = [
            Order.tenant_id == tenant_id,
            Order.customer_id.isnot(None),
            Order.status.in_(valid_statuses),
        ]
        if resolved_store_id is not None:
            order_filters.append(Order.store_id == resolved_store_id)
        if start_date is not None:
            order_filters.append(Order.created_at >= datetime.combine(start_date, datetime.min.time()))
        if end_date is not None:
            order_filters.append(Order.created_at <= datetime.combine(end_date, datetime.max.time()))

        is_scoped = resolved_store_id is not None or start_date is not None or end_date is not None
        if is_scoped:
            scoped_customers_subq = (
                self.db.query(Order.customer_id)
                .filter(*order_filters)
                .distinct()
                .subquery()
            )
            total_customers = (
                self.db.query(func.count(Customer.id))
                .filter(
                    Customer.tenant_id == tenant_id,
                    Customer.id.in_(self.db.query(scoped_customers_subq.c.customer_id)),
                )
                .scalar()
                or 0
            )
            active_customers = (
                self.db.query(func.count(Customer.id))
                .filter(
                    Customer.tenant_id == tenant_id,
                    Customer.status == "active",
                    Customer.id.in_(self.db.query(scoped_customers_subq.c.customer_id)),
                )
                .scalar()
                or 0
            )
        else:
            total_customers = (
                self.db.query(func.count(Customer.id))
                .filter(Customer.tenant_id == tenant_id)
                .scalar()
                or 0
            )
            active_customers = (
                self.db.query(func.count(Customer.id))
                .filter(Customer.tenant_id == tenant_id, Customer.status == "active")
                .scalar()
                or 0
            )

        repeat_subq = (
            self.db.query(Order.customer_id)
            .filter(*order_filters)
            .group_by(Order.customer_id)
            .having(func.count(Order.id) > 1)
            .subquery()
        )
        repeat_customers = (
            self.db.query(func.count(repeat_subq.c.customer_id)).scalar() or 0
        )

        repeat_rate = (
            round(float(repeat_customers / total_customers * 100), 2)
            if total_customers > 0
            else 0.0
        )
        retention_rate = (
            round(float(active_customers / total_customers * 100), 2)
            if total_customers > 0
            else 0.0
        )

        return {
            "total_customers": total_customers,
            "active_customers": active_customers,
            "repeat_customers": repeat_customers,
            "repeat_purchase_rate": repeat_rate,
            "retention_rate": retention_rate,
            "store_id": resolved_store_id,
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
        }

    def customers_lifetime_value(
        self,
        user_or_tenant: Union[User, int],
        limit: int = 10,
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )

        valid_statuses = [
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
            OrderStatus.SHIPPED.value,
            OrderStatus.DELIVERED.value,
        ]

        order_filters = [
            Order.tenant_id == tenant_id,
            Order.customer_id.isnot(None),
            Order.status.in_(valid_statuses),
        ]
        if resolved_store_id is not None:
            order_filters.append(Order.store_id == resolved_store_id)

        # Authoritative per-customer order spend & count
        order_stats_subq = (
            self.db.query(
                Order.customer_id.label("customer_id"),
                func.coalesce(func.sum(Order.total_amount), Decimal("0.00")).label("ord_spend"),
                func.count(Order.id).label("ord_cnt"),
            )
            .filter(*order_filters)
            .group_by(Order.customer_id)
            .subquery()
        )

        # Use store-specific order spend when store-scoped to avoid leaking global Customer.total_spend.
        stored_spend_expr = func.coalesce(Customer.total_spend, 0)
        order_spend_expr = func.coalesce(order_stats_subq.c.ord_spend, Decimal("0.00"))
        effective_spend_expr = (
            order_spend_expr
            if resolved_store_id is not None
            else case(
                (stored_spend_expr > 0, stored_spend_expr),
                else_=order_spend_expr,
            )
        )

        cust_filters = [Customer.tenant_id == tenant_id]
        if resolved_store_id is not None:
            scoped_subq = self._scoped_customer_ids_subquery(tenant_id, resolved_store_id)
            cust_filters.append(Customer.id.in_(self.db.query(scoped_subq.c.customer_id)))

        all_rows = (
            self.db.query(
                Customer.id,
                Customer.name,
                Customer.email,
                Customer.phone,
                Customer.status,
                effective_spend_expr.label("effective_spend"),
                func.coalesce(order_stats_subq.c.ord_cnt, 0).label("ord_cnt"),
            )
            .outerjoin(order_stats_subq, Customer.id == order_stats_subq.c.customer_id)
            .filter(*cust_filters)
            .order_by(effective_spend_expr.desc(), Customer.id.asc())
            .all()
        )

        # Compute Average CLV over paying/active customers (exclude inactive/zero-spend rows)
        paying_spends = [
            Decimal(str(r[5] or "0.00"))
            for r in all_rows
            if Decimal(str(r[5] or "0.00")) > Decimal("0.00")
        ]
        if paying_spends:
            total_spend_sum = sum(paying_spends, Decimal("0.00"))
            counted_customers = len(paying_spends)
            avg_ltv = (total_spend_sum / Decimal(counted_customers)).quantize(Decimal("0.01"))
        else:
            total_spend_sum = Decimal("0.00")
            counted_customers = 0
            avg_ltv = Decimal("0.00")

        top_customers = [
            {
                "customer_id": r[0],
                "name": r[1],
                "email": r[2],
                "phone": r[3],
                "total_spend": Decimal(str(r[5] or "0.00")).quantize(Decimal("0.01")),
                "orders_count": int(r[6] or 0),
            }
            for r in all_rows[:limit]
        ]

        return {
            "store_id": resolved_store_id,
            "average_lifetime_value": avg_ltv,
            "total_customers_counted": counted_customers,
            "total_spend": total_spend_sum.quantize(Decimal("0.01")),
            "top_customers": top_customers,
        }

    def customers_segments(
        self,
        user_or_tenant: Union[User, int],
        store_id: Optional[int] = None,
    ) -> dict:
        """
        Uses existing customers.segment values.
        Does not infer VIP or other segments from arbitrary spend thresholds.
        """
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )

        cust_filters = [Customer.tenant_id == tenant_id]
        if resolved_store_id is not None:
            scoped_subq = self._scoped_customer_ids_subquery(tenant_id, resolved_store_id)
            cust_filters.append(Customer.id.in_(self.db.query(scoped_subq.c.customer_id)))

        rows = (
            self.db.query(Customer.segment, func.count(Customer.id))
            .filter(*cust_filters)
            .group_by(Customer.segment)
            .all()
        )

        segment_counts = {r[0]: int(r[1]) for r in rows}
        total_categorized = sum(segment_counts.values())

        return {
            "store_id": resolved_store_id,
            "segment_counts": segment_counts,
            "total_categorized": total_categorized,
        }

    # =========================================================================
    # F. PROFIT & LOSS REPORT
    # =========================================================================

    def profit_loss(
        self,
        user_or_tenant: Union[User, int],
        start_date: date,
        end_date: date,
        store_id: Optional[int] = None,
    ) -> dict:
        """
        Computes transparent multi-field Profit & Loss metrics:
        - gross_sales, discounts, tax_amount, invoiced_revenue
        - net_revenue_tax_exclusive
        - refund_amount
        - cogs (OrderItem.quantity * current Product.cost_price; historical cost snapshots unavailable)
        - operating_expenses (StoreExpense scoped through Store.tenant_id == current tenant)
        - gross_profit
        - net_profit
        """
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=True)
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        start = datetime.combine(start_date, datetime.min.time())
        end = datetime.combine(end_date, datetime.max.time())

        # Revenue components
        order_q = self.db.query(
            func.coalesce(func.sum(Order.subtotal), Decimal("0.00")),
            func.coalesce(func.sum(Order.discount_amount), Decimal("0.00")),
            func.coalesce(func.sum(Order.tax_amount), Decimal("0.00")),
            func.coalesce(func.sum(Order.total_amount), Decimal("0.00")),
        ).filter(
            Order.tenant_id == tenant_id,
            Order.created_at >= start,
            Order.created_at <= end,
            Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
        )
        if resolved_store_id is not None:
            order_q = order_q.filter(Order.store_id == resolved_store_id)

        res = order_q.first()
        gross_sales = Decimal(str(res[0] or "0.00"))
        discounts = Decimal(str(res[1] or "0.00"))
        tax_amount = Decimal(str(res[2] or "0.00"))
        invoiced_revenue = Decimal(str(res[3] or "0.00"))
        net_revenue_tax_exclusive = gross_sales - discounts

        # Refunds (settled payouts / completed store credit only)
        refund_q = self.db.query(
            func.coalesce(func.sum(Refund.refund_amount), Decimal("0.00"))
        ).filter(
            Refund.tenant_id == tenant_id,
            Refund.status == RefundStatus.APPROVED.value,
            func.coalesce(func.lower(Refund.refund_status), "completed") == "completed",
            Refund.created_at >= start,
            Refund.created_at <= end,
        )
        if resolved_store_id is not None:
            refund_q = (
                refund_q.join(Invoice, Refund.invoice_id == Invoice.id)
                .join(Order, Invoice.order_id == Order.id)
                .filter(Order.store_id == resolved_store_id)
            )
        refund_amount = Decimal(str(refund_q.scalar() or "0.00"))

        # COGS using current Product.cost_price
        cogs_q = (
            self.db.query(
                func.coalesce(
                    func.sum(OrderItem.quantity * Product.cost_price),
                    Decimal("0.00"),
                )
            )
            .join(Order, OrderItem.order_id == Order.id)
            .join(Product, OrderItem.product_id == Product.id)
            .filter(
                Order.tenant_id == tenant_id,
                Order.created_at >= start,
                Order.created_at <= end,
                Order.status.in_([OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value]),
            )
        )
        if resolved_store_id is not None:
            cogs_q = cogs_q.filter(Order.store_id == resolved_store_id)
        cogs = Decimal(str(cogs_q.scalar() or "0.00"))

        # Operating expenses: StoreExpense joined with Store for tenant isolation
        expense_q = (
            self.db.query(
                func.coalesce(func.sum(StoreExpense.amount), Decimal("0.00"))
            )
            .join(Store, StoreExpense.store_id == Store.id)
            .filter(
                Store.tenant_id == tenant_id,
                StoreExpense.status == "active",
                StoreExpense.expense_date >= start_date,
                StoreExpense.expense_date <= end_date,
            )
        )
        if resolved_store_id is not None:
            expense_q = expense_q.filter(StoreExpense.store_id == resolved_store_id)
        operating_expenses = Decimal(str(expense_q.scalar() or "0.00"))

        gross_profit = net_revenue_tax_exclusive - cogs
        net_profit = gross_profit - operating_expenses - refund_amount

        return {
            "start_date": str(start_date),
            "end_date": str(end_date),
            "store_id": resolved_store_id,
            "gross_sales": gross_sales,
            "discounts": discounts,
            "tax_amount": tax_amount,
            "invoiced_revenue": invoiced_revenue,
            "net_revenue_tax_exclusive": net_revenue_tax_exclusive,
            "refund_amount": refund_amount,
            "cogs": cogs,
            "operating_expenses": operating_expenses,
            "gross_profit": gross_profit,
            "net_profit": net_profit,
            "cogs_data_limitation": "COGS is estimated as sum(OrderItem.quantity * current Product.cost_price).",
            # Legacy compatibility fields
            "revenue": float(invoiced_revenue),
            "cost": float(cogs),
            "profit": float(net_profit),
        }

    # =========================================================================
    # G. EXPORT (CSV, EXCEL, PDF)
    # =========================================================================

    def export_report(
        self,
        user: User,
        data: ReportExportRequest,
    ) -> StreamingResponse:
        rtype = data.report_type.value if hasattr(data.report_type, "value") else str(data.report_type)
        fmt = (data.format.value if hasattr(data.format, "value") else str(data.format)).lower()

        from app.services.document_settings_service import DocumentSettingsService
        from app.services.document_renderer_service import DocumentRenderer

        branding = None
        resolved_store_id = data.store_id
        try:
            tenant_id, resolved_store_id = self._resolve_tenant_and_store(user, data.store_id)
            branding_store_id = resolved_store_id
            if branding_store_id is None and getattr(data, "store_ids", None) and len(data.store_ids) == 1:
                branding_store_id = data.store_ids[0]
            branding = DocumentSettingsService(self.db).resolve_branding(
                tenant_id=tenant_id,
                store_id=branding_store_id,
            )
        except HTTPException:
            raise
        except Exception:
            try:
                branding_store_id = resolved_store_id
                if branding_store_id is None and getattr(data, "store_ids", None) and len(data.store_ids) == 1:
                    branding_store_id = data.store_ids[0]
                branding = DocumentSettingsService(self.db).resolve_branding(
                    tenant_id=getattr(user, "tenant_id", None) or 1,
                    store_id=branding_store_id,
                )
            except Exception:
                branding = None

        headers: List[str] = []
        rows: List[List[Any]] = []
        metadata: Dict[str, Any] = {}
        kpis: List[Dict[str, Any]] = []
        title = rtype.replace("_", " ").title()

        if rtype == "sales_daily":
            tdate = data.target_date or (data.start_date or date.today())
            res = self.daily_sales(user, target_date=tdate, store_id=resolved_store_id)
            title = "Daily Sales Report"
            metadata = {"Date": str(res["date"]), "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Order Count", "value": res["order_count"]},
                {"label": "Gross Sales", "value": res["gross_sales"]},
                {"label": "Net Sales", "value": res["net_sales"]},
                {"label": "AOV", "value": res["average_order_value"]},
            ]
            headers = ["Metric", "Value"]
            rows = [
                ["Date", res["date"]],
                ["Order Count", res["order_count"]],
                ["Gross Sales", str(res["gross_sales"])],
                ["Discounts", str(res["discount_amount"])],
                ["Tax Amount", str(res["tax_amount"])],
                ["Total Sales", str(res["total_sales"])],
                ["Refund Amount", str(res["refund_amount"])],
                ["Net Sales", str(res["net_sales"])],
                ["AOV", str(res["average_order_value"])],
            ]

        elif rtype == "sales_monthly":
            year = data.year or date.today().year
            month = data.month or date.today().month
            res = self.monthly_sales(user, year=year, month=month, store_id=resolved_store_id)
            title = f"Monthly Sales Report ({res['year']}-{res['month']:02d})"
            metadata = {"Year": res["year"], "Month": res["month"], "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Order Count", "value": res["order_count"]},
                {"label": "Gross Sales", "value": res["gross_sales"]},
                {"label": "Net Sales", "value": res["net_sales"]},
                {"label": "Growth Rate", "value": f"{res['growth_rate_pct']}%" if res["growth_rate_pct"] is not None else "N/A"},
            ]
            headers = ["Metric", "Value"]
            rows = [
                ["Year", res["year"]],
                ["Month", datetime(res["year"], res["month"], 1).strftime("%B %Y")],
                ["Order Count", res["order_count"]],
                ["Gross Sales", str(res["gross_sales"])],
                ["Discounts", str(res["discount_amount"])],
                ["Tax Amount", str(res["tax_amount"])],
                ["Total Sales", str(res["total_sales"])],
                ["Refund Amount", str(res["refund_amount"])],
                ["Net Sales", str(res["net_sales"])],
                ["Growth Rate %", str(res["growth_rate_pct"]) if res["growth_rate_pct"] is not None else "N/A"],
            ]

        elif rtype == "sales_yearly":
            year = data.year or date.today().year
            res = self.yearly_sales(user, year=year, store_id=resolved_store_id)
            title = f"Yearly Sales Report ({res['year']})"
            metadata = {"Year": res["year"], "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Total Orders", "value": res.get("total_orders", 0)},
                {"label": "Gross Sales", "value": res.get("gross_sales", res.get("total_gross_sales", Decimal("0.00")))},
                {"label": "Total Sales", "value": res.get("total_sales", Decimal("0.00"))},
                {"label": "Net Sales", "value": res.get("net_sales", res.get("total_net_sales", Decimal("0.00")))},
            ]
            headers = ["Month", "Orders", "Gross Sales", "Total Sales", "Net Sales"]
            for m in res["monthly_breakdown"]:
                rows.append([
                    m["month_name"],
                    m["order_count"],
                    str(m["gross_sales"]),
                    str(m["total_sales"]),
                    str(m["net_sales"]),
                ])

        elif rtype == "gst_sales":
            sdate = data.start_date or date.today().replace(day=1)
            edate = data.end_date or date.today()
            res = self.gst_sales(user, start_date=sdate, end_date=edate, store_id=resolved_store_id)
            title = "GST Sales Report"
            metadata = {"Period": f"{res['start_date']} to {res['end_date']}", "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Invoice Count", "value": res["invoice_count"]},
                {"label": "Taxable Amount", "value": res["taxable_amount"]},
                {"label": "Total Tax", "value": res["total_tax"]},
                {"label": "Total Amount", "value": res["total_amount"]},
            ]
            headers = ["Metric", "Value"]
            rows = [
                ["Period", f"{res['start_date']} to {res['end_date']}"],
                ["Invoice Count", res["invoice_count"]],
                ["Taxable Amount", str(res["taxable_amount"])],
                ["CGST", str(res["cgst_amount"])],
                ["SGST", str(res["sgst_amount"])],
                ["IGST", str(res["igst_amount"])],
                ["Total Tax", str(res["total_tax"])],
                ["Total Amount", str(res["total_amount"])],
            ]

        elif rtype == "gst_summary":
            sdate = data.start_date or date.today().replace(day=1)
            edate = data.end_date or date.today()
            res = self.gst_summary(user, start_date=sdate, end_date=edate, store_id=resolved_store_id)
            title = "GST Summary Report"
            metadata = {"Period": f"{res['start_date']} to {res['end_date']}", "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Invoice Count", "value": res["invoice_count"]},
                {"label": "Output Tax", "value": res["total_output_tax"]},
                {"label": "Input Tax Credit", "value": res["input_tax_credit"]},
                {"label": "Net Tax Liability", "value": res["net_tax_liability"]},
            ]
            headers = ["Metric", "Value"]
            rows = [
                ["Period", f"{res['start_date']} to {res['end_date']}"],
                ["Invoice Count", res["invoice_count"]],
                ["Output CGST", str(res["output_cgst"])],
                ["Output SGST", str(res["output_sgst"])],
                ["Output IGST", str(res["output_igst"])],
                ["Total Output Tax", str(res["total_output_tax"])],
                ["Input Tax Credit", str(res["input_tax_credit"])],
                ["Net Tax Liability", str(res["net_tax_liability"])],
            ]

        elif rtype == "inventory_stock":
            res = self.current_stock(user, store_id=resolved_store_id)
            title = "Inventory Stock Report"
            metadata = {"As of Date": date.today().isoformat(), "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [{"label": "Total Items", "value": len(res.get("items", []))}]
            headers = ["Product", "SKU", "Store ID", "Quantity", "Min Stock", "Status"]
            for it in res["items"]:
                rows.append([
                    it["product_name"],
                    it["sku"],
                    it["store_id"],
                    it["quantity"],
                    it["min_stock_level"],
                    it["stock_status"],
                ])

        elif rtype == "inventory_low":
            res = self.low_stock(user, store_id=resolved_store_id)
            inv_scope_q = (
                self.db.query(func.count(Inventory.id))
                .join(Product, Inventory.product_id == Product.id)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.batch_id.is_(None),
                    Product.is_active == True,
                )
            )
            if resolved_store_id is not None:
                inv_scope_q = inv_scope_q.filter(Inventory.store_id == resolved_store_id)
            res["total_inventory_skus"] = int(inv_scope_q.scalar() or 0)
            title = "Low Stock & Reorder Report"
            metadata = {"As of Date": date.today().isoformat(), "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "SKUs Audited", "value": res["total_inventory_skus"]},
                {"label": "Low Stock SKUs", "value": len(res.get("items", []))},
            ]
            headers = ["Product", "SKU", "Store ID", "Quantity", "Min Stock", "Deficit"]
            for it in res["items"]:
                rows.append([
                    it["product_name"],
                    it["sku"],
                    it["store_id"],
                    it["quantity"],
                    it["min_stock_level"],
                    it["deficit"],
                ])

        elif rtype == "inventory_valuation":
            res = self.inventory_valuation(user, store_id=resolved_store_id)
            title = "Inventory Valuation Report"
            metadata = {"Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Total Products", "value": res["total_products"]},
                {"label": "Total Units", "value": res["total_units"]},
                {"label": "Cost Valuation", "value": res["cost_valuation"]},
                {"label": "Retail Valuation", "value": res["retail_valuation"]},
            ]
            if res.get("items"):
                headers = ["Product", "SKU", "HSN/SAC", "Category", "Stock Qty", "Cost Price", "Retail Price", "Total Cost Value", "Total Retail Value"]
                for it in res["items"]:
                    rows.append([
                        it["product_name"],
                        it["sku"],
                        it.get("hsn_sac", "-"),
                        it["category"],
                        it["stock_qty"],
                        str(it["cost_price"]),
                        str(it["retail_price"]),
                        str(it["total_cost_value"]),
                        str(it["total_retail_value"]),
                    ])
            else:
                headers = ["Metric", "Value"]
                rows = [
                    ["Total Products", res["total_products"]],
                    ["Total Units", res["total_units"]],
                    ["Cost Valuation", str(res["cost_valuation"])],
                    ["Retail Valuation", str(res["retail_valuation"])],
                ]

        elif rtype == "products_top_selling":
            res = self.top_selling_products(
                user,
                start_date=data.start_date,
                end_date=data.end_date,
                limit=data.limit or 10,
                store_id=resolved_store_id,
            )
            title = "Top Selling Products Report"
            metadata = {"Limit": data.limit or 10, "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [{"label": "Products Listed", "value": len(res.get("products", []))}]
            headers = ["Product", "SKU", "Qty Sold", "Revenue", "Orders"]
            for p in res["products"]:
                rows.append([
                    p["product_name"],
                    p["sku"],
                    p["quantity_sold"],
                    str(p["revenue"]),
                    p["orders_count"],
                ])

        elif rtype == "products_slow_moving":
            res = self.slow_moving_products(
                user,
                threshold=data.threshold if data.threshold is not None else 5,
                start_date=data.start_date,
                end_date=data.end_date,
                store_id=resolved_store_id,
                include_zero_sales=getattr(data, "include_zero_sales", False),
            )
            title = "Slow Moving Products Report"
            metadata = {"Threshold": res["threshold"], "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Threshold", "value": res["threshold"]},
                {"label": "Slow Products", "value": len(res.get("products", []))},
            ]
            headers = ["Product", "SKU", "Qty Sold", "Revenue", "Orders"]
            for p in res["products"]:
                rows.append([
                    p["product_name"],
                    p["sku"],
                    p["quantity_sold"],
                    str(p["revenue"]),
                    p["orders_count"],
                ])

        elif rtype == "products_profitability":
            res = self.product_profitability(
                user,
                start_date=data.start_date,
                end_date=data.end_date,
                store_id=resolved_store_id,
            )
            title = "Product Profitability Report"
            metadata = {"Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Total Revenue", "value": res["total_revenue"]},
                {"label": "Estimated Cost", "value": res["total_estimated_cost"]},
                {"label": "Estimated Profit", "value": res["total_estimated_profit"]},
            ]
            headers = ["Product", "SKU", "Qty Sold", "Revenue", "Cost", "Profit", "Margin %"]
            for p in res["products"]:
                rows.append([
                    p["product_name"],
                    p["sku"],
                    p["quantity_sold"],
                    str(p["revenue"]),
                    str(p["estimated_cost"]),
                    str(p["estimated_gross_profit"]),
                    f"{p['margin_pct']}%" if p["margin_pct"] is not None else "N/A",
                ])

        elif rtype == "profit_loss":
            sdate = data.start_date or date.today().replace(day=1)
            edate = data.end_date or date.today()
            res = self.profit_loss(user, start_date=sdate, end_date=edate, store_id=resolved_store_id)
            title = "Profit and Loss Statement"
            metadata = {"Period": f"{res['start_date']} to {res['end_date']}", "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Gross Sales", "value": res["gross_sales"]},
                {"label": "Gross Profit", "value": res["gross_profit"]},
                {"label": "Net Profit", "value": res["net_profit"]},
            ]
            headers = ["Financial Component", "Amount"]
            rows = [
                ["Gross Sales", str(res["gross_sales"])],
                ["Discounts", str(res["discounts"])],
                ["Tax Amount", str(res["tax_amount"])],
                ["Invoiced Revenue", str(res["invoiced_revenue"])],
                ["Net Revenue (Tax Exclusive)", str(res["net_revenue_tax_exclusive"])],
                ["Refund Amount", str(res["refund_amount"])],
                ["COGS (Cost of Goods Sold)", str(res["cogs"])],
                ["Operating Expenses", str(res["operating_expenses"])],
                ["Gross Profit", str(res["gross_profit"])],
                ["Net Profit", str(res["net_profit"])],
            ]

        elif rtype == "customers_overview":
            res = self.customers_overview(user, store_id=resolved_store_id)
            title = "Customer Overview Report"
            metadata = {"Generated": date.today().isoformat(), "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Total Customers", "value": res["total_customers"]},
                {"label": "Active Customers", "value": res["active_customers"]},
                {"label": "Total Spend", "value": res["total_spend_all_customers"]},
            ]
            headers = ["Metric", "Value"]
            rows = [
                ["Total Customers", res["total_customers"]],
                ["Active Customers", res["active_customers"]],
                ["Inactive Customers", res["inactive_customers"]],
                ["Total Loyalty Points", res["total_loyalty_points"]],
                ["Total Customer Spend", str(res["total_spend_all_customers"])],
            ]

        elif rtype == "customers_retention":
            res = self.customers_retention(
                user,
                start_date=data.start_date,
                end_date=data.end_date,
                store_id=resolved_store_id,
            )
            title = "Customer Retention Report"
            metadata = {
                "Generated": date.today().isoformat(),
                "Store ID": res["store_id"] if res.get("store_id") is not None else "All Stores",
            }
            if res.get("start_date"):
                metadata["Start Date"] = res["start_date"]
            if res.get("end_date"):
                metadata["End Date"] = res["end_date"]
            kpis = [
                {"label": "Total Customers", "value": res["total_customers"]},
                {"label": "Active Customers", "value": res["active_customers"]},
                {"label": "Repeat Customers", "value": res["repeat_customers"]},
                {"label": "Retention Rate", "value": f"{res['retention_rate']}%"},
            ]
            headers = ["Metric", "Value"]
            rows = [
                ["Total Customers", res["total_customers"]],
                ["Active Customers", res["active_customers"]],
                ["Repeat Customers", res["repeat_customers"]],
                ["Repeat Purchase Rate", f"{res['repeat_purchase_rate']}%"],
                ["Retention Rate", f"{res['retention_rate']}%"],
            ]

        elif rtype == "customers_lifetime_value":
            res = self.customers_lifetime_value(user, limit=data.limit or 20, store_id=resolved_store_id)
            title = "Customer Lifetime Value Report"
            metadata = {"Average LTV": str(res.get("average_lifetime_value", 0)), "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Average LTV", "value": res.get("average_lifetime_value", 0)},
                {"label": "Top Customers", "value": len(res.get("top_customers", []))},
            ]
            headers = ["Customer ID", "Name", "Phone", "Email", "Total Spend", "Orders Count"]
            for c in res.get("top_customers", []):
                rows.append([
                    c["customer_id"],
                    c["name"],
                    c.get("phone") or "",
                    c.get("email") or "",
                    str(c["total_spend"]),
                    c["orders_count"],
                ])

        elif rtype == "customers_segments":
            res = self.customers_segments(user, store_id=resolved_store_id)
            title = "Customer Segments Report"
            metadata = {"Total Categorized": res["total_categorized"], "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [{"label": "Total Categorized", "value": res["total_categorized"]}]
            headers = ["Segment", "Count"]
            for seg, cnt in res["segment_counts"].items():
                rows.append([seg, cnt])

        elif rtype in ("daily_billing", "daily_billing_closure"):
            tdate = data.target_date or (data.start_date or date.today())
            res = self.daily_billing_closure(user, tdate, store_id=resolved_store_id)
            title = f"Daily Billing Closure ({res['date']})"
            metadata = {"Date": res["date"], "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Invoices", "value": res["invoice_count"]},
                {"label": "Total Sales", "value": res["total_sales"]},
                {"label": "Net Collection", "value": res["net_collection"]},
            ]
            headers = ["Metric", "Value"]
            rows = [
                ["Date", res["date"]],
                ["Invoice Count", res["invoice_count"]],
                ["Gross Sales", f"{res.get('gross_sales', res['total_sales']):.2f}"],
                ["Discount Amount", f"{res['discount_amount']:.2f}"],
                ["Tax Amount", f"{res.get('tax_amount', 0.0):.2f}"],
                ["Total Sales", f"{res['total_sales']:.2f}"],
                ["Cash Sales", f"{res['cash_sales']:.2f}"],
                ["Card Sales", f"{res['card_sales']:.2f}"],
                ["UPI Sales", f"{res['upi_sales']:.2f}"],
                ["Wallet Sales", f"{res['wallet_sales']:.2f}"],
                ["Refund Amount", f"{res['refund_amount']:.2f}"],
                ["Net Collection", f"{res['net_collection']:.2f}"],
            ]

        elif rtype == "payment_summary":
            sdate = data.start_date or date.today().replace(day=1)
            edate = data.end_date or date.today()
            res = self.payment_summary(user, sdate, edate, store_id=resolved_store_id)
            title = "Payment Summary Report"
            metadata = {"Period": f"{res['start_date']} to {res['end_date']}", "Store ID": str(resolved_store_id or "All Stores")}
            kpis = [
                {"label": "Grand Total", "value": res["grand_total"]},
                {"label": "Payment Methods", "value": len(res["payment_breakdown"])},
            ]
            headers = ["Payment Method", "Transactions", "Total Amount"]
            for method, vals in res["payment_breakdown"].items():
                rows.append([method, str(vals["transaction_count"]), str(vals["total_amount"])])

        elif rtype == "multi_store_revenue":
            from app.services.multi_store_analytics_service import MultiStoreAnalyticsService
            store_ids_list = getattr(data, "store_ids", None) or ([resolved_store_id] if resolved_store_id else None)
            ms_res = MultiStoreAnalyticsService(self.db).revenue_comparison(
                user=user, start_date=data.start_date, end_date=data.end_date, store_ids=store_ids_list
            )
            res = ms_res
            title = "Multi-Store Revenue Comparison"
            metadata = {"Period": f"{ms_res.start_date} to {ms_res.end_date}"}
            kpis = [
                {"label": "Stores", "value": ms_res.store_count},
                {"label": "Total Orders", "value": ms_res.total_tenant_orders},
                {"label": "Total Net Sales", "value": ms_res.total_tenant_net_sales},
            ]
            headers = ["Store ID", "Store Name", "Orders", "Gross Sales", "Net Sales", "AOV"]
            for s in ms_res.stores:
                rows.append([s.store_id, s.store_name, s.order_count, str(s.gross_sales), str(s.net_sales), str(s.average_order_value)])

        elif rtype == "multi_store_profit":
            from app.services.multi_store_analytics_service import MultiStoreAnalyticsService
            store_ids_list = getattr(data, "store_ids", None) or ([resolved_store_id] if resolved_store_id else None)
            ms_res = MultiStoreAnalyticsService(self.db).profit_comparison(
                user=user, start_date=data.start_date, end_date=data.end_date, store_ids=store_ids_list
            )
            res = ms_res
            title = "Multi-Store Profit Comparison"
            metadata = {"Period": f"{ms_res.start_date} to {ms_res.end_date}"}
            kpis = [
                {"label": "Stores", "value": ms_res.store_count},
                {"label": "Tenant Net Revenue", "value": ms_res.total_tenant_net_revenue},
                {"label": "Tenant Gross Profit", "value": ms_res.total_tenant_gross_profit},
                {"label": "Tenant Net Profit", "value": ms_res.total_tenant_net_profit},
            ]
            headers = ["Store ID", "Store Name", "Net Revenue", "COGS", "Gross Profit", "Expenses", "Net Profit", "Margin %"]
            for s in ms_res.stores:
                rows.append([
                    s.store_id,
                    s.store_name,
                    str(s.net_revenue),
                    str(s.cogs),
                    str(s.gross_profit),
                    str(s.operating_expenses),
                    str(s.net_profit),
                    f"{s.net_profit_margin_pct}%" if s.net_profit_margin_pct is not None else "N/A",
                ])

        elif rtype == "multi_store_inventory":
            from app.services.multi_store_analytics_service import MultiStoreAnalyticsService
            store_ids_list = getattr(data, "store_ids", None) or ([resolved_store_id] if resolved_store_id else None)
            ms_res = MultiStoreAnalyticsService(self.db).inventory_comparison(
                user=user, store_ids=store_ids_list
            )
            res = ms_res
            title = "Multi-Store Inventory Comparison"
            metadata = {"As of Date": str(ms_res.as_of_date), "Stores Analyzed": ms_res.store_count}
            kpis = [
                {"label": "Stores", "value": ms_res.store_count},
                {"label": "Total Units", "value": ms_res.total_tenant_units},
                {"label": "Cost Valuation", "value": ms_res.total_tenant_cost_valuation},
                {"label": "Retail Valuation", "value": ms_res.total_tenant_retail_valuation},
            ]
            headers = ["Store ID", "Store Name", "Total Products", "Total Units", "Cost Valuation", "Retail Valuation", "Low Stock SKUs", "Out of Stock"]
            for s in ms_res.stores:
                rows.append([
                    s.store_id,
                    s.store_name,
                    s.total_products,
                    s.total_units,
                    str(s.cost_valuation),
                    str(s.retail_valuation),
                    s.low_stock_count,
                    s.out_of_stock_count,
                ])

        elif rtype == "multi_store_customer":
            from app.services.multi_store_analytics_service import MultiStoreAnalyticsService
            store_ids_list = getattr(data, "store_ids", None) or ([resolved_store_id] if resolved_store_id else None)
            ms_res = MultiStoreAnalyticsService(self.db).customer_comparison(
                user=user, start_date=data.start_date, end_date=data.end_date, store_ids=store_ids_list
            )
            res = ms_res
            title = "Multi-Store Customer Comparison"
            metadata = {"Period": f"{ms_res.start_date} to {ms_res.end_date}"}
            kpis = [
                {"label": "Stores", "value": ms_res.store_count},
                {"label": "Unique Customers", "value": ms_res.total_tenant_unique_customers},
                {"label": "Total Orders", "value": ms_res.total_tenant_orders},
                {"label": "Total Spend", "value": ms_res.total_tenant_spend},
            ]
            headers = ["Store ID", "Store Name", "Unique Customers", "Guest Orders", "Total Orders", "Total Spend", "Avg Bill Size", "Order Share %"]
            for s in ms_res.stores:
                rows.append([
                    s.store_id,
                    s.store_name,
                    s.unique_customers,
                    s.guest_orders,
                    s.total_orders,
                    str(s.total_spend),
                    str(s.average_bill_size),
                    f"{s.share_of_total_orders_pct}%",
                ])

        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown report_type: {rtype}",
            )

        filename = f"{rtype}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

        # -------------------------------------------------------------
        # REFERENCE-MATCHED PRESENTATION MODEL
        # -------------------------------------------------------------
        from app.services.report_design_builder import ReportDesignBuilder
        presentation = ReportDesignBuilder(self.db).build_presentation(
            rtype=rtype,
            data=data,
            res=res,
            user=user,
            branding=branding,
            raw_headers=headers,
            raw_rows=rows,
        )

        if isinstance(metadata, dict) and "Store" not in metadata:
            metadata["Store"] = presentation.store_info
        metadata.pop("Store ID", None)

        # -------------------------------------------------------------
        # CSV FORMAT (Consistent multi-column schema, no decorative separators, machine-readable numbers)
        # -------------------------------------------------------------
        if fmt == "csv":
            from app.core.export_utils import build_csv_bytes

            csv_headers = list(headers)
            csv_rows = [list(r) for r in rows]

            if rtype == "sales_monthly":
                # Emit separate columns for both summary metrics and top-selling product rows without concatenation
                csv_headers = ["Section", "Rank", "Product Name / Metric", "Quantity Sold", "Value / Revenue"]
                unified_rows: List[List[Any]] = []
                for mr in rows:
                    m_lbl = str(mr[0]) if len(mr) > 0 else ""
                    m_val = mr[1] if len(mr) > 1 else ""
                    if m_lbl == "Month":
                        try:
                            m_val = datetime(int(res["year"]), int(res["month"]), 1).strftime("%B %Y")
                        except Exception:
                            pass
                    unified_rows.append(["Summary", "", m_lbl, "", m_val])
                for rank_i, tp in enumerate(res.get("top_products", []), start=1):
                    unified_rows.append([
                        "Top Selling Products",
                        rank_i,
                        tp.get("product_name", ""),
                        str(tp.get("quantity_sold", 0)),
                        f"{Decimal(str(tp.get('revenue', '0.00'))):.2f}",
                    ])
                csv_rows = unified_rows

            elif rtype in ("sales_daily", "daily_billing", "daily_billing_closure"):
                pm_map = res.get("payment_methods", {}) if rtype == "sales_daily" else {
                    "CASH": res.get("cash_sales", 0),
                    "CARD": res.get("card_sales", 0),
                    "UPI": res.get("upi_sales", 0),
                    "WALLET": res.get("wallet_sales", 0),
                }
                pm_cnts = res.get("payment_method_counts", {})
                pm_total = sum((Decimal(str(v or 0)) for v in pm_map.values()), Decimal("0.00"))
                csv_headers = ["Section", "Metric / Payment Method", "Transaction Count", "Amount / Value", "Percentage Share"]
                unified_rows = []
                for mr in rows:
                    m_lbl = str(mr[0]) if len(mr) > 0 else ""
                    m_val = mr[1] if len(mr) > 1 else ""
                    unified_rows.append(["Summary", m_lbl, "", m_val, ""])
                for pm_k, pm_v in pm_map.items():
                    dec_v = Decimal(str(pm_v or "0.00"))
                    if rtype != "sales_daily" and dec_v == Decimal("0.00"):
                        continue
                    cnt_v = pm_cnts.get(pm_k, "")
                    share_v = round(float(dec_v / pm_total * Decimal("100")), 2) if pm_total > 0 else 0.0
                    unified_rows.append(["Payment Breakdown", str(pm_k).upper(), cnt_v, f"{dec_v:.2f}", f"{share_v:.2f}"])
                csv_rows = unified_rows

            elif rtype == "gst_sales":
                csv_headers = ["Section", "GST Slab / Metric", "Taxable Amount", "Tax Amount", "Total / Value"]
                unified_rows = []
                for mr in rows:
                    m_lbl = str(mr[0]) if len(mr) > 0 else ""
                    m_val = mr[1] if len(mr) > 1 else ""
                    unified_rows.append(["GST Tax Statement", m_lbl, "", "", m_val])
                for rate_k, vals_d in (res.get("rate_breakdown") or {}).items():
                    t_val = Decimal(str(vals_d.get("taxable_amount", "0.00")))
                    t_tax = Decimal(str(vals_d.get("tax_amount", "0.00")))
                    unified_rows.append(["GST Rate Breakdown", str(rate_k), f"{t_val:.2f}", f"{t_tax:.2f}", f"{(t_val + t_tax):.2f}"])
                csv_rows = unified_rows

            if presentation and getattr(presentation, "period_str", None):
                metadata = {
                    k: v
                    for k, v in metadata.items()
                    if k not in ("Date", "Period", "As of Date", "Year", "Month")
                }
                metadata["Report Period"] = presentation.period_str
            csv_bytes = build_csv_bytes(
                headers=csv_headers,
                rows=csv_rows,
                branding=branding,
                title=title,
                metadata=metadata,
            )
            return Response(
                content=csv_bytes,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": f"attachment; filename={filename}.csv",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        # -------------------------------------------------------------
        # EXCEL FORMAT (Professional Reference-Matched Multi-Sheet Workbook)
        # -------------------------------------------------------------
        elif fmt == "excel":
            return ExcelExportService().create_report_streaming_response(
                sheet_title=title,
                headers=headers,
                rows=rows,
                filename=filename,
                metadata=metadata,
                kpis=kpis,
                branding=branding,
                report_type=rtype,
                presentation=presentation,
            )

        # -------------------------------------------------------------
        # PDF FORMAT (Professional Reference-Matched DocumentRenderer Platypus)
        # -------------------------------------------------------------
        elif fmt == "pdf":
            from app.services.document_renderer_service import DocumentRenderer
            from app.core.pdf_utils import render_pdf_or_preview
            pdf_bytes = DocumentRenderer().render_report_pdf(
                title=title,
                metadata=metadata,
                kpi_summary=kpis,
                headers=headers,
                rows=rows,
                branding=branding,
                report_type=rtype,
                presentation=presentation,
            )
            mode_val = getattr(data, "mode", "download") or "download"
            return render_pdf_or_preview(
                pdf_content=pdf_bytes,
                filename_base=filename,
                mode=mode_val,
            )

        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported format: {fmt}. Supported formats: 'csv', 'excel', 'pdf'",
            )

    # =========================================================================
    # LEGACY SERVICE METHODS (PRESERVED UNCHANGED)
    # =========================================================================

    def gst_report(
        self,
        tenant_id: int,
        start_date: date,
        end_date: date,
        store_id: Optional[int] = None,
    ) -> dict:
        inv_query = (
            self.db.query(Invoice)
            .filter(
                Invoice.tenant_id == tenant_id,
                Invoice.created_at >= datetime.combine(start_date, datetime.min.time()),
                Invoice.created_at <= datetime.combine(end_date, datetime.max.time()),
            )
        )
        if store_id is not None:
            inv_query = inv_query.join(Order, Invoice.order_id == Order.id).filter(
                Order.store_id == store_id
            )
        invoices = inv_query.all()
        return {
            "invoice_count": len(invoices),
            "total_cgst": float(sum((i.cgst_amount for i in invoices), Decimal("0"))),
            "total_sgst": float(sum((i.sgst_amount for i in invoices), Decimal("0"))),
            "total_igst": float(sum((i.igst_amount for i in invoices), Decimal("0"))),
            "total_amount": float(sum((i.total_amount for i in invoices), Decimal("0"))),
            "store_id": store_id,
        }

    def daily_billing_closure(
        self,
        user_or_tenant: Union[User, int],
        target_date: date | None = None,
        store_id: Optional[int] = None,
    ) -> dict:
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        target_date = target_date or date.today()
        start = datetime.combine(target_date, datetime.min.time())
        end = start + timedelta(days=1)

        inv_query = self.db.query(Invoice).filter(
            Invoice.tenant_id == tenant_id,
            Invoice.created_at >= start,
            Invoice.created_at < end,
        )
        if resolved_store_id is not None:
            inv_query = inv_query.outerjoin(Order, Invoice.order_id == Order.id).filter(
                or_(Invoice.store_id == resolved_store_id, Order.store_id == resolved_store_id)
            )
        invoices = inv_query.all()
        gross_sales = sum((Decimal(str(i.subtotal or "0.00")) for i in invoices), Decimal("0.00"))
        tax_amount = sum((Decimal(str(i.tax_amount or "0.00")) for i in invoices), Decimal("0.00"))
        total_sales = sum((Decimal(str(i.total_amount or "0.00")) for i in invoices), Decimal("0.00"))
        discount_total = sum((Decimal(str(i.discount_amount or "0.00")) for i in invoices), Decimal("0.00"))

        pmt_query = (
            self.db.query(Payment)
            .join(Order, Payment.order_id == Order.id)
            .filter(
                Payment.tenant_id == tenant_id,
                Payment.created_at >= start,
                Payment.created_at < end,
                Payment.status == PaymentStatus.COMPLETED.value,
            )
        )
        if resolved_store_id is not None:
            pmt_query = pmt_query.filter(Order.store_id == resolved_store_id)
        payments = pmt_query.all()
        payment_methods: Dict[str, Decimal] = {}
        payment_method_counts: Dict[str, int] = {}
        for p in payments:
            m_key = str(p.payment_method or "OTHER").strip().lower()
            amt = Decimal(str(p.amount or "0.00"))
            payment_methods[m_key] = payment_methods.get(m_key, Decimal("0.00")) + amt
            payment_method_counts[m_key] = payment_method_counts.get(m_key, 0) + 1
        cash_sales = sum(
            (p.amount for p in payments if p.payment_method == "cash"),
            Decimal("0"),
        )
        upi_sales = sum(
            (p.amount for p in payments if p.payment_method in ("upi", "qr")),
            Decimal("0"),
        )
        card_sales = sum(
            (
                p.amount
                for p in payments
                if p.payment_method in ("card", "credit_card", "debit_card")
            ),
            Decimal("0"),
        )
        wallet_sales = sum(
            (p.amount for p in payments if p.payment_method == "wallet"),
            Decimal("0"),
        )

        refund_query = (
            self.db.query(Refund)
            .filter(
                Refund.tenant_id == tenant_id,
                Refund.status == RefundStatus.APPROVED.value,
                Refund.created_at >= start,
                Refund.created_at < end,
            )
        )
        if resolved_store_id is not None:
            refund_query = (
                refund_query.join(Invoice, Refund.invoice_id == Invoice.id)
                .join(Order, Invoice.order_id == Order.id)
                .filter(Order.store_id == resolved_store_id)
            )
        all_approved_refunds = refund_query.all()
        settled_refunds = [
            r
            for r in all_approved_refunds
            if (getattr(r, "refund_status", None) or "completed").strip().lower() == "completed"
        ]
        pending_upi_refunds = [
            r
            for r in all_approved_refunds
            if (r.refund_method or "").strip().lower() == "upi"
            and (getattr(r, "refund_status", None) or "").strip().lower() in ("awaiting_transfer", "initiated")
        ]
        refund_amount = sum((r.refund_amount for r in settled_refunds), Decimal("0"))
        cash_refund_amount = sum(
            (r.refund_amount for r in settled_refunds if (r.refund_method or "").strip().lower() == "cash"),
            Decimal("0"),
        )
        upi_refund_amount = sum(
            (r.refund_amount for r in settled_refunds if (r.refund_method or "").strip().lower() == "upi"),
            Decimal("0"),
        )
        store_credit_issued_amount = sum(
            (r.refund_amount for r in settled_refunds if (r.refund_method or "").strip().lower() == "store_credit"),
            Decimal("0"),
        )
        pending_upi_refund_amount = sum((r.refund_amount for r in pending_upi_refunds), Decimal("0"))
        net_collection = total_sales - refund_amount

        return {
            "date": str(target_date),
            "invoice_count": len(invoices),
            "gross_sales": float(gross_sales),
            "tax_amount": float(tax_amount),
            "total_sales": float(total_sales),
            "cash_sales": float(cash_sales),
            "card_sales": float(card_sales),
            "upi_sales": float(upi_sales),
            "wallet_sales": float(wallet_sales),
            "payment_methods": payment_methods,
            "payment_method_counts": payment_method_counts,
            "discount_amount": float(discount_total),
            "refund_amount": float(refund_amount),
            "cash_refund_amount": float(cash_refund_amount),
            "upi_refund_amount": float(upi_refund_amount),
            "store_credit_issued_amount": float(store_credit_issued_amount),
            "pending_upi_refund_amount": float(pending_upi_refund_amount),
            "net_collection": float(net_collection),
            "store_id": resolved_store_id,
        }

    def payment_summary(
        self,
        user_or_tenant: Union[User, int],
        start_date: date,
        end_date: date,
        store_id: Optional[int] = None,
    ) -> dict:
        self._validate_optional_report_date_range(start_date, end_date, disallow_future=True)
        tenant_id, resolved_store_id = self._resolve_tenant_and_store(
            user_or_tenant, store_id
        )
        pmt_q = (
            self.db.query(
                Payment.payment_method, func.sum(Payment.amount), func.count(Payment.id)
            )
            .join(Order, Payment.order_id == Order.id)
            .filter(
                Payment.tenant_id == tenant_id,
                Payment.status == PaymentStatus.COMPLETED.value,
                Payment.created_at >= datetime.combine(start_date, datetime.min.time()),
                Payment.created_at <= datetime.combine(end_date, datetime.max.time()),
            )
        )
        if resolved_store_id is not None:
            pmt_q = pmt_q.filter(Order.store_id == resolved_store_id)
        payments = pmt_q.group_by(Payment.payment_method).all()
        breakdown = {
            row[0]: {"total_amount": float(row[1]), "transaction_count": row[2]}
            for row in payments
        }
        grand_total = sum((v["total_amount"] for v in breakdown.values()), 0.0)
        return {
            "start_date": str(start_date),
            "end_date": str(end_date),
            "payment_breakdown": breakdown,
            "grand_total": grand_total,
            "store_id": resolved_store_id,
        }

    @staticmethod
    def _resolve_analytics_date_range(
        period: Optional[str] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
    ) -> tuple[Optional[datetime], Optional[datetime]]:
        today = date.today()
        start_dt, end_dt = None, None

        if date_from or date_to:
            if date_from and date_to and date_from > date_to:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="date_from must be before or equal to date_to",
                )
            if date_from:
                start_dt = datetime.combine(date_from, time.min)
            if date_to:
                end_dt = datetime.combine(date_to + timedelta(days=1), time.min)
            return start_dt, end_dt

        if not period:
            return None, None

        p = period.lower()
        if p == "today":
            start_dt = datetime.combine(today, time.min)
            end_dt = datetime.combine(today + timedelta(days=1), time.min)
        elif p == "yesterday":
            y = today - timedelta(days=1)
            start_dt = datetime.combine(y, time.min)
            end_dt = datetime.combine(today, time.min)
        elif p == "this_week":
            start_w = today - timedelta(days=today.weekday())
            start_dt = datetime.combine(start_w, time.min)
            end_dt = datetime.combine(today + timedelta(days=1), time.min)
        elif p == "last_week":
            start_last_w = today - timedelta(days=today.weekday() + 7)
            end_last_w = start_last_w + timedelta(days=7)
            start_dt = datetime.combine(start_last_w, time.min)
            end_dt = datetime.combine(end_last_w, time.min)
        elif p == "this_month":
            start_dt = datetime.combine(today.replace(day=1), time.min)
            end_dt = datetime.combine(today + timedelta(days=1), time.min)
        elif p == "last_month":
            first_of_this = today.replace(day=1)
            last_day_prev = first_of_this - timedelta(days=1)
            start_prev = last_day_prev.replace(day=1)
            start_dt = datetime.combine(start_prev, time.min)
            end_dt = datetime.combine(first_of_this, time.min)
        elif p == "this_year":
            start_dt = datetime.combine(today.replace(month=1, day=1), time.min)
            end_dt = datetime.combine(today + timedelta(days=1), time.min)
        elif p == "last_year":
            start_dt = datetime.combine(today.replace(year=today.year - 1, month=1, day=1), time.min)
            end_dt = datetime.combine(today.replace(year=today.year, month=1, day=1), time.min)

        return start_dt, end_dt

    def product_performance(
        self,
        tenant_id: int,
        limit: int = 10,
        store_id: Optional[int] = None,
        period: Optional[str] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        sort_by: str = "revenue",
        order: str = "desc",
        category_id: Optional[int] = None,
    ) -> list[dict]:
        if store_id is not None:
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if not store:
                raise NotFoundException("Store not found")

        start_dt, end_dt = self._resolve_analytics_date_range(period, date_from, date_to)

        q = (
            self.db.query(
                OrderItem.product_id,
                func.coalesce(Product.name, "Unknown Product").label("product_name"),
                Product.sku.label("sku"),
                Category.name.label("category_name"),
                func.coalesce(Product.cost_price, Decimal("0.00")).label("cost_price"),
                func.coalesce(func.sum(OrderItem.quantity), 0).label("qty"),
                func.coalesce(func.sum(OrderItem.total_amount), Decimal("0.00")).label("revenue"),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .join(Product, Product.id == OrderItem.product_id)
            .outerjoin(Category, Category.id == Product.category_id)
            .filter(
                Order.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
                func.lower(Order.status).notin_(
                    ["draft", "cancelled", "canceled", "void", "deleted"]
                ),
            )
        )
        if store_id is not None:
            q = q.filter(Order.store_id == store_id)

        if category_id is not None:
            q = q.filter(Product.category_id == category_id)

        if start_dt:
            q = q.filter(Order.created_at >= start_dt)
        if end_dt:
            q = q.filter(Order.created_at < end_dt)

        rows = q.group_by(
            OrderItem.product_id,
            Product.name,
            Product.sku,
            Category.name,
            Product.cost_price,
        ).all()

        items = []
        for r in rows:
            qty_sold = Decimal(str(r[5] or 0))
            rev = float(round(r[6], 2))
            cp = float(round(r[4] or Decimal("0.00"), 2))
            cogs = float(round(qty_sold * Decimal(str(cp)), 2))
            profit = float(round(rev - cogs, 2))
            margin = float(round((profit / rev * 100), 2)) if rev > 0 else 0.0

            items.append({
                "product_id": r[0],
                "product_name": r[1],
                "sku": r[2],
                "category_name": r[3],
                "cost_price": cp,
                "quantity_sold": qty_sold,
                "revenue": rev,
                "cogs": cogs,
                "gross_profit": profit,
                "margin_percentage": margin,
            })

        reverse = (order.lower() != "asc")
        if sort_by == "quantity":
            items.sort(key=lambda x: x["quantity_sold"], reverse=reverse)
        elif sort_by == "profit":
            items.sort(key=lambda x: x["gross_profit"], reverse=reverse)
        elif sort_by == "margin":
            items.sort(key=lambda x: x["margin_percentage"], reverse=reverse)
        else:
            items.sort(key=lambda x: x["revenue"], reverse=reverse)

        return items[:limit]

    def customer_analytics(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        period: Optional[str] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
    ) -> dict:
        if store_id is not None:
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if not store:
                raise NotFoundException("Store not found")

        start_dt, end_dt = self._resolve_analytics_date_range(period, date_from, date_to)
        excluded_statuses = ["draft", "cancelled", "canceled", "void", "deleted"]

        total_customers = int(
            self.db.query(func.count(Customer.id))
            .filter(Customer.tenant_id == tenant_id)
            .scalar() or 0
        )

        order_base = self.db.query(Order).filter(
            Order.tenant_id == tenant_id,
            func.lower(Order.status).notin_(excluded_statuses),
        )
        if store_id is not None:
            order_base = order_base.filter(Order.store_id == store_id)
        if start_dt:
            order_base = order_base.filter(Order.created_at >= start_dt)
        if end_dt:
            order_base = order_base.filter(Order.created_at < end_dt)

        orders_stats = (
            order_base.with_entities(
                func.count(Order.id).label("total_orders"),
                func.coalesce(func.sum(Order.total_amount), Decimal("0.00")).label("total_revenue"),
            ).first()
        )
        tot_orders = int(orders_stats.total_orders or 0) if orders_stats else 0
        tot_rev = float(orders_stats.total_revenue or 0.0) if orders_stats else 0.0

        orders_per_cust_sq = (
            order_base.filter(Order.customer_id.isnot(None))
            .with_entities(
                Order.customer_id,
                func.count(Order.id).label("cust_order_count"),
            )
            .group_by(Order.customer_id)
            .subquery()
        )

        cust_counts = (
            self.db.query(
                func.count(orders_per_cust_sq.c.customer_id).label("active_customers"),
                func.coalesce(func.sum(case((orders_per_cust_sq.c.cust_order_count == 1, 1), else_=0)), 0).label("one_time"),
                func.coalesce(func.sum(case((orders_per_cust_sq.c.cust_order_count > 1, 1), else_=0)), 0).label("repeat"),
            ).first()
        )

        active = int(cust_counts.active_customers or 0) if cust_counts else 0
        one_time = int(cust_counts.one_time or 0) if cust_counts else 0
        repeat = int(cust_counts.repeat or 0) if cust_counts else 0

        scoped_total_customers = active if store_id is not None else total_customers
        zero_order = max(0, scoped_total_customers - active)
        repeat_rate = round((repeat / active * 100), 2) if active > 0 else 0.0
        aov = round((tot_rev / tot_orders), 2) if tot_orders > 0 else 0.0

        return {
            "store_id": store_id,
            "total_customers": scoped_total_customers,
            "active_customers": active,
            "repeat_customers": repeat,
            "one_time_customers": one_time,
            "zero_order_customers": zero_order,
            "repeat_rate_percentage": repeat_rate,
            "total_orders": tot_orders,
            "total_revenue": round(tot_rev, 2),
            "average_order_value": aov,
        }

    def dead_stock(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        category_id: Optional[int] = None,
        days: int = 60,
        limit: int = 50,
    ) -> dict:
        if store_id is not None:
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if not store:
                raise NotFoundException("Store not found")

        cutoff_dt = datetime.now() - timedelta(days=days)
        excluded_statuses = ["draft", "cancelled", "canceled", "void", "deleted"]

        inv_q = (
            self.db.query(
                Inventory.product_id,
                func.sum(Inventory.quantity).label("stock_qty"),
            )
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
            )
        )
        if store_id is not None:
            inv_q = inv_q.filter(Inventory.store_id == store_id)
        inv_sq = inv_q.group_by(Inventory.product_id).having(func.sum(Inventory.quantity) > 0).subquery()

        sold_q = (
            self.db.query(
                OrderItem.product_id,
                func.max(Order.created_at).label("last_sold_date"),
                func.sum(
                    case(
                        (Order.created_at >= cutoff_dt, OrderItem.quantity),
                        else_=0,
                    )
                ).label("sold_in_cutoff"),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .filter(
                Order.tenant_id == tenant_id,
                func.lower(Order.status).notin_(excluded_statuses),
            )
        )
        if store_id is not None:
            sold_q = sold_q.filter(Order.store_id == store_id)
        sold_sq = sold_q.group_by(OrderItem.product_id).subquery()

        main_q = (
            self.db.query(
                Product.id,
                Product.name,
                Product.sku,
                Category.name.label("category_name"),
                Product.created_at,
                func.coalesce(Product.cost_price, Decimal("0.00")),
                inv_sq.c.stock_qty,
                sold_sq.c.last_sold_date,
                func.coalesce(sold_sq.c.sold_in_cutoff, 0),
            )
            .join(inv_sq, inv_sq.c.product_id == Product.id)
            .outerjoin(Category, Category.id == Product.category_id)
            .outerjoin(sold_sq, sold_sq.c.product_id == Product.id)
            .filter(Product.tenant_id == tenant_id, Product.is_active == True)
        )

        if category_id is not None:
            main_q = main_q.filter(Product.category_id == category_id)

        rows = main_q.all()
        now = datetime.now()
        dead_items = []
        total_tied_capital = 0.0

        for r in rows:
            prod_id, name, sku, cat_name, p_created_at, cp, stock_qty, last_sold, recent_sold = r
            stock_qty = Decimal(str(stock_qty or 0))
            if stock_qty <= Decimal("0"):
                continue

            if recent_sold is not None and recent_sold > 0:
                continue

            cost_price = float(round(cp or Decimal("0.00"), 2))
            stock_val = float(round(stock_qty * Decimal(str(cost_price)), 2))

            if last_sold:
                days_inactive = max(0, (now - last_sold).days)
            else:
                days_inactive = max(0, (now - (p_created_at or now)).days)

            dead_items.append({
                "product_id": prod_id,
                "product_name": name,
                "sku": sku,
                "category_name": cat_name,
                "current_stock": stock_qty,
                "cost_price": cost_price,
                "stock_value": stock_val,
                "days_inactive": days_inactive,
                "last_sold_date": last_sold,
            })
            total_tied_capital += stock_val

        dead_items.sort(key=lambda x: x["stock_value"], reverse=True)

        return {
            "store_id": store_id,
            "threshold_days": days,
            "total_dead_stock_items": len(dead_items),
            "total_tied_capital": round(total_tied_capital, 2),
            "items": dead_items[:limit],
        }

    def sales_trends(
        self,
        tenant_id: int,
        interval: str = "daily",
        period: Optional[str] = "this_month",
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        if store_id is not None:
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if not store:
                raise NotFoundException("Store not found")

        start_dt, end_dt = self._resolve_analytics_date_range(period, date_from, date_to)
        if not start_dt and not end_dt:
            end_dt = datetime.combine(date.today() + timedelta(days=1), time.min)
            start_dt = end_dt - timedelta(days=30)

        excluded_statuses = ["draft", "cancelled", "canceled", "void", "deleted"]

        orders_q = (
            self.db.query(Order)
            .filter(
                Order.tenant_id == tenant_id,
                func.lower(Order.status).notin_(excluded_statuses),
            )
        )
        if start_dt:
            orders_q = orders_q.filter(Order.created_at >= start_dt)
        if end_dt:
            orders_q = orders_q.filter(Order.created_at < end_dt)
        if store_id is not None:
            orders_q = orders_q.filter(Order.store_id == store_id)

        orders = orders_q.order_by(Order.created_at.asc()).all()

        order_ids = [o.id for o in orders]
        cogs_by_order: dict[int, float] = {}
        if order_ids:
            cogs_rows = (
                self.db.query(
                    OrderItem.order_id,
                    func.sum(OrderItem.quantity * func.coalesce(Product.cost_price, Decimal("0.00")))
                )
                .join(Product, Product.id == OrderItem.product_id)
                .filter(OrderItem.order_id.in_(order_ids))
                .group_by(OrderItem.order_id)
                .all()
            )
            for oid, cogs_val in cogs_rows:
                cogs_by_order[oid] = float(cogs_val or 0.0)

        buckets: dict[str, dict] = {}
        for o in orders:
            dt = o.created_at
            if interval == "hourly":
                key = dt.strftime("%Y-%m-%d %H:00")
            elif interval == "weekly":
                key = dt.strftime("%Y-W%W")
            elif interval == "monthly":
                key = dt.strftime("%Y-%m")
            else:
                key = dt.strftime("%Y-%m-%d")

            if key not in buckets:
                buckets[key] = {
                    "period_label": key,
                    "order_count": 0,
                    "total_revenue": 0.0,
                    "total_cogs": 0.0,
                }
            buckets[key]["order_count"] += 1
            buckets[key]["total_revenue"] += float(o.total_amount or 0.0)
            buckets[key]["total_cogs"] += cogs_by_order.get(o.id, 0.0)

        trends = []
        tot_rev = 0.0
        tot_orders = 0
        for key in sorted(buckets.keys()):
            b = buckets[key]
            rev = round(b["total_revenue"], 2)
            cogs = round(b["total_cogs"], 2)
            profit = round(rev - cogs, 2)
            cnt = b["order_count"]
            aov = round(rev / cnt, 2) if cnt > 0 else 0.0
            tot_rev += rev
            tot_orders += cnt
            trends.append({
                "period_label": key,
                "order_count": cnt,
                "total_revenue": rev,
                "total_cogs": cogs,
                "gross_profit": profit,
                "average_order_value": aov,
            })

        overall_aov = round(tot_rev / tot_orders, 2) if tot_orders > 0 else 0.0

        return {
            "store_id": store_id,
            "interval": interval,
            "total_revenue": round(tot_rev, 2),
            "total_orders": tot_orders,
            "overall_aov": overall_aov,
            "trends": trends,
        }

    def customer_segments(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict:
        if store_id is not None:
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if not store:
                raise NotFoundException("Store not found")

        excluded_statuses = ["draft", "cancelled", "canceled", "void", "deleted"]

        cust_q = self.db.query(Customer).filter(Customer.tenant_id == tenant_id)
        if store_id is not None:
            scoped_subq = self._scoped_customer_ids_subquery(tenant_id, store_id)
            cust_q = cust_q.filter(Customer.id.in_(self.db.query(scoped_subq.c.customer_id)))
        customers = cust_q.all()
        total_customers = len(customers)

        cust_order_q = (
            self.db.query(
                Order.customer_id,
                func.count(Order.id).label("order_count"),
                func.sum(Order.total_amount).label("total_spend"),
                func.max(Order.created_at).label("last_order_at"),
            )
            .filter(
                Order.tenant_id == tenant_id,
                Order.customer_id.isnot(None),
                func.lower(Order.status).notin_(excluded_statuses),
            )
        )
        if store_id is not None:
            cust_order_q = cust_order_q.filter(Order.store_id == store_id)

        stats_rows = cust_order_q.group_by(Order.customer_id).all()
        cust_stats = {
            r[0]: {
                "count": int(r[1]),
                "spend": float(r[2] or 0.0),
                "last_at": r[3],
            }
            for r in stats_rows
        }

        now = datetime.now()
        segment_buckets: dict[str, dict] = {
            "Champions": {"count": 0, "spend": 0.0},
            "Loyal Customers": {"count": 0, "spend": 0.0},
            "Potential Loyalists": {"count": 0, "spend": 0.0},
            "Recent Buyers": {"count": 0, "spend": 0.0},
            "At Risk": {"count": 0, "spend": 0.0},
            "Lost Customers": {"count": 0, "spend": 0.0},
            "Prospects (No Orders)": {"count": 0, "spend": 0.0},
        }

        for c in customers:
            st = cust_stats.get(c.id)
            if not st or st["count"] == 0:
                segment_buckets["Prospects (No Orders)"]["count"] += 1
                continue

            cnt = st["count"]
            spend = st["spend"]
            last_dt = st["last_at"]
            recency_days = (now - last_dt).days if last_dt else 999

            if cnt >= 4 and recency_days <= 30:
                seg = "Champions"
            elif cnt >= 3 and recency_days <= 60:
                seg = "Loyal Customers"
            elif cnt >= 2 and recency_days <= 45:
                seg = "Potential Loyalists"
            elif recency_days <= 30:
                seg = "Recent Buyers"
            elif cnt >= 2 and recency_days > 60 and recency_days <= 120:
                seg = "At Risk"
            elif recency_days > 120:
                seg = "Lost Customers"
            else:
                seg = "At Risk"

            segment_buckets[seg]["count"] += 1
            segment_buckets[seg]["spend"] += spend

        segments_res = []
        for seg_name, data in segment_buckets.items():
            cnt = data["count"]
            tot_sp = round(data["spend"], 2)
            pct = round((cnt / total_customers * 100), 2) if total_customers > 0 else 0.0
            avg_sp = round((tot_sp / cnt), 2) if cnt > 0 else 0.0
            segments_res.append({
                "segment": seg_name,
                "customer_count": cnt,
                "percentage_of_total": pct,
                "total_revenue": tot_sp,
                "average_spend": avg_sp,
            })

        return {
            "store_id": store_id,
            "total_customers": total_customers,
            "segments": segments_res,
        }

    def demand_forecast(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        days_ahead: int = 7,
    ) -> dict:
        if store_id is not None:
            store = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if not store:
                raise NotFoundException("Store not found")

        days_ahead = max(1, min(30, days_ahead))
        excluded_statuses = ["draft", "cancelled", "canceled", "void", "deleted"]
        today = date.today()
        history_start = datetime.combine(today - timedelta(days=60), time.min)
        now_dt = datetime.combine(today + timedelta(days=1), time.min)

        orders_q = (
            self.db.query(
                Order.created_at,
                Order.total_amount,
            )
            .filter(
                Order.tenant_id == tenant_id,
                func.lower(Order.status).notin_(excluded_statuses),
                Order.created_at >= history_start,
                Order.created_at < now_dt,
            )
        )
        if store_id is not None:
            orders_q = orders_q.filter(Order.store_id == store_id)

        orders = orders_q.all()

        daily_sales: dict[date, dict] = {}
        for d in range(60):
            cur_d = today - timedelta(days=d)
            daily_sales[cur_d] = {"revenue": 0.0, "orders": 0}

        for o_created, o_amt in orders:
            d = o_created.date()
            if d in daily_sales:
                daily_sales[d]["revenue"] += float(o_amt or 0.0)
                daily_sales[d]["orders"] += 1

        total_hist_rev = sum(v["revenue"] for v in daily_sales.values())
        total_hist_orders = sum(v["orders"] for v in daily_sales.values())
        num_days = len(daily_sales) or 1

        daily_avg_rev = total_hist_rev / num_days
        daily_avg_orders = total_hist_orders / num_days

        dow_totals: dict[int, dict] = {i: {"revenue": 0.0, "count": 0} for i in range(7)}
        for d, v in daily_sales.items():
            w = d.weekday()
            dow_totals[w]["revenue"] += v["revenue"]
            dow_totals[w]["count"] += 1

        dow_multipliers: dict[int, float] = {}
        for w, data in dow_totals.items():
            if data["count"] > 0 and daily_avg_rev > 0:
                dow_avg = data["revenue"] / data["count"]
                dow_multipliers[w] = max(0.5, min(2.0, dow_avg / daily_avg_rev))
            else:
                dow_multipliers[w] = 1.0

        recent_7_rev = sum(daily_sales.get(today - timedelta(days=i), {}).get("revenue", 0.0) for i in range(7)) / 7.0
        prev_21_rev = sum(daily_sales.get(today - timedelta(days=i), {}).get("revenue", 0.0) for i in range(7, 28)) / 21.0

        if prev_21_rev > 0:
            growth_rate = max(-0.5, min(0.5, (recent_7_rev - prev_21_rev) / prev_21_rev))
        else:
            growth_rate = 0.0

        forecast_list = []
        tot_pred_rev = 0.0
        tot_pred_orders = 0

        for i in range(1, days_ahead + 1):
            future_d = today + timedelta(days=i)
            w = future_d.weekday()
            multiplier = dow_multipliers.get(w, 1.0)

            pred_rev = max(0.0, round(daily_avg_rev * (1.0 + growth_rate) * multiplier, 2))
            pred_orders = max(0, int(round(daily_avg_orders * (1.0 + growth_rate) * multiplier)))

            tot_pred_rev += pred_rev
            tot_pred_orders += pred_orders

            forecast_list.append({
                "date": future_d.strftime("%Y-%m-%d"),
                "predicted_revenue": pred_rev,
                "predicted_orders": pred_orders,
                "confidence_score": 0.85 if total_hist_orders >= 10 else 0.65,
            })

        return {
            "store_id": store_id,
            "days_ahead": days_ahead,
            "historical_days_analyzed": num_days,
            "daily_average_revenue": round(daily_avg_rev, 2),
            "daily_average_orders": round(daily_avg_orders, 2),
            "growth_rate_percentage": round(growth_rate * 100, 2),
            "total_forecasted_revenue": round(tot_pred_rev, 2),
            "total_forecasted_orders": tot_pred_orders,
            "forecast": forecast_list,
        }

    def log_audit(
        self,
        tenant_id: int,
        user_id: int | None,
        action: str,
        resource: str,
        resource_id: int | None = None,
        details: dict | None = None,
    ) -> AuditLog:
        log = AuditLog(
            tenant_id=tenant_id,
            user_id=user_id,
            action=action,
            resource=resource,
            resource_id=resource_id,
            details=details,
        )
        self.db.add(log)
        self.db.commit()
        self.db.refresh(log)
        return log

    def cashier_performance(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> dict:
        from datetime import time, timedelta
        from app.models.pos_shift import POSShift
        from app.models.refund import Refund
        from app.models.user import User

        if start_date and end_date:
            self._validate_date_range(start_date, end_date)

        shift_query = self.db.query(POSShift).filter(POSShift.tenant_id == tenant_id)
        if store_id is not None:
            shift_query = shift_query.filter(POSShift.store_id == store_id)
        if start_date is not None:
            shift_query = shift_query.filter(POSShift.opened_at >= datetime.combine(start_date, time.min))
        if end_date is not None:
            shift_query = shift_query.filter(
                POSShift.opened_at < datetime.combine(end_date + timedelta(days=1), time.min)
            )

        shifts = shift_query.all()
        if not shifts:
            return {
                "store_id": store_id,
                "start_date": str(start_date) if start_date else None,
                "end_date": str(end_date) if end_date else None,
                "items": [],
            }

        shift_to_cashier = {s.id: s.cashier_id for s in shifts}
        shift_ids = list(shift_to_cashier.keys())
        cashier_ids = sorted({s.cashier_id for s in shifts})

        users = self.db.query(User).filter(User.id.in_(cashier_ids)).all()
        user_map = {u.id: u for u in users}

        payments = (
            self.db.query(Payment)
            .filter(
                Payment.tenant_id == tenant_id,
                Payment.shift_id.in_(shift_ids),
                Payment.status == "completed",
            )
            .all()
        )
        refunds = (
            self.db.query(Refund)
            .filter(
                Refund.tenant_id == tenant_id,
                Refund.shift_id.in_(shift_ids),
                Refund.status.in_(["approved", "completed"]),
                func.coalesce(func.lower(Refund.refund_status), "completed") == "completed",
            )
            .all()
        )

        metrics: dict[int, dict] = {}
        for cid in cashier_ids:
            u = user_map.get(cid)
            metrics[cid] = {
                "cashier_id": cid,
                "cashier_name": u.full_name if u else f"Cashier #{cid}",
                "cashier_email": u.email if u else None,
                "shifts_count": 0,
                "open_shifts_count": 0,
                "closed_shifts_count": 0,
                "transactions_count": 0,
                "total_sales": Decimal("0.00"),
                "refunds_count": 0,
                "refunds_amount": Decimal("0.00"),
                "net_sales": Decimal("0.00"),
                "total_cash_variance": Decimal("0.00"),
            }

        for s in shifts:
            row = metrics[s.cashier_id]
            row["shifts_count"] += 1
            if (s.status or "").lower() == "open":
                row["open_shifts_count"] += 1
            else:
                row["closed_shifts_count"] += 1
            if s.cash_variance is not None:
                row["total_cash_variance"] += Decimal(str(s.cash_variance))

        for p in payments:
            cid = shift_to_cashier.get(p.shift_id)
            if cid is not None and cid in metrics:
                metrics[cid]["transactions_count"] += 1
                metrics[cid]["total_sales"] += Decimal(str(p.amount or 0))

        for r in refunds:
            cid = shift_to_cashier.get(r.shift_id)
            if cid is not None and cid in metrics:
                metrics[cid]["refunds_count"] += 1
                metrics[cid]["refunds_amount"] += Decimal(str(r.refund_amount or 0))

        items = []
        for row in metrics.values():
            net = row["total_sales"] - row["refunds_amount"]
            items.append(
                {
                    **row,
                    "total_sales": float(row["total_sales"]),
                    "refunds_amount": float(row["refunds_amount"]),
                    "net_sales": float(net),
                    "total_cash_variance": float(row["total_cash_variance"]),
                }
            )
        items.sort(key=lambda x: x["total_sales"], reverse=True)

        return {
            "store_id": store_id,
            "start_date": str(start_date) if start_date else None,
            "end_date": str(end_date) if end_date else None,
            "items": items,
        }
