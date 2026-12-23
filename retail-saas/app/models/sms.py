from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin


class SMSSetting(Base, TimestampMixin):
    """Per-tenant / per-store SMS provider configuration and automation toggles."""

    __tablename__ = "sms_settings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", name="uq_sms_settings_tenant_store"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )
    store_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("stores.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    provider: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    auto_send_invoice: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_send_order_confirm: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_send_payment_confirm: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_send_khata_reminder: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_send_delivery: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_send_return: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    sender_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    twilio_account_sid: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    twilio_auth_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    twilio_messaging_service_sid: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    exotel_api_key: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    exotel_api_secret: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    exotel_account_sid: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    exotel_base_url: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    dlt_entity_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_invoice_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_otp_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_general_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_order_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_payment_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_delivery_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_return_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    dlt_khata_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    khata_min_balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        default=Decimal("100.00"),
        nullable=False,
    )

    tenant = relationship("Tenant")
    store = relationship("Store")


class SMSMessage(Base, TimestampMixin):
    __tablename__ = "sms_messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )
    store_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("stores.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    customer_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    invoice_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("invoices.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    order_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    communication_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("customer_communications.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    message_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="invoice",
        server_default="invoice",
        index=True,
    )
    dlt_template_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    recipient_phone: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False, default="mock")
    provider_message_id: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="PENDING",
        index=True,
    )
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    tenant = relationship("Tenant")
    store = relationship("Store")
    customer = relationship("Customer")
    invoice = relationship("Invoice")
    order = relationship("Order")
