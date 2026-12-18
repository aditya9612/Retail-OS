from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin


class Printer(Base, TimestampMixin):
    """User-configured thermal printer settings (USB/Bluetooth)."""

    __tablename__ = "printers"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_printers_user"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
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

    # Printer identification
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    connection_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="usb"
    )  # "usb", "bluetooth", "network"
    
    # USB connection details
    usb_vendor_id: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    usb_product_id: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    usb_device_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    
    # Bluetooth connection details
    bluetooth_mac: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    bluetooth_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    
    # Network connection details (for future)
    network_ip: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    network_port: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Printer capabilities
    paper_width_mm: Mapped[int] = mapped_column(Integer, nullable=False, default=80)
    chars_per_line: Mapped[int] = mapped_column(Integer, nullable=False, default=48)
    supports_barcode: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    supports_qr: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    supports_image: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    
    # Printing preferences
    auto_cut: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    print_density: Mapped[int] = mapped_column(Integer, nullable=False, default=100)  # 1-100
    print_speed: Mapped[int] = mapped_column(Integer, nullable=False, default=100)    # 1-100
    
    # Status
    is_default: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_connected_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Relationships
    user = relationship("User", back_populates="printers")
    tenant = relationship("Tenant")
    store = relationship("Store")


class PrintJob(Base, TimestampMixin):
    """Print job log for audit trail."""

    __tablename__ = "print_jobs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    printer_id: Mapped[int] = mapped_column(
        ForeignKey("printers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("tenants.id"),
        nullable=False,
        index=True,
    )

    # What was printed
    document_type: Mapped[str] = mapped_column(
        String(30), nullable=False, index=True
    )  # "invoice", "receipt", "kitchen_order", "test"
    document_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    
    # Print details
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    copies: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    
    # Status
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", index=True
    )  # "pending", "sent", "completed", "failed"
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    
    # Timing
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Relationships
    printer = relationship("Printer")
    user = relationship("User")
    tenant = relationship("Tenant")
