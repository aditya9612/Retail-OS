"""add supplier_id to inventory and stock_movements

Revision ID: a7c9e2f1b3d4
Revises: f1ebe5f23a40
Create Date: 2026-11-30 12:35:00.000000
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "a7c9e2f1b3d4"
down_revision = "f1ebe5f23a40"
branch_labels = None
depends_on = None


def _add_supplier_id_column(table_name: str, fk_name: str, idx_name: str) -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if table_name not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns(table_name)}
    indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
    fks = {fk["name"] for fk in inspector.get_foreign_keys(table_name) if fk.get("name")}

    with op.batch_alter_table(table_name) as batch_op:
        if "supplier_id" not in columns:
            batch_op.add_column(sa.Column("supplier_id", sa.Integer(), nullable=True))
        if idx_name not in indexes:
            batch_op.create_index(idx_name, ["supplier_id"], unique=False)
        if fk_name not in fks:
            batch_op.create_foreign_key(
                fk_name,
                "suppliers",
                ["supplier_id"],
                ["id"],
                ondelete="SET NULL",
            )


def _drop_supplier_id_column(table_name: str, fk_name: str, idx_name: str) -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if table_name not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns(table_name)}
    indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
    fks = {fk["name"] for fk in inspector.get_foreign_keys(table_name) if fk.get("name")}

    with op.batch_alter_table(table_name) as batch_op:
        if fk_name in fks:
            batch_op.drop_constraint(fk_name, type_="foreignkey")
        if idx_name in indexes:
            batch_op.drop_index(idx_name)
        if "supplier_id" in columns:
            batch_op.drop_column("supplier_id")


def upgrade() -> None:
    _add_supplier_id_column("inventory", "fk_inventory_supplier_id", "ix_inventory_supplier_id")
    _add_supplier_id_column("stock_movements", "fk_stock_movements_supplier_id", "ix_stock_movements_supplier_id")


def downgrade() -> None:
    _drop_supplier_id_column("stock_movements", "fk_stock_movements_supplier_id", "ix_stock_movements_supplier_id")
    _drop_supplier_id_column("inventory", "fk_inventory_supplier_id", "ix_inventory_supplier_id")
