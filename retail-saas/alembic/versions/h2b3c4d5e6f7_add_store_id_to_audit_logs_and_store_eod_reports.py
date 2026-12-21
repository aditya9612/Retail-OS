"""add store_id to audit_logs and create store_eod_reports

Revision ID: h2b3c4d5e6f7
Revises: 76659a1678c9
Create Date: 2026-12-16

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "h2b3c4d5e6f7"
down_revision: Union[str, None] = "76659a1678c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "audit_logs" in existing_tables:
        existing_cols = {col["name"] for col in inspector.get_columns("audit_logs")}
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("audit_logs")}
        with op.batch_alter_table("audit_logs") as batch_op:
            if "store_id" not in existing_cols:
                batch_op.add_column(sa.Column("store_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_audit_logs_store_id",
                    "stores",
                    ["store_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
        if "ix_audit_logs_store_id" not in existing_indexes:
            op.create_index("ix_audit_logs_store_id", "audit_logs", ["store_id"])

    if "store_eod_reports" not in existing_tables:
        op.create_table(
            "store_eod_reports",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
            sa.Column("business_date", sa.Date(), nullable=False),
            sa.Column("closed_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("closed_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("closed_shifts_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("cash_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("upi_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("card_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("other_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("refunds_total", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("expenses_total", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("expected_cash", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("counted_cash", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("cash_variance", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("safe_deposit_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("bank_deposit_ref", sa.String(length=100), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("store_id", "business_date", name="uq_store_eod_store_date"),
        )
        op.create_index("ix_store_eod_reports_tenant_id", "store_eod_reports", ["tenant_id"])
        op.create_index("ix_store_eod_reports_store_id", "store_eod_reports", ["store_id"])
        op.create_index("ix_store_eod_reports_business_date", "store_eod_reports", ["business_date"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "store_eod_reports" in existing_tables:
        op.drop_table("store_eod_reports")

    if "audit_logs" in existing_tables:
        existing_cols = {col["name"] for col in inspector.get_columns("audit_logs")}
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("audit_logs")}
        if "ix_audit_logs_store_id" in existing_indexes:
            op.drop_index("ix_audit_logs_store_id", table_name="audit_logs")
        with op.batch_alter_table("audit_logs") as batch_op:
            if "store_id" in existing_cols:
                batch_op.drop_constraint("fk_audit_logs_store_id", type_="foreignkey")
                batch_op.drop_column("store_id")
