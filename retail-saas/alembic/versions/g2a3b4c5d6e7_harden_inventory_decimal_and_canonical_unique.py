"""harden inventory decimal precision and canonical unique sentinel

Revision ID: g2a3b4c5d6e7
Revises: g1a2b3c4d5e6
Create Date: 2026-12-11 16:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "g2a3b4c5d6e7"
down_revision: Union[str, None] = "g1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name
    existing_tables = set(inspector.get_table_names())

    if "inventory" in existing_tables:
        dup_canonical = bind.execute(
            sa.text(
                "SELECT tenant_id, store_id, product_id, COUNT(*) AS cnt "
                "FROM inventory "
                "WHERE batch_id IS NULL "
                "GROUP BY tenant_id, store_id, product_id "
                "HAVING COUNT(*) > 1"
            )
        ).fetchall()
        if dup_canonical:
            raise RuntimeError(
                f"Cannot apply g2a3b4c5d6e7: duplicate canonical inventory rows exist: {dup_canonical[:5]}"
            )

        inv_cols = {c["name"]: c for c in inspector.get_columns("inventory")}
        if not isinstance(inv_cols["quantity"]["type"], sa.Numeric):
            op.alter_column(
                "inventory",
                "quantity",
                existing_type=sa.Integer(),
                type_=sa.Numeric(12, 4),
                nullable=False,
                existing_nullable=False,
                server_default=sa.text("'0.0000'"),
            )

        if dialect == "mysql":
            inv_idxs = {ix["name"] for ix in inspector.get_indexes("inventory")}
            if "canonical_sentinel" not in inv_cols:
                op.execute(
                    sa.text(
                        "ALTER TABLE inventory "
                        "ADD COLUMN canonical_sentinel TINYINT "
                        "GENERATED ALWAYS AS (CASE WHEN batch_id IS NULL THEN 1 ELSE NULL END) VIRTUAL"
                    )
                )
            if "uq_inventory_canonical_sentinel" not in inv_idxs:
                op.create_index(
                    "uq_inventory_canonical_sentinel",
                    "inventory",
                    ["tenant_id", "store_id", "product_id", "canonical_sentinel"],
                    unique=True,
                )

    if "stock_movements" in existing_tables:
        sm_cols = {c["name"]: c for c in inspector.get_columns("stock_movements")}
        for col_name in ("quantity", "previous_stock", "new_stock"):
            if col_name in sm_cols and not isinstance(sm_cols[col_name]["type"], sa.Numeric):
                kw = {}
                if col_name in ("previous_stock", "new_stock"):
                    kw["server_default"] = sa.text("'0.0000'")
                op.alter_column(
                    "stock_movements",
                    col_name,
                    existing_type=sa.Integer(),
                    type_=sa.Numeric(12, 4),
                    nullable=False,
                    existing_nullable=False,
                    **kw,
                )


def _fractional_condition(col_name: str, dialect: str) -> str:
    if dialect == "mysql":
        return f"{col_name} IS NOT NULL AND {col_name} <> TRUNCATE({col_name}, 0)"
    return f"{col_name} IS NOT NULL AND {col_name} <> CAST({col_name} AS INTEGER)"


def _ensure_no_fractional_values(
    bind, table_name: str, col_name: str, dialect: str
) -> None:
    cond = _fractional_condition(col_name, dialect)
    rows = bind.execute(
        sa.text(f"SELECT id, {col_name} FROM {table_name} WHERE {cond} LIMIT 5")
    ).fetchall()
    if rows:
        raise RuntimeError(
            f"Cannot downgrade g2a3b4c5d6e7: fractional values exist in "
            f"{table_name}.{col_name}; INT conversion would truncate/round stock data: {rows}"
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name
    existing_tables = set(inspector.get_table_names())

    inv_cols = (
        {c["name"]: c for c in inspector.get_columns("inventory")}
        if "inventory" in existing_tables
        else {}
    )
    sm_cols = (
        {c["name"]: c for c in inspector.get_columns("stock_movements")}
        if "stock_movements" in existing_tables
        else {}
    )

    # Validate ALL DECIMAL(12,4) columns BEFORE executing any DDL (MySQL DDL auto-commits).
    if "quantity" in inv_cols and isinstance(inv_cols["quantity"]["type"], sa.Numeric):
        _ensure_no_fractional_values(bind, "inventory", "quantity", dialect)
    for col_name in ("quantity", "previous_stock", "new_stock"):
        if col_name in sm_cols and isinstance(sm_cols[col_name]["type"], sa.Numeric):
            _ensure_no_fractional_values(bind, "stock_movements", col_name, dialect)

    if "stock_movements" in existing_tables:
        for col_name in ("new_stock", "previous_stock", "quantity"):
            if col_name in sm_cols and isinstance(sm_cols[col_name]["type"], sa.Numeric):
                kw = {}
                if col_name in ("previous_stock", "new_stock"):
                    kw["server_default"] = sa.text("'0'")
                op.alter_column(
                    "stock_movements",
                    col_name,
                    existing_type=sa.Numeric(12, 4),
                    type_=sa.Integer(),
                    nullable=False,
                    existing_nullable=False,
                    **kw,
                )

    if "inventory" in existing_tables:
        inv_idxs = {ix["name"] for ix in inspector.get_indexes("inventory")}
        if dialect == "mysql":
            if "uq_inventory_canonical_sentinel" in inv_idxs:
                op.drop_index("uq_inventory_canonical_sentinel", table_name="inventory")
            if "canonical_sentinel" in inv_cols:
                op.drop_column("inventory", "canonical_sentinel")
        if "quantity" in inv_cols and isinstance(inv_cols["quantity"]["type"], sa.Numeric):
            op.alter_column(
                "inventory",
                "quantity",
                existing_type=sa.Numeric(12, 4),
                type_=sa.Integer(),
                nullable=False,
                existing_nullable=False,
                server_default=sa.text("'0'"),
            )
