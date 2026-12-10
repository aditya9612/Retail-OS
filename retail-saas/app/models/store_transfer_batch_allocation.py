from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import Date, DateTime, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.product_batch import ProductBatch
    from app.models.store_transfer_item import StoreTransferItem


class StoreTransferBatchAllocation(Base):
    __tablename__ = "store_transfer_batch_allocations"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    transfer_item_id: Mapped[int] = mapped_column(
        ForeignKey("store_transfer_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_batch_id: Mapped[int] = mapped_column(
        ForeignKey("product_batches.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    destination_batch_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    batch_number: Mapped[str] = mapped_column(String(64), nullable=False)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    dispatched_quantity: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    received_quantity: Mapped[Decimal] = mapped_column(
        Numeric(12, 4), default=Decimal("0.0000"), nullable=False
    )
    damaged_quantity: Mapped[Decimal] = mapped_column(
        Numeric(12, 4), default=Decimal("0.0000"), nullable=False
    )
    missing_quantity: Mapped[Decimal] = mapped_column(
        Numeric(12, 4), default=Decimal("0.0000"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )

    transfer_item: Mapped[Optional["StoreTransferItem"]] = relationship(
        "StoreTransferItem", back_populates="batch_allocations"
    )
    source_batch: Mapped[Optional["ProductBatch"]] = relationship(
        "ProductBatch", foreign_keys=[source_batch_id]
    )
    destination_batch: Mapped[Optional["ProductBatch"]] = relationship(
        "ProductBatch", foreign_keys=[destination_batch_id]
    )
