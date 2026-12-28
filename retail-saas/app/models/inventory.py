from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional, TYPE_CHECKING

from sqlalchemy import Date, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.product import Product
    from app.models.store import Store
    from app.models.supplier import Supplier
    from app.models.product_batch import ProductBatch


class Inventory(Base, TimestampMixin):
    __tablename__ = "inventory"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False, index=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("product_batches.id", ondelete="SET NULL"), nullable=True, index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0.0000"), nullable=False)
    min_stock_level: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_stock_level: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reorder_point: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    batch: Mapped[Optional["ProductBatch"]] = relationship(
        "ProductBatch",
        foreign_keys=[batch_id],
        lazy="joined",
    )

    @property
    def low_stock_threshold(self) -> int:
        if self.min_stock_level:
            return int(self.min_stock_level)
        if self.reorder_point:
            return int(self.reorder_point)
        if getattr(self, "product", None) and getattr(self.product, "min_stock_alert", None):
            return int(self.product.min_stock_alert)
        return 5

    @low_stock_threshold.setter
    def low_stock_threshold(self, val: int) -> None:
        self.min_stock_level = val

    @property
    def batch_number(self) -> str | None:
        if getattr(self, "batch", None) and getattr(self.batch, "batch_number", None):
            return self.batch.batch_number
        return getattr(self, "_batch_number", None)

    @batch_number.setter
    def batch_number(self, val: str | None) -> None:
        self._batch_number = val

    @property
    def product_name(self) -> str | None:
        return self.product.name if getattr(self, "product", None) else None

    @property
    def product_sku(self) -> str | None:
        return self.product.sku if getattr(self, "product", None) else None

    @property
    def category_id(self) -> int | None:
        return getattr(self.product, "category_id", None) if getattr(self, "product", None) else None

    @property
    def category_name(self) -> str | None:
        product = getattr(self, "product", None)
        if product is None:
            return None
        category = getattr(product, "category", None)
        return category.name if category is not None else None

    @property
    def store_name(self) -> str | None:
        return self.store.name if getattr(self, "store", None) else None

    @property
    def cost_price(self) -> Decimal | None:
        return getattr(self.product, "cost_price", None) if getattr(self, "product", None) else None

    @property
    def selling_price(self) -> Decimal | None:
        return getattr(self.product, "selling_price", None) if getattr(self, "product", None) else None

    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    product: Mapped["Product"] = relationship(
        "Product",
        back_populates="inventory_items",
    )

    store: Mapped["Store"] = relationship(
        "Store",
        back_populates="inventory_items",
    )

    supplier: Mapped[Optional["Supplier"]] = relationship(
        "Supplier",
        foreign_keys=[supplier_id],
    )

    @property
    def supplier_name(self) -> str | None:
        return self.supplier.name if getattr(self, "supplier", None) else None


class StockMovement(Base, TimestampMixin):
    __tablename__ = "stock_movements"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False, index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), nullable=False, index=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"), nullable=False, index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("product_batches.id", ondelete="SET NULL"), nullable=True, index=True)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), nullable=True, index=True)

    movement_type: Mapped[str] = mapped_column(String(50), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    previous_stock: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0.0000"), nullable=False)
    new_stock: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0.0000"), nullable=False)

    reference_id: Mapped[int | None] = mapped_column(Integer)
    reference_type: Mapped[str | None] = mapped_column(String(50))
    notes: Mapped[str | None] = mapped_column(String(255))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))

    @property
    def reference(self) -> str | None:
        if self.reference_type:
            return self.reference_type
        return str(self.reference_id) if self.reference_id else None

    @reference.setter
    def reference(self, val: Any) -> None:
        if val is not None:
            self.reference_type = str(val)
            try:
                self.reference_id = int(val)
            except (ValueError, TypeError):
                pass

    batch: Mapped[Optional["ProductBatch"]] = relationship(
        "ProductBatch",
        foreign_keys=[batch_id],
        lazy="joined",
    )

    @property
    def batch_number(self) -> str | None:
        if getattr(self, "batch", None) and getattr(self.batch, "batch_number", None):
            return self.batch.batch_number
        return getattr(self, "_batch_number", None)

    @batch_number.setter
    def batch_number(self, val: str | None) -> None:
        self._batch_number = val

    @property
    def expiry_date(self) -> date | None:
        if getattr(self, "batch", None) and getattr(self.batch, "expiry_date", None):
            return self.batch.expiry_date
        return getattr(self, "_expiry_date", None)

    @expiry_date.setter
    def expiry_date(self, val: date | None) -> None:
        self._expiry_date = val

    @property
    def unit_cost(self) -> Decimal | None:
        return getattr(self, "_unit_cost", None)

    @unit_cost.setter
    def unit_cost(self, val: Any) -> None:
        self._unit_cost = Decimal(str(val)) if val is not None else None

    @property
    def from_store_id(self) -> int | None:
        return None

    @from_store_id.setter
    def from_store_id(self, val: Any) -> None:
        pass

    @property
    def to_store_id(self) -> int | None:
        return self.store_id

    @to_store_id.setter
    def to_store_id(self, val: Any) -> None:
        if val:
            self.store_id = val

    store: Mapped["Store"] = relationship(
        "Store",
        foreign_keys=[store_id],
        back_populates="stock_movements",
    )

    product: Mapped["Product"] = relationship("Product")

    supplier: Mapped[Optional["Supplier"]] = relationship(
        "Supplier",
        foreign_keys=[supplier_id],
    )

    @property
    def supplier_name(self) -> str | None:
        return self.supplier.name if getattr(self, "supplier", None) else None


class InventoryIdempotencyRecord(Base, TimestampMixin):
    __tablename__ = "inventory_idempotency_records"
    __table_args__ = (
        UniqueConstraint("tenant_id", "endpoint", "idempotency_key", name="uq_inv_idempotency_tenant_ep_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False, index=True)
    store_id: Mapped[int | None] = mapped_column(ForeignKey("stores.id"), nullable=True, index=True)
    endpoint: Mapped[str] = mapped_column(String(80), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="in_progress")
    response_status_code: Mapped[int] = mapped_column(Integer, nullable=False, default=201)
    response_payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)