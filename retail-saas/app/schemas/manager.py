from datetime import date, datetime, time
from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, BeforeValidator, field_validator, model_validator


# ---------------------------------------------------------------------------
# Shift Management (Manager oversight)
# ---------------------------------------------------------------------------


class ShiftListItem(BaseModel):
    id: int
    cashier_id: int
    cashier_name: str
    register_id: Optional[str] = None
    opened_at: datetime
    closed_at: Optional[datetime] = None
    status: str
    opening_cash_float: Decimal
    closing_cash_counted: Optional[Decimal] = None
    expected_cash: Optional[Decimal] = None
    cash_variance: Optional[Decimal] = None

    model_config = ConfigDict(from_attributes=True)



class ShiftDetailResponse(ShiftListItem):
    total_sales: float = 0.0
    cash_movements: List[dict] = Field(default_factory=list)


class ShiftCloseByManagerRequest(BaseModel):
    closing_cash_counted: Decimal = Field(..., ge=0, description="Physical cash counted in drawer")
    denominations: Optional[dict] = Field(
        default=None, description="Closing cash denominations e.g. {'500': 15, '200': 10}"
    )
    notes: Optional[str] = Field(default=None, max_length=500)

    model_config = ConfigDict(str_strip_whitespace=True)


# ---------------------------------------------------------------------------
# Store Targets
# ---------------------------------------------------------------------------


def _parse_target_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    raise ValueError("Invalid date; expected YYYY-MM-DD")


class StoreTargetRequest(BaseModel):
    target_type: str = Field(
        ..., min_length=1, max_length=30, description="Target type e.g. sales, revenue"
    )
    target_value: Decimal = Field(..., ge=0, description="Target value")
    period: str = Field(
        ..., min_length=1, max_length=20, description="daily, monthly, or yearly"
    )
    start_date: date = Field(..., description="Target start date (YYYY-MM-DD)")
    end_date: date = Field(..., description="Target end date (YYYY-MM-DD)")
    status: str = Field(default="active", min_length=1, max_length=20)

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def coerce_target_dates(cls, v):
        return _parse_target_date(v)

    @model_validator(mode="after")
    def validate_date_range(self) -> "StoreTargetRequest":
        if self.end_date < self.start_date:
            raise ValueError("end_date must be on or after start_date")
        return self

    model_config = ConfigDict(str_strip_whitespace=True)


class StoreTargetResponse(BaseModel):
    id: int
    store_id: int
    store_name: Optional[str] = None
    target_type: str
    target_value: Decimal
    period: str
    start_date: date
    end_date: date
    status: str
    created_at: datetime
    updated_at: datetime

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def coerce_target_response_dates(cls, v):
        return _parse_target_date(v)

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Store Transfer Approval
# ---------------------------------------------------------------------------


class TransferActionRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)

    model_config = ConfigDict(str_strip_whitespace=True)


class TransferApprovalResponse(BaseModel):
    id: int
    transfer_number: str
    source_store_id: int
    destination_store_id: int
    status: str
    approved_by: Optional[int] = None
    approved_by_name: Optional[str] = None
    approved_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    message: str

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Refund Approval
# ---------------------------------------------------------------------------


class RefundActionRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)

    model_config = ConfigDict(str_strip_whitespace=True)


class RefundApprovalResponse(BaseModel):
    id: int
    refund_reference: Optional[str] = None
    invoice_number: Optional[str] = None
    customer_name: Optional[str] = None
    refund_amount: Decimal
    status: str
    approved_by: Optional[int] = None
    approved_by_name: Optional[str] = None
    message: str

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Order Return Approval
# ---------------------------------------------------------------------------


class OrderReturnActionRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)

    model_config = ConfigDict(str_strip_whitespace=True)


class OrderReturnApprovalResponse(BaseModel):
    id: int
    return_number: str
    order_number: Optional[str] = None
    customer_name: Optional[str] = None
    total_amount: Decimal
    refund_amount: Decimal
    status: str
    approved_by: Optional[int] = None
    approved_by_name: Optional[str] = None
    approved_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    message: str

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Cash Variance Report
# ---------------------------------------------------------------------------


class CashVarianceItem(BaseModel):
    shift_id: int
    cashier_id: int
    cashier_name: str
    register_id: Optional[str] = None
    opened_at: datetime
    closed_at: Optional[datetime] = None
    expected_cash: Decimal
    counted_cash: Optional[Decimal] = None
    variance: Optional[Decimal] = None
    variance_status: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class CashVarianceReport(BaseModel):
    store_id: int
    store_name: str
    date: date
    total_expected: Decimal
    total_counted: Decimal
    total_variance: Decimal
    open_shifts_count: int
    closed_shifts_count: int
    variance_shifts_count: int
    items: List[CashVarianceItem]

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Daily Sales Report
# ---------------------------------------------------------------------------


class DailySalesItem(BaseModel):
    sales_date: date
    total_sales: Decimal
    total_transactions: int
    cash_sales: Decimal
    card_sales: Decimal
    upi_sales: Decimal
    other_sales: Decimal
    refund_amount: Decimal
    net_sales: Decimal


class DailySalesReport(BaseModel):
    store_id: int
    store_name: str
    start_date: date
    end_date: date
    total_sales: Decimal
    total_transactions: int
    total_refund_amount: Decimal
    net_sales: Decimal
    items: List[DailySalesItem]

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Manager Profile
# ---------------------------------------------------------------------------

class ManagerStoreProfile(BaseModel):
    id: int
    name: str
    is_active: bool
    code: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class ManagerProfileResponse(BaseModel):
    id: int
    full_name: str
    email: str
    phone: Optional[str] = None
    profile_photo: Optional[str] = None
    store: ManagerStoreProfile

    model_config = ConfigDict(from_attributes=True)