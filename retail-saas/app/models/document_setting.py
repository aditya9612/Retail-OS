from datetime import datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.tenant import Tenant
    from app.models.store import Store

class DocumentSetting(Base, TimestampMixin):
    """Document branding overrides scoped to a tenant (global) or a specific store.

    The table holds only values that need to be configurable per document.  All other
    branding values fall back to the Tenant or Store models (e.g. name, address, phone).
    """

    __tablename__ = "document_settings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", name="uq_document_setting_tenant_store"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), nullable=False, index=True)
    store_id: Mapped[Optional[int]] = mapped_column(ForeignKey("stores.id"), nullable=True, index=True)

    # Optional overrides – if NULL the renderer will fall back to Tenant/Store fields
    business_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    country: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    state: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    city: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    pincode: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(25), nullable=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    website: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    gstin: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    pan_number: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    cin_number: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    fssai_license: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    currency: Mapped[Optional[str]] = mapped_column(String(10), default="INR", nullable=True)
    currency_symbol: Mapped[Optional[str]] = mapped_column(String(10), default="₹", nullable=True)
    timezone: Mapped[Optional[str]] = mapped_column(String(64), default="Asia/Kolkata", nullable=True)
    date_format: Mapped[Optional[str]] = mapped_column(String(30), default="DD/MM/YYYY", nullable=True)
    time_format: Mapped[Optional[str]] = mapped_column(String(10), default="12h", nullable=True)
    bank_account_details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    footer_text: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    terms_and_conditions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    invoice_prefix: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    bill_prefix: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    padding_length: Mapped[int] = mapped_column(Integer, default=6, nullable=False)
    invoice_start_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    sequence_reset_frequency: Mapped[Optional[str]] = mapped_column(String(20), default="yearly", nullable=True)
    document_template: Mapped[Optional[str]] = mapped_column(String(30), default="modern", nullable=True)
    primary_color: Mapped[Optional[str]] = mapped_column(String(20), default="#1E3A8A", nullable=True)
    secondary_color: Mapped[Optional[str]] = mapped_column(String(20), default="#059669", nullable=True)

    # Display flags – default to True where sensible, but can be overridden
    show_gstin: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    show_qr: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    show_signature: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    show_payment_details: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    show_footer: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    show_company_stamp: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    show_page_number: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    show_powered_by: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    show_cashier_name: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Footer & signature customization
    footer_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    footer_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    signature_label: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    signatory_name: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)

    # Logo, signature & stamp are stored as paths relative to the static/uploads directory
    logo_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    signature_image_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    company_stamp_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    # Relationships – only for convenience
    tenant: Mapped["Tenant"] = relationship("Tenant", backref="document_settings")
    store: Mapped[Optional["Store"]] = relationship("Store", backref="document_settings")

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
