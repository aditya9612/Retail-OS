from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, JSON, Numeric, String, Text, UniqueConstraint, func, case
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.invoice import Invoice
    from app.models.order import Order


class Payment(Base, TimestampMixin):
    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "transaction_id", name="uq_payments_tenant_transaction_id"),
        UniqueConstraint("tenant_id", "gateway_transaction_id", name="uq_payments_tenant_gateway_transaction_id"),
    )

    id: Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True,
    )

    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )

    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id"),
        nullable=False,
        index=True,
    )

    invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("invoices.id"),
        nullable=True,
        index=True,
    )

    shift_id: Mapped[int | None] = mapped_column(
        ForeignKey("pos_shifts.id"),
        nullable=True,
        index=True,
    )

    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id"),
        nullable=True,
        index=True,
    )

    gateway_id: Mapped[int | None] = mapped_column(
        ForeignKey("payment_gateways.id"),
        nullable=True,
        index=True,
    )

    payment_method: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending",
        index=True,
    )

    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    transaction_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        index=True,
    )

    gateway_transaction_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        index=True,
    )

    gateway_response: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
    )

    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

    amount_tendered: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 2),
        nullable=True,
    )

    change_due: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 2),
        nullable=True,
    )

    order: Mapped["Order"] = relationship(
        "Order",
        back_populates="payments",
    )
    invoice: Mapped[Optional["Invoice"]] = relationship(
        "Invoice",
        back_populates="payments",
    )


class PaymentGateway(Base, TimestampMixin):
    __tablename__ = "payment_gateways"

    id: Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True,
    )

    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )

    store_id: Mapped[int | None] = mapped_column(
        ForeignKey("stores.id"),
        nullable=True,
        index=True,
    )

    name: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    provider: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="razorpay",
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
    )

    api_key: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    api_secret: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    webhook_secret: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    config: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
    )

    def __init__(self, **kwargs):
        if "gateway_name" in kwargs and "name" not in kwargs:
            kwargs["name"] = kwargs.pop("gateway_name")
        elif "gateway_name" in kwargs:
            kwargs.pop("gateway_name")

        if "secret_key" in kwargs and "api_secret" not in kwargs:
            kwargs["api_secret"] = kwargs.pop("secret_key")
        elif "secret_key" in kwargs:
            kwargs.pop("secret_key")

        if "status" in kwargs:
            status_val = kwargs.pop("status")
            if "is_active" not in kwargs:
                kwargs["is_active"] = (str(status_val).upper() == "ACTIVE")

        if not kwargs.get("provider"):
            kwargs.pop("provider", None)
            if kwargs.get("name"):
                lowered_name = str(kwargs["name"]).strip().lower()
                for candidate in ("phonepe", "cashfree", "paytm", "bharatpe", "google_pay", "razorpay"):
                    if candidate.replace("_", " ") in lowered_name or candidate in lowered_name:
                        kwargs["provider"] = candidate
                        break

        env_val = kwargs.pop("environment", None)
        cfg = dict(kwargs.get("config") or {}) if isinstance(kwargs.get("config"), dict) else {}
        if env_val is not None:
            cfg["environment"] = str(env_val).strip().upper()

        if "merchant_id" in kwargs:
            m_id = kwargs.pop("merchant_id")
            if "api_key" in kwargs and kwargs["api_key"] != m_id:
                cfg["api_key"] = kwargs.pop("api_key")
            kwargs["api_key"] = m_id

        if cfg:
            kwargs["config"] = cfg

        super().__init__(**kwargs)

    @hybrid_property
    def gateway_name(self) -> str:
        return self.name

    @gateway_name.setter
    def gateway_name(self, val: str) -> None:
        self.name = val

    @gateway_name.expression
    def gateway_name(cls):
        return cls.name

    @hybrid_property
    def secret_key(self) -> str | None:
        return self.api_secret

    @secret_key.setter
    def secret_key(self, val: str | None) -> None:
        self.api_secret = val

    @secret_key.expression
    def secret_key(cls):
        return cls.api_secret

    @hybrid_property
    def merchant_id(self) -> str | None:
        return self.api_key

    @merchant_id.setter
    def merchant_id(self, val: str | None) -> None:
        self.api_key = val

    @merchant_id.expression
    def merchant_id(cls):
        return cls.api_key

    @hybrid_property
    def status(self) -> str:
        return "ACTIVE" if self.is_active else "INACTIVE"

    @status.setter
    def status(self, val: str) -> None:
        self.is_active = (str(val).upper() == "ACTIVE")

    @status.expression
    def status(cls):
        return case((cls.is_active == True, "ACTIVE"), else_="INACTIVE")

    @property
    def environment(self) -> str:
        if isinstance(self.config, dict) and self.config.get("environment"):
            return str(self.config["environment"]).upper()
        return "PRODUCTION"

    @environment.setter
    def environment(self, val: str | None) -> None:
        if val is not None:
            cfg = dict(self.config or {}) if isinstance(self.config, dict) else {}
            cfg["environment"] = str(val).strip().upper()
            self.config = cfg


class PaymentSplit(Base):
    __tablename__ = "payment_splits"

    id: Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True,
    )

    payment_id: Mapped[int] = mapped_column(
        ForeignKey("payments.id"),
        nullable=False,
        index=True,
    )

    payment_method: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(20),
        default="completed",
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        nullable=False,
    )

    payment: Mapped["Payment"] = relationship(
        "Payment",
    )

    def __init__(self, **kwargs):
        if "transaction_id" in kwargs and "payment_id" not in kwargs:
            kwargs["payment_id"] = kwargs.pop("transaction_id")
        if "payment_mode" in kwargs and "payment_method" not in kwargs:
            kwargs["payment_method"] = kwargs.pop("payment_mode")
        kwargs.pop("updated_at", None)
        super().__init__(**kwargs)

    @hybrid_property
    def payment_mode(self) -> str:
        return self.payment_method

    @payment_mode.setter
    def payment_mode(self, val: str) -> None:
        self.payment_method = val

    @payment_mode.expression
    def payment_mode(cls):
        return cls.payment_method

    @hybrid_property
    def transaction_id(self) -> int:
        return self.payment_id

    @transaction_id.setter
    def transaction_id(self, val: int) -> None:
        self.payment_id = val

    @transaction_id.expression
    def transaction_id(cls):
        return cls.payment_id


class Settlement(Base, TimestampMixin):
    __tablename__ = "settlements"

    id: Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True,
    )

    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )

    store_id: Mapped[int | None] = mapped_column(
        ForeignKey("stores.id"),
        nullable=True,
        index=True,
    )

    gateway_id: Mapped[int] = mapped_column(
        ForeignKey("payment_gateways.id"),
        nullable=False,
        index=True,
    )

    settlement_date: Mapped[date] = mapped_column(
        nullable=False,
    )

    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        index=True,
    )

    reference_no: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    settlement_reference: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        index=True,
    )

    charges: Mapped[Decimal | None] = mapped_column(
        Numeric(12, 2),
        nullable=True,
    )

    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
    )

    gateway: Mapped["PaymentGateway"] = relationship(
        "PaymentGateway",
    )


class PaymentWebhookLog(Base, TimestampMixin):
    __tablename__ = "payment_webhook_logs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "event_type", "transaction_id", name="uq_payment_webhook_logs_tenant_event_tx"),
    )

    id: Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True,
    )

    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )

    gateway_name: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        index=True,
    )

    event_type: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    transaction_id: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        index=True,
    )

    payload: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="received",
        index=True,
    )