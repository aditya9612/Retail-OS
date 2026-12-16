"""add sms_settings table and extend sms_messages

Revision ID: b2c3d4e5f6a1
Revises: a69c892cb3db
Create Date: 2026-12-14

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b2c3d4e5f6a1"
down_revision: Union[str, None] = "a69c892cb3db"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "sms_settings" not in existing_tables:
        op.create_table(
            "sms_settings",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=True),
            sa.Column("provider", sa.String(length=30), nullable=True),
            sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("auto_send_invoice", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("auto_send_order_confirm", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("auto_send_payment_confirm", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("auto_send_khata_reminder", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("sender_id", sa.String(length=50), nullable=True),
            sa.Column("twilio_account_sid", sa.String(length=100), nullable=True),
            sa.Column("twilio_auth_token", sa.Text(), nullable=True),
            sa.Column("twilio_messaging_service_sid", sa.String(length=100), nullable=True),
            sa.Column("exotel_api_key", sa.String(length=150), nullable=True),
            sa.Column("exotel_api_secret", sa.Text(), nullable=True),
            sa.Column("exotel_account_sid", sa.String(length=100), nullable=True),
            sa.Column("exotel_base_url", sa.String(length=255), nullable=True),
            sa.Column("dlt_entity_id", sa.String(length=100), nullable=True),
            sa.Column("dlt_invoice_template_id", sa.String(length=100), nullable=True),
            sa.Column("dlt_otp_template_id", sa.String(length=100), nullable=True),
            sa.Column("dlt_general_template_id", sa.String(length=100), nullable=True),
            sa.Column("khata_min_balance", sa.Numeric(12, 2), nullable=False, server_default="100.00"),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("tenant_id", "store_id", name="uq_sms_settings_tenant_store"),
        )
        op.create_index("ix_sms_settings_tenant_id", "sms_settings", ["tenant_id"])
        op.create_index("ix_sms_settings_store_id", "sms_settings", ["store_id"])

    if "sms_messages" in existing_tables:
        existing_cols = {col["name"] for col in inspector.get_columns("sms_messages")}
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("sms_messages")}

        with op.batch_alter_table("sms_messages") as batch_op:
            if "order_id" not in existing_cols:
                batch_op.add_column(sa.Column("order_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_sms_messages_order_id",
                    "orders",
                    ["order_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
            if "communication_id" not in existing_cols:
                batch_op.add_column(sa.Column("communication_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_sms_messages_communication_id",
                    "customer_communications",
                    ["communication_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
            if "message_type" not in existing_cols:
                batch_op.add_column(
                    sa.Column(
                        "message_type",
                        sa.String(length=50),
                        nullable=False,
                        server_default="invoice",
                    )
                )
            if "dlt_template_id" not in existing_cols:
                batch_op.add_column(sa.Column("dlt_template_id", sa.String(length=100), nullable=True))

        if "ix_sms_messages_order_id" not in existing_indexes:
            op.create_index("ix_sms_messages_order_id", "sms_messages", ["order_id"])
        if "ix_sms_messages_communication_id" not in existing_indexes:
            op.create_index("ix_sms_messages_communication_id", "sms_messages", ["communication_id"])
        if "ix_sms_messages_message_type" not in existing_indexes:
            op.create_index("ix_sms_messages_message_type", "sms_messages", ["message_type"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "sms_messages" in existing_tables:
        existing_cols = {col["name"] for col in inspector.get_columns("sms_messages")}
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("sms_messages")}

        for idx_name in (
            "ix_sms_messages_message_type",
            "ix_sms_messages_communication_id",
            "ix_sms_messages_order_id",
        ):
            if idx_name in existing_indexes:
                op.drop_index(idx_name, table_name="sms_messages")

        with op.batch_alter_table("sms_messages") as batch_op:
            if "dlt_template_id" in existing_cols:
                batch_op.drop_column("dlt_template_id")
            if "message_type" in existing_cols:
                batch_op.drop_column("message_type")
            if "communication_id" in existing_cols:
                batch_op.drop_constraint("fk_sms_messages_communication_id", type_="foreignkey")
                batch_op.drop_column("communication_id")
            if "order_id" in existing_cols:
                batch_op.drop_constraint("fk_sms_messages_order_id", type_="foreignkey")
                batch_op.drop_column("order_id")

    if "sms_settings" in existing_tables:
        op.drop_table("sms_settings")
