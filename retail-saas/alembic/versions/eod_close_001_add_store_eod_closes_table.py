"""Add store_eod_closes table for End-of-Day closing workflow.

Revision ID: eod_close_001
Revises: j4d5e6f7a8b9
Create Date: 2026-12-20
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "eod_close_001"
down_revision: Union[str, None] = "j4d5e6f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "store_eod_closes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("store_id", sa.Integer(), nullable=False),
        sa.Column("eod_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="open"),
        sa.Column("closed_by", sa.Integer(), nullable=True),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("total_cash_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        sa.Column("total_card_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        sa.Column("total_upi_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        sa.Column("total_other_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        sa.Column("total_sales_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        sa.Column("total_transactions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expected_cash", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        sa.Column("counted_cash", sa.Numeric(12, 2), nullable=True),
        sa.Column("cash_variance", sa.Numeric(12, 2), nullable=True),
        sa.Column("variance_status", sa.String(length=20), nullable=True),
        sa.Column("open_shifts_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("closed_shifts_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pending_refunds_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pending_returns_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pending_transfers_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("settlement_reference", sa.String(length=100), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["closed_by"], ["users.id"], ),
        sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_store_eod_closes_tenant_store_date"),
        "store_eod_closes",
        ["tenant_id", "store_id", "eod_date"],
        unique=True,
    )
    op.create_index(
        op.f("ix_store_eod_closes_store_status"),
        "store_eod_closes",
        ["store_id", "status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_store_eod_closes_eod_date"),
        "store_eod_closes",
        ["eod_date"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_store_eod_closes_eod_date"), table_name="store_eod_closes")
    op.drop_index(op.f("ix_store_eod_closes_store_status"), table_name="store_eod_closes")
    op.drop_index(op.f("ix_store_eod_closes_tenant_store_date"), table_name="store_eod_closes")
    op.drop_table("store_eod_closes")
