"""add store_id, slug, display_order, and image_url to categories

Revision ID: d9e5f1a3b7c8
Revises: c8d4e9f2a1b6
Create Date: 2026-12-08 10:20:00.000000
"""

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "d9e5f1a3b7c8"
down_revision = "c8d4e9f2a1b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.add_column("categories", sa.Column("store_id", sa.Integer(), nullable=True))
        op.add_column("categories", sa.Column("slug", sa.String(length=255), nullable=True))
        op.add_column(
            "categories",
            sa.Column("display_order", sa.Integer(), nullable=False, server_default="0"),
        )
        op.add_column("categories", sa.Column("image_url", sa.String(length=500), nullable=True))
        op.create_index("ix_categories_store_id", "categories", ["store_id"], unique=False)
        op.create_index("ix_categories_slug", "categories", ["slug"], unique=False)
        op.create_foreign_key(
            "fk_categories_store_id",
            "categories",
            "stores",
            ["store_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.execute(sa.text("UPDATE categories SET display_order = 0 WHERE display_order IS NULL"))
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    if "categories" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("categories")}
    indexes = {idx["name"] for idx in inspector.get_indexes("categories")}
    fks = {fk["name"] for fk in inspector.get_foreign_keys("categories") if fk.get("name")}

    with op.batch_alter_table("categories") as batch_op:
        if "store_id" not in columns:
            batch_op.add_column(sa.Column("store_id", sa.Integer(), nullable=True))
        if "slug" not in columns:
            batch_op.add_column(sa.Column("slug", sa.String(length=255), nullable=True))
        if "display_order" not in columns:
            batch_op.add_column(
                sa.Column("display_order", sa.Integer(), nullable=False, server_default="0")
            )
        if "image_url" not in columns:
            batch_op.add_column(sa.Column("image_url", sa.String(length=500), nullable=True))

        if "ix_categories_store_id" not in indexes:
            batch_op.create_index("ix_categories_store_id", ["store_id"], unique=False)
        if "ix_categories_slug" not in indexes:
            batch_op.create_index("ix_categories_slug", ["slug"], unique=False)
        if "fk_categories_store_id" not in fks:
            batch_op.create_foreign_key(
                "fk_categories_store_id",
                "stores",
                ["store_id"],
                ["id"],
                ondelete="SET NULL",
            )

    op.execute(sa.text("UPDATE categories SET display_order = 0 WHERE display_order IS NULL"))


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_constraint("fk_categories_store_id", "categories", type_="foreignkey")
        op.drop_index("ix_categories_slug", table_name="categories")
        op.drop_index("ix_categories_store_id", table_name="categories")
        op.drop_column("categories", "image_url")
        op.drop_column("categories", "display_order")
        op.drop_column("categories", "slug")
        op.drop_column("categories", "store_id")
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    if "categories" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("categories")}
    indexes = {idx["name"] for idx in inspector.get_indexes("categories")}
    fks = {fk["name"] for fk in inspector.get_foreign_keys("categories") if fk.get("name")}

    with op.batch_alter_table("categories") as batch_op:
        if "fk_categories_store_id" in fks:
            batch_op.drop_constraint("fk_categories_store_id", type_="foreignkey")
        if "ix_categories_slug" in indexes:
            batch_op.drop_index("ix_categories_slug")
        if "ix_categories_store_id" in indexes:
            batch_op.drop_index("ix_categories_store_id")
        if "image_url" in columns:
            batch_op.drop_column("image_url")
        if "display_order" in columns:
            batch_op.drop_column("display_order")
        if "slug" in columns:
            batch_op.drop_column("slug")
        if "store_id" in columns:
            batch_op.drop_column("store_id")
