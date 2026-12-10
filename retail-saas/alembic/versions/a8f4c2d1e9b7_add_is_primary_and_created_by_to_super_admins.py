"""Add is_primary and created_by_id to super_admins

Revision ID: a8f4c2d1e9b7
Revises: e6b35abfad00
Create Date: 2026-12-10 11:00:00.000000

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "a8f4c2d1e9b7"
down_revision: Union[str, Sequence[str], None] = "e6b35abfad00"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add is_primary and created_by_id columns to super_admins and backfill primary admin."""
    if context.is_offline_mode():
        op.add_column(
            "super_admins",
            sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
        op.add_column(
            "super_admins",
            sa.Column("created_by_id", sa.Integer(), nullable=True),
        )
        op.create_foreign_key(
            "fk_super_admins_created_by_id",
            "super_admins",
            "super_admins",
            ["created_by_id"],
            ["id"],
            ondelete="SET NULL",
        )
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    if "super_admins" not in inspector.get_table_names():
        return

    cols = {c["name"] for c in inspector.get_columns("super_admins")}
    fks = {fk.get("name") for fk in inspector.get_foreign_keys("super_admins")}

    with op.batch_alter_table("super_admins") as batch_op:
        if "is_primary" not in cols:
            batch_op.add_column(
                sa.Column(
                    "is_primary",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )
            )
        if "created_by_id" not in cols:
            batch_op.add_column(
                sa.Column("created_by_id", sa.Integer(), nullable=True)
            )
        if "fk_super_admins_created_by_id" not in fks:
            batch_op.create_foreign_key(
                "fk_super_admins_created_by_id",
                "super_admins",
                ["created_by_id"],
                ["id"],
                ondelete="SET NULL",
            )

    super_admins_tbl = sa.table(
        "super_admins",
        sa.column("id", sa.Integer),
        sa.column("is_primary", sa.Boolean),
    )
    has_primary = bind.execute(
        sa.select(super_admins_tbl.c.id)
        .where(super_admins_tbl.c.is_primary.is_(True))
        .limit(1)
    ).first()
    if not has_primary:
        first_row = bind.execute(
            sa.select(super_admins_tbl.c.id)
            .order_by(super_admins_tbl.c.id.asc())
            .limit(1)
        ).first()
        if first_row:
            bind.execute(
                sa.update(super_admins_tbl)
                .where(super_admins_tbl.c.id == first_row[0])
                .values(is_primary=True)
            )


def downgrade() -> None:
    """Remove created_by_id and is_primary from super_admins."""
    if context.is_offline_mode():
        op.drop_constraint(
            "fk_super_admins_created_by_id",
            "super_admins",
            type_="foreignkey",
        )
        op.drop_column("super_admins", "created_by_id")
        op.drop_column("super_admins", "is_primary")
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    if "super_admins" not in inspector.get_table_names():
        return

    cols = {c["name"] for c in inspector.get_columns("super_admins")}
    fks = {fk.get("name") for fk in inspector.get_foreign_keys("super_admins")}

    with op.batch_alter_table("super_admins") as batch_op:
        if "fk_super_admins_created_by_id" in fks:
            batch_op.drop_constraint(
                "fk_super_admins_created_by_id",
                type_="foreignkey",
            )
        if "created_by_id" in cols:
            batch_op.drop_column("created_by_id")
        if "is_primary" in cols:
            batch_op.drop_column("is_primary")
