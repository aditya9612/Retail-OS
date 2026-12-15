"""widen transaction quantities to decimal

Revision ID: h1a2b3c4d5e6
Revises: g2a3b4c5d6e7
Create Date: 2026-12-15 09:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "h1a2b3c4d5e6"
down_revision: Union[str, None] = "g2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# (table_name, [(column_name, downgrade_type, downgrade_scale, downgrade_nullable, max_abs_downgrade)])
_TABLE_SPECS: tuple[tuple[str, list[tuple[str, sa.types.TypeEngine, int, bool, int | None]]], ...] = (
    ("order_items", [("quantity", sa.Integer(), 0, False, 2147483647)]),
    ("invoice_items", [("quantity", sa.Numeric(10, 2), 2, False, 99999999)]),
    ("store_transfer_items", [("quantity", sa.Numeric(12, 2), 2, False, None)]),
    (
        "purchase_order_items",
        [
            ("quantity", sa.Integer(), 0, False, 2147483647),
            ("received_quantity", sa.Integer(), 0, False, 2147483647),
        ],
    ),
    (
        "grn_items",
        [
            ("ordered_quantity", sa.Integer(), 0, False, 2147483647),
            ("received_quantity", sa.Integer(), 0, False, 2147483647),
            ("accepted_quantity", sa.Integer(), 0, True, 2147483647),
            ("rejected_quantity", sa.Integer(), 0, True, 2147483647),
        ],
    ),
    ("purchase_order_return_items", [("quantity", sa.Integer(), 0, False, 2147483647)]),
    ("order_return_items", [("quantity", sa.Integer(), 0, False, 2147483647)]),
    ("sale_items", [("quantity", sa.Integer(), 0, False, 2147483647)]),
)


def _get_columns_map(inspector: sa.Inspector, table_name: str) -> dict[str, dict]:
    return {col["name"]: col for col in inspector.get_columns(table_name)}


def _ensure_upgrade_range_safe(bind, table_name: str, column_name: str) -> None:
    rows = bind.execute(
        sa.text(
            f"SELECT id, {column_name} FROM {table_name} "
            f"WHERE {column_name} IS NOT NULL AND ABS({column_name}) >= 100000000"
        )
    ).fetchall()
    if rows:
        raise RuntimeError(
            f"Cannot apply migration h1a2b3c4d5e6: {table_name}.{column_name} contains values "
            f"outside Numeric(12, 4) range: {rows[:5]}"
        )


def _ensure_downgrade_safe(
    bind,
    table_name: str,
    column_name: str,
    scale: int,
    max_abs: int | None,
) -> None:
    rows = bind.execute(
        sa.text(
            f"SELECT id, {column_name} FROM {table_name} "
            f"WHERE {column_name} IS NOT NULL AND ROUND({column_name}, {scale}) != {column_name}"
        )
    ).fetchall()
    if rows:
        kind = "fractional quantities" if scale == 0 else f"quantities finer than {scale} decimal places"
        raise RuntimeError(
            f"Cannot downgrade migration h1a2b3c4d5e6: {table_name}.{column_name} contains {kind}: {rows[:5]}"
        )
    if max_abs is not None:
        overflow_rows = bind.execute(
            sa.text(
                f"SELECT id, {column_name} FROM {table_name} "
                f"WHERE {column_name} IS NOT NULL AND ABS({column_name}) > {max_abs}"
            )
        ).fetchall()
        if overflow_rows:
            raise RuntimeError(
                f"Cannot downgrade migration h1a2b3c4d5e6: {table_name}.{column_name} exceeds target range "
                f"{max_abs}: {overflow_rows[:5]}"
            )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name
    existing_tables = set(inspector.get_table_names())

    # Pre-DDL safety checks before altering any table.
    active_ops: list[tuple[str, list[tuple[str, sa.types.TypeEngine, bool]]]] = []
    for table_name, specs in _TABLE_SPECS:
        if table_name not in existing_tables:
            continue
        cols = _get_columns_map(inspector, table_name)
        table_changes: list[tuple[str, sa.types.TypeEngine, bool]] = []
        for col_name, old_type, _scale, nullable, _max_abs in specs:
            if col_name not in cols:
                continue
            _ensure_upgrade_range_safe(bind, table_name, col_name)
            table_changes.append((col_name, old_type, bool(cols[col_name].get("nullable", nullable))))
        if table_changes:
            active_ops.append((table_name, table_changes))

    for table_name, table_changes in active_ops:
        if dialect == "sqlite":
            with op.batch_alter_table(table_name) as batch_op:
                for col_name, old_type, nullable in table_changes:
                    batch_op.alter_column(
                        col_name,
                        existing_type=old_type,
                        type_=sa.Numeric(12, 4),
                        existing_nullable=nullable,
                        nullable=nullable,
                    )
        else:
            for col_name, old_type, nullable in table_changes:
                op.alter_column(
                    table_name,
                    col_name,
                    existing_type=old_type,
                    type_=sa.Numeric(12, 4),
                    existing_nullable=nullable,
                    nullable=nullable,
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name
    existing_tables = set(inspector.get_table_names())

    # Guard ALL target tables/columns BEFORE executing any DDL so partial downgrades never occur.
    active_ops: list[tuple[str, list[tuple[str, sa.types.TypeEngine, bool]]]] = []
    for table_name, specs in _TABLE_SPECS:
        if table_name not in existing_tables:
            continue
        cols = _get_columns_map(inspector, table_name)
        table_changes: list[tuple[str, sa.types.TypeEngine, bool]] = []
        for col_name, target_type, scale, nullable, max_abs in specs:
            if col_name not in cols:
                continue
            _ensure_downgrade_safe(bind, table_name, col_name, scale, max_abs)
            table_changes.append((col_name, target_type, bool(cols[col_name].get("nullable", nullable))))
        if table_changes:
            active_ops.append((table_name, table_changes))

    for table_name, table_changes in reversed(active_ops):
        if dialect == "sqlite":
            with op.batch_alter_table(table_name) as batch_op:
                for col_name, target_type, nullable in table_changes:
                    batch_op.alter_column(
                        col_name,
                        existing_type=sa.Numeric(12, 4),
                        type_=target_type,
                        existing_nullable=nullable,
                        nullable=nullable,
                    )
        else:
            for col_name, target_type, nullable in table_changes:
                op.alter_column(
                    table_name,
                    col_name,
                    existing_type=sa.Numeric(12, 4),
                    type_=target_type,
                    existing_nullable=nullable,
                    nullable=nullable,
                )
