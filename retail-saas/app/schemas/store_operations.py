from datetime import date, datetime
from decimal import Decimal
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Supervisor PIN
# ---------------------------------------------------------------------------


class SupervisorPINSetRequest(BaseModel):
    """Set or reset a supervisor's 4-6 digit PIN."""
    supervisor_user_id: int = Field(..., gt=0, description="User ID of the supervisor whose PIN is being set")
    pin: str = Field(..., min_length=4, max_length=6, description="4 to 6 digit numeric PIN")

    @field_validator("pin")
    @classmethod
    def validate_pin_numeric(cls, v: str) -> str:
        s = v.strip()
        if not s.isdigit():
            raise ValueError("PIN must be numeric digits only")
        return s


class SupervisorPINVerifyRequest(BaseModel):
    """Verify a supervisor PIN against a given supervisor user."""
    supervisor_user_id: int = Field(..., gt=0, description="User ID of the supervisor to authenticate")
    pin: str = Field(..., min_length=4, max_length=6, description="PIN to verify")
    store_id: Optional[int] = Field(default=None, gt=0, description="Optional store ID context")

    @field_validator("pin")
    @classmethod
    def validate_pin_numeric(cls, v: str) -> str:
        s = v.strip()
        if not s.isdigit():
            raise ValueError("PIN must be numeric digits only")
        return s


class SupervisorPINVerifyResponse(BaseModel):
    valid: bool
    supervisor_user_id: int
    supervisor_name: str
    store_id: Optional[int] = None
    message: str


# ---------------------------------------------------------------------------
# Pending monitoring (refunds / returns / transfers)
# ---------------------------------------------------------------------------


class PendingRefundItem(BaseModel):
    id: int
    refund_reference: Optional[str] = None
    invoice_number: Optional[str] = None
    order_number: Optional[str] = None
    customer_name: Optional[str] = None
    amount: float
    status: str
    refund_method: Optional[str] = None
    initiated_at: Optional[datetime] = None
    store_id: int
    store_name: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class PendingReturnItem(BaseModel):
    id: int
    return_number: Optional[str] = None
    order_number: Optional[str] = None
    customer_name: Optional[str] = None
    total_amount: float
    refund_amount: float
    status: str
    reason: Optional[str] = None
    created_at: datetime
    store_id: int
    store_name: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class PendingTransferItem(BaseModel):
    id: int
    transfer_number: str
    source_store_name: Optional[str] = None
    destination_store_name: Optional[str] = None
    status: str
    total_items: int
    total_quantity: float
    created_at: datetime
    store_id: int

    model_config = ConfigDict(from_attributes=True)


class PendingMonitoringResponse(BaseModel):
    store_id: int
    store_name: str
    pending_refunds: List[PendingRefundItem]
    pending_returns: List[PendingReturnItem]
    pending_transfers: List[PendingTransferItem]
    totals: dict

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Cash closing / reconciliation
# ---------------------------------------------------------------------------


class CashClosingRequest(BaseModel):
    closing_cash_counted: Decimal = Field(..., ge=0, description="Physical cash counted in drawer")
    denominations: Optional[Dict[str, int]] = Field(
        default=None, description="Closing cash denominations count e.g. {'500': 15, '200': 10}"
    )
    notes: Optional[str] = Field(default=None, max_length=500)

    @field_validator("closing_cash_counted", mode="before")
    @classmethod
    def validate_closing_cash(cls, v):
        try:
            val = Decimal(str(v))
        except Exception:
            raise ValueError("closing_cash_counted must be a valid number")
        if val < Decimal("0.00"):
            raise ValueError("closing_cash_counted must be greater than or equal to 0")
        return val


