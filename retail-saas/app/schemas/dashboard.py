
from datetime import datetime
from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.schemas._decimal import QuantityDecimal


class StoreSummaryItem(BaseModel):
    store_id: int
    store_name: str
    today_sales: float
    monthly_sales: float
    period_sales: float = 0.0
    orders_count: int
    low_stock_count: int
    is_active: bool = True

    model_config = ConfigDict(from_attributes=True)


class RecentTransaction(BaseModel):
    order_id: int
    order_number: str
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    amount: float
    order_status: Optional[str] = "unknown"
    payment_status: Optional[str] = "pending"
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PaymentSummary(BaseModel):
    collected_amount: float = 0.0
    pending_amount: float = 0.0
    cash: float = 0.0
    upi: float = 0.0
    card: float = 0.0
    other: float = 0.0


class PendingAlerts(BaseModel):
    unpaid_orders: int = 0
    pending_returns: int = 0
    pending_purchase_orders: int = 0


class ManagerOverviewMetrics(BaseModel):
    today_sales: float = 0.0
    daily_target: float = 0.0
    target_achievement_pct: float = 0.0
    open_shifts_count: int = 0
    open_drawer_cash: float = 0.0
    pending_refunds_count: int = 0
    pending_returns_count: int = 0
    pending_transfers_count: int = 0
    low_stock_count: int = 0
    expiring_soon_count: int = 0


class MonthlySales(BaseModel):
    month: str
    sales: float
    target: float = 0.0


class MonthlyRevCost(BaseModel):
    month: str
    revenue: float = 0.0
    cost: float = 0.0
    gross_profit: float = 0.0


class TopProduct(BaseModel):
    product_id: Optional[int] = None
    product_name: Optional[str] = "Unknown Product"
    quantity_sold: QuantityDecimal
    revenue: float


class DashboardResponse(BaseModel):
    mode: str = "all_stores"
    period: str = "this_month"
    store_id: Optional[int] = None
    store_name: Optional[str] = None
    today_sales: float
    monthly_sales: float
    total_customers: int
    total_revenue: float
    low_stock_products: int
    stores_summary: Optional[List[StoreSummaryItem]] = None

    total_sales: float = 0.0
    net_revenue: float = 0.0
    tax_amount: float = 0.0
    refund_amount: float = 0.0
    sales_target: float = 0.0
    sales_achievement_percentage: float = 0.0

    total_cost: float = 0.0
    cost_target: float = 0.0
    cost_achievement_percentage: float = 0.0

    products_sold: int = 0
    products_target: float = 0.0
    products_achievement_percentage: float = 0.0

    gross_profit: float = 0.0
    gross_margin_percentage: float = 0.0

    recent_transactions: List[RecentTransaction] = []

    orders_count: int = 0
    average_order_value: float = 0.0
    sales_growth_percentage: float = 0.0

    operating_expenses: float = 0.0
    net_profit: float = 0.0

    pos_sales: float = 0.0
    online_sales: float = 0.0
    exchange_sales: float = 0.0

    out_of_stock_products: int = 0
    near_expiry_products: int = 0
    total_inventory_value: float = 0.0

    payment_summary: PaymentSummary = Field(default_factory=PaymentSummary)
    pending_alerts: PendingAlerts = Field(default_factory=PendingAlerts)

    sales_overview: List[MonthlySales] = Field(default_factory=list)
    revenue_vs_cost_monthly: List[MonthlyRevCost] = Field(default_factory=list)
    top_products: List[TopProduct] = Field(default_factory=list)
    manager_summary: Optional[ManagerOverviewMetrics] = None

    model_config = ConfigDict(from_attributes=True)


class DashboardOverviewResponse(BaseModel):
    store_id: Optional[int] = None
    period: str
    overview: List[MonthlySales]

    model_config = ConfigDict(from_attributes=True)


class RevenueVsCostResponse(BaseModel):
    store_id: Optional[int] = None
    period: str
    revenue: float
    net_revenue: float = 0.0
    tax_amount: float = 0.0
    refund_amount: float = 0.0
    cost: float
    gross_profit: float = 0.0
    gross_margin_percentage: float = 0.0
    monthly: Optional[List[MonthlyRevCost]] = None

    model_config = ConfigDict(from_attributes=True)


class TopProductsResponse(BaseModel):
    store_id: Optional[int] = None
    period: Optional[str] = None
    top_products: List[TopProduct]


class RecentTransactionsResponse(BaseModel):
    store_id: Optional[int] = None
    transactions: List[RecentTransaction]

    model_config = ConfigDict(from_attributes=True)