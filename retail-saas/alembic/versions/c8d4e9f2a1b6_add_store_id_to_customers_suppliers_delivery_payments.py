"""add store_id to customers, suppliers, delivery configs, and payment configs

Revision ID: c8d4e9f2a1b6
Revises: 72156e1bb530
Create Date: 2026-12-07 16:15:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "c8d4e9f2a1b6"
down_revision = "72156e1bb530"
branch_labels = None
depends_on = None


_TARGET_TABLES = (
    "customers",
    "suppliers",
    "delivery_methods",
    "delivery_zones",
    "delivery_partners",
    "payment_gateways",
    "settlements",
)


def _add_store_id_column(table_name: str) -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if table_name not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns(table_name)}
    indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
    fks = {fk["name"] for fk in inspector.get_foreign_keys(table_name) if fk.get("name")}

    idx_name = f"ix_{table_name}_store_id"
    fk_name = f"fk_{table_name}_store_id"

    with op.batch_alter_table(table_name) as batch_op:
        if "store_id" not in columns:
            batch_op.add_column(sa.Column("store_id", sa.Integer(), nullable=True))
        if idx_name not in indexes:
            batch_op.create_index(idx_name, ["store_id"], unique=False)
        if fk_name not in fks:
            batch_op.create_foreign_key(
                fk_name,
                "stores",
                ["store_id"],
                ["id"],
                ondelete="SET NULL",
            )


def _drop_store_id_column(table_name: str) -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if table_name not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns(table_name)}
    indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
    fks = {fk["name"] for fk in inspector.get_foreign_keys(table_name) if fk.get("name")}

    idx_name = f"ix_{table_name}_store_id"
    fk_name = f"fk_{table_name}_store_id"

    with op.batch_alter_table(table_name) as batch_op:
        if fk_name in fks:
            batch_op.drop_constraint(fk_name, type_="foreignkey")
        if idx_name in indexes:
            batch_op.drop_index(idx_name)
        if "store_id" in columns:
            batch_op.drop_column("store_id")


def upgrade() -> None:
    for table_name in _TARGET_TABLES:
        _add_store_id_column(table_name)


def downgrade() -> None:
    for table_name in reversed(_TARGET_TABLES):
        _drop_store_id_column(table_name)