class ShiftClosingSummary(BaseModel):
    shift_id: int
    cashier_id: int
    cashier_name: str
    register_id: Optional[str] = None
    opened_at: datetime
    closed_at: Optional[datetime] = None
    status: str
    opening_cash_float: Decimal
    cash_sales: Decimal
    cash_additions: Decimal
    cash_drops: Decimal
    cash_payouts: Decimal
    cash_refunds: Decimal
    expected_cash: Decimal
    closing_cash_counted: Optional[Decimal] = None
    cash_variance: Optional[Decimal] = None
    variance_status: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class CashClosingResponse(BaseModel):
    store_id: int
    store_name: str
    eod_date: date
    open_shifts: List[ShiftClosingSummary]
    closed_shifts: List[ShiftClosingSummary]
    expected_cash: Decimal
    counted_cash: Optional[Decimal] = None
    cash_variance: Optional[Decimal] = None
    variance_status: Optional[str] = None
    total_cash_sales: Decimal
    total_card_sales: Decimal
    total_upi_sales: Decimal
    total_other_sales: Decimal
    expenses_total: Decimal = Decimal("0.00")
    total_sales_amount: Decimal
    total_transactions: int
    payment_method_breakdown: Dict[str, float]

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# EOD close
# ---------------------------------------------------------------------------


class EODCloseRequest(BaseModel):
    eod_date: Optional[date] = Field(default=None, description="Date to close (YYYY-MM-DD). Defaults to today if omitted.")
    store_id: Optional[int] = Field(default=None, gt=0, description="Optional target store ID (defaults to user's assigned store)")
    closing_cash_counted: Decimal = Field(..., ge=0, description="Physical cash counted across all shifts")
    denominations: Optional[Dict[str, int]] = Field(
        default=None, description="Closing cash denominations count e.g. {'500': 10, '100': 5}"
    )
    supervisor_user_id: int = Field(..., gt=0, description="Supervisor user ID authorizing the EOD close")
    supervisor_pin: str = Field(..., min_length=4, max_length=6, description="Supervisor PIN for authorization")
    safe_deposit_amount: Decimal = Field(default=Decimal("0.00"), ge=0, description="Cash moved to safe / bank deposit")
    bank_deposit_ref: Optional[str] = Field(default=None, max_length=100, description="Optional bank deposit reference")
    require_zero_pending: bool = Field(
        default=False,
        description="When true, blocks EOD closing if any pending refunds, returns, or store transfers exist",
    )
    notes: Optional[str] = Field(default=None, max_length=500)

    @field_validator("closing_cash_counted", mode="before")
    @classmethod
    def validate_closing_cash(cls, v):
        try:
            val = Decimal(str(v))
        except Exception:
            raise ValueError("closing_cash_counted must be a valid number")
        if val < Decimal("0.00"):
            raise ValueError("closing_cash_counted must be greater than or equal to 0")
        return val

    @field_validator("denominations")
    @classmethod
    def validate_denominations(cls, v: Optional[Dict[str, int]]) -> Optional[Dict[str, int]]:
        if v is None:
            return None
        for denom_key, count in v.items():
            try:
                denom_val = Decimal(str(denom_key))
            except Exception:
                raise ValueError(f"Invalid currency denomination key: {denom_key}")
            if denom_val <= Decimal("0"):
                raise ValueError(f"Denomination key must be positive: {denom_key}")
            if count < 0:
                raise ValueError(f"Denomination count cannot be negative for {denom_key}")
        return v

    @model_validator(mode="after")
    def validate_denominations_total(self):
        if self.denominations:
            denom_total = sum(
                (Decimal(str(k)) * Decimal(int(cnt)) for k, cnt in self.denominations.items()),
                Decimal("0.00"),
            )
            if abs(denom_total - Decimal(str(self.closing_cash_counted))) > Decimal("0.01"):
                raise ValueError(
                    f"Denominations total ({denom_total:.2f}) does not match closing_cash_counted ({self.closing_cash_counted:.2f})"
                )
        return self

    @field_validator("supervisor_pin")
    @classmethod
    def validate_pin_numeric(cls, v: str) -> str:
        s = v.strip()
        if not s.isdigit():
            raise ValueError("PIN must be numeric digits only")
        return s


