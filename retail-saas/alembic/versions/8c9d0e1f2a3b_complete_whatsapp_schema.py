"""complete whatsapp schema

Revision ID: 8c9d0e1f2a3b
Revises: 72156e1bb530
Create Date: 2026-12-08 15:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "8c9d0e1f2a3b"
down_revision: Union[str, None] = "72156e1bb530"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    if "whatsapp_settings" in inspector.get_table_names():
        columns = {column["name"] for column in inspector.get_columns("whatsapp_settings")}
        additions = [
            ("ai_ordering_enabled", sa.Boolean(), sa.text("1")),
            ("ai_ocr_grocery_enabled", sa.Boolean(), sa.text("1")),
            ("ai_khata_reminders_enabled", sa.Boolean(), sa.text("1")),
            ("khata_min_balance", sa.Numeric(12, 2), sa.text("100.00")),
            ("upi_vpa", sa.String(100), None),
            ("upi_payee_name", sa.String(100), None),
            ("ai_welcome_message", sa.Text(), None),
        ]
        for name, column_type, server_default in additions:
            if name not in columns:
                op.add_column(
                    "whatsapp_settings",
                    sa.Column(name, column_type, nullable=True, server_default=server_default),
                )

    if "khata_followups" not in inspector.get_table_names():
        op.create_table(
            "khata_followups",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id"), nullable=True),
            sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id"), nullable=False),
            sa.Column("outstanding_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("reminder_sent_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("reminder_message", sa.Text(), nullable=True),
            sa.Column("customer_reply", sa.Text(), nullable=True),
            sa.Column("detected_intent", sa.String(50), nullable=True),
            sa.Column("promised_date", sa.Date(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="reminder_sent"),
            sa.Column("meta_message_id", sa.String(100), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_khata_followups_tenant_id", "khata_followups", ["tenant_id"])
        op.create_index("ix_khata_followups_store_id", "khata_followups", ["store_id"])
        op.create_index("ix_khata_followups_customer_id", "khata_followups", ["customer_id"])
        op.create_index("ix_khata_followups_status", "khata_followups", ["status"])
        op.create_index("ix_khata_followups_meta_message_id", "khata_followups", ["meta_message_id"])


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if "khata_followups" in inspector.get_table_names():
        op.drop_table("khata_followups")
