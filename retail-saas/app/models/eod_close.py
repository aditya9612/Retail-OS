from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import DateTime, ForeignKey, Index, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.store import Store
    from app.models.user import User


class StoreEODClose(Base, TimestampMixin):
    """End-of-Day closure record per store per calendar date."""

    __tablename__ = "store_eod_closes"
    __table_args__ = (
        Index("ix_store_eod_closes_tenant_store_date", "tenant_id", "store_id", "eod_date", unique=True),
        Index("ix_store_eod_closes_store_status", "store_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"), nullable=False, index=True
    )
    store_id: Mapped[int] = mapped_column(
        ForeignKey("stores.id"), nullable=False, index=True
    )
    eod_date: Mapped[date] = mapped_column(
        nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="open", index=True
    )
    # open = EOD not yet closed for the day; closed = EOD finalized; reopened = re-opened after corrections

    closed_by: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )

    # Cash drawer reconciliation totals for the day (all closed shifts)
    total_cash_sales: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    total_card_sales: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    total_upi_sales: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    total_other_sales: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    total_sales_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    total_transactions: Mapped[int] = mapped_column(
        nullable=False, default=0
    )

    expected_cash: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0.00")
    )
    counted_cash: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(12, 2), nullable=True
    )
    cash_variance: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(12, 2), nullable=True
    )
    variance_status: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True
    )

    open_shifts_count: Mapped[int] = mapped_column(nullable=False, default=0)
    closed_shifts_count: Mapped[int] = mapped_column(nullable=False, default=0)

    pending_refunds_count: Mapped[int] = mapped_column(nullable=False, default=0)
    pending_returns_count: Mapped[int] = mapped_column(nullable=False, default=0)
    pending_transfers_count: Mapped[int] = mapped_column(nullable=False, default=0)

    settlement_reference: Mapped[Optional[str]] = mapped_column(
        String(100), nullable=True
    )
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Relationships
    store: Mapped["Store"] = relationship("Store")
    closer: Mapped[Optional["User"]] = relationship("User", foreign_keys=[closed_by])