class EODCloseResponse(BaseModel):
    eod_date: date
    store_id: int
    store_name: str
    status: str
    closed_by: int
    closed_by_name: str
    closed_at: datetime
    expected_cash: Decimal
    counted_cash: Decimal
    cash_variance: Decimal
    variance_status: str
    total_cash_sales: Decimal
    total_card_sales: Decimal
    total_upi_sales: Decimal
    total_other_sales: Decimal
    expenses_total: Decimal = Decimal("0.00")
    total_sales_amount: Decimal
    total_transactions: int
    open_shifts_count: int
    closed_shifts_count: int
    pending_refunds_count: int
    pending_returns_count: int
    pending_transfers_count: int
    settlement_reference: Optional[str] = None
    warnings: List[str] = []
    notes: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class EODStatusResponse(BaseModel):
    store_id: int
    store_name: str
    eod_date: date
    status: str
    closed: bool
    closed_by: Optional[int] = None
    closed_by_name: Optional[str] = None
    closed_at: Optional[datetime] = None
    expected_cash: Decimal
    counted_cash: Optional[Decimal] = None
    cash_variance: Optional[Decimal] = None
    variance_status: Optional[str] = None
    total_sales_amount: Decimal
    total_transactions: int
    open_shifts_count: int
    closed_shifts_count: int
    pending_refunds_count: int
    pending_returns_count: int
    pending_transfers_count: int
    settlement_reference: Optional[str] = None
    warnings: List[str] = []
    can_close: bool
    can_reopen: bool

    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# EOD report & history
# ---------------------------------------------------------------------------


class EODHistoryItem(BaseModel):
    id: int
    store_id: int
    store_name: Optional[str] = None
    eod_date: date
    status: str
    closed_by: Optional[int] = None
    closed_by_name: Optional[str] = None
    closed_at: Optional[datetime] = None
    expected_cash: Decimal
    counted_cash: Optional[Decimal] = None
    cash_variance: Optional[Decimal] = None
    variance_status: Optional[str] = None
    total_sales_amount: Decimal
    total_transactions: int
    open_shifts_count: int
    closed_shifts_count: int
    pending_refunds_count: int
    pending_returns_count: int
    pending_transfers_count: int
    settlement_reference: Optional[str] = None
    notes: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class EODHistoryResponse(BaseModel):
    items: List[EODHistoryItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class EODReportResponse(BaseModel):
    store_id: int
    store_name: str
    eod_date: date
    status: str
    generated_at: datetime
    generated_by: int
    generated_by_name: str
    cash_closing: CashClosingResponse
    pending_monitoring: PendingMonitoringResponse
    variance_status: Optional[str] = None
    cash_variance: Optional[Decimal] = None
    notes: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class EODReopenRequest(BaseModel):
    eod_date: date = Field(..., description="EOD date to reopen (YYYY-MM-DD)")
    store_id: Optional[int] = Field(default=None, gt=0, description="Optional target store ID (defaults to user's assigned store)")
    supervisor_user_id: int = Field(..., gt=0, description="Supervisor user ID authorizing the reopen")
    supervisor_pin: str = Field(..., min_length=4, max_length=6, description="Supervisor PIN for authorization")
    reason: str = Field(..., min_length=3, max_length=500, description="Reason for reopening EOD")

    @field_validator("supervisor_pin")
    @classmethod
    def validate_pin_numeric(cls, v: str) -> str:
        s = v.strip()
        if not s.isdigit():
            raise ValueError("PIN must be numeric digits only")
        return s


class EODReopenResponse(BaseModel):
    eod_date: date
    store_id: int
    status: str
    reopened_by: int
    reopened_by_name: str
    reopened_at: datetime
    reason: str
    message: str

    model_config = ConfigDict(from_attributes=True)
