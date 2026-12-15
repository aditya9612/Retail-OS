from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import DateTime, ForeignKey, Numeric
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.product_batch import ProductBatch
    from app.models.sale import SaleItem


class SaleItemBatchAllocation(Base):
    __tablename__ = "sale_item_batch_allocations"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    sale_item_id: Mapped[int] = mapped_column(
        ForeignKey("sale_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("product_batches.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    returned_quantity: Mapped[Decimal] = mapped_column(
        Numeric(12, 4), default=Decimal("0.0000"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )

    sale_item: Mapped[Optional["SaleItem"]] = relationship(
        "SaleItem", back_populates="batch_allocations"
    )
    batch: Mapped[Optional["ProductBatch"]] = relationship("ProductBatch")
