"""add upi_id and upi_payee_name to stores

Revision ID: e1f6a2b4c9d0
Revises: d9e5f1a3b7c8
Create Date: 2026-12-08 13:15:00.000000
"""

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "e1f6a2b4c9d0"
down_revision = "d9e5f1a3b7c8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.add_column("stores", sa.Column("upi_id", sa.String(length=120), nullable=True))
        op.add_column("stores", sa.Column("upi_payee_name", sa.String(length=150), nullable=True))
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    if "stores" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("stores")}

    with op.batch_alter_table("stores") as batch_op:
        if "upi_id" not in columns:
            batch_op.add_column(sa.Column("upi_id", sa.String(length=120), nullable=True))
        if "upi_payee_name" not in columns:
            batch_op.add_column(sa.Column("upi_payee_name", sa.String(length=150), nullable=True))


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_column("stores", "upi_payee_name")
        op.drop_column("stores", "upi_id")
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    if "stores" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("stores")}

    with op.batch_alter_table("stores") as batch_op:
        if "upi_payee_name" in columns:
            batch_op.drop_column("upi_payee_name")
        if "upi_id" in columns:
            batch_op.drop_column("upi_id")
