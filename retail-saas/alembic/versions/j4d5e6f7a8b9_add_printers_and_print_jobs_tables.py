"""add printers and print_jobs tables

Revision ID: j4d5e6f7a8b9
Revises: i3c4d5e6f7a8
Create Date: 2026-12-18

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "j4d5e6f7a8b9"
down_revision: Union[str, None] = "i3c4d5e6f7a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "printers" not in existing_tables:
        op.create_table(
            "printers",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="SET NULL"), nullable=True),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("connection_type", sa.String(length=20), nullable=False, server_default="usb"),
            sa.Column("usb_vendor_id", sa.String(length=20), nullable=True),
            sa.Column("usb_product_id", sa.String(length=20), nullable=True),
            sa.Column("usb_device_path", sa.String(length=255), nullable=True),
            sa.Column("bluetooth_mac", sa.String(length=20), nullable=True),
            sa.Column("bluetooth_name", sa.String(length=100), nullable=True),
            sa.Column("network_ip", sa.String(length=50), nullable=True),
            sa.Column("network_port", sa.Integer(), nullable=True),
            sa.Column("paper_width_mm", sa.Integer(), nullable=False, server_default="80"),
            sa.Column("chars_per_line", sa.Integer(), nullable=False, server_default="48"),
            sa.Column("supports_barcode", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("supports_qr", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("supports_image", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("auto_cut", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("print_density", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("print_speed", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("last_connected_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("user_id", name="uq_printers_user"),
        )
        op.create_index("ix_printers_user_id", "printers", ["user_id"])
        op.create_index("ix_printers_tenant_id", "printers", ["tenant_id"])
        op.create_index("ix_printers_store_id", "printers", ["store_id"])

    if "print_jobs" not in existing_tables:
        op.create_table(
            "print_jobs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("printer_id", sa.Integer(), sa.ForeignKey("printers.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("document_type", sa.String(length=30), nullable=False),
            sa.Column("document_id", sa.Integer(), nullable=True),
            sa.Column("content_hash", sa.String(length=64), nullable=True),
            sa.Column("copies", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("sent_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_print_jobs_printer_id", "print_jobs", ["printer_id"])
        op.create_index("ix_print_jobs_user_id", "print_jobs", ["user_id"])
        op.create_index("ix_print_jobs_tenant_id", "print_jobs", ["tenant_id"])
        op.create_index("ix_print_jobs_document_type", "print_jobs", ["document_type"])
        op.create_index("ix_print_jobs_document_id", "print_jobs", ["document_id"])
        op.create_index("ix_print_jobs_status", "print_jobs", ["status"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "print_jobs" in existing_tables:
        op.drop_table("print_jobs")
    if "printers" in existing_tables:
        op.drop_table("printers")
