"""Add partial unique indexes on tenant_id + barcode for products and product_variants

Revision ID: b9c3d4e5f6a1
Revises: a8f4c2d1e9b7
Create Date: 2026-12-10 15:45:00.000000

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect


revision: str = "b9c3d4e5f6a1"
down_revision: Union[str, Sequence[str], None] = "a8f4c2d1e9b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.create_index(
            "ix_products_tenant_barcode_unique",
            "products",
            ["tenant_id", "barcode"],
            unique=True,
            sqlite_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
            postgresql_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
        )
        op.create_index(
            "ix_product_variants_tenant_barcode_unique",
            "product_variants",
            ["tenant_id", "barcode"],
            unique=True,
            sqlite_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
            postgresql_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
        )
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    if "products" in tables:
        bind.execute(sa.text("UPDATE products SET barcode = NULL WHERE barcode = ''"))
        existing = {idx["name"] for idx in inspector.get_indexes("products")}
        if "ix_products_tenant_barcode_unique" not in existing:
            op.create_index(
                "ix_products_tenant_barcode_unique",
                "products",
                ["tenant_id", "barcode"],
                unique=True,
                sqlite_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
                postgresql_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
            )

    if "product_variants" in tables:
        bind.execute(sa.text("UPDATE product_variants SET barcode = NULL WHERE barcode = ''"))
        existing = {idx["name"] for idx in inspector.get_indexes("product_variants")}
        if "ix_product_variants_tenant_barcode" in existing:
            op.drop_index("ix_product_variants_tenant_barcode", table_name="product_variants")
        if "ix_product_variants_tenant_barcode_unique" not in existing:
            op.create_index(
                "ix_product_variants_tenant_barcode_unique",
                "product_variants",
                ["tenant_id", "barcode"],
                unique=True,
                sqlite_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
                postgresql_where=sa.text("barcode IS NOT NULL AND barcode != ''"),
            )


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_index("ix_product_variants_tenant_barcode_unique", table_name="product_variants")
        op.drop_index("ix_products_tenant_barcode_unique", table_name="products")
        return

    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())

    if "product_variants" in tables:
        existing = {idx["name"] for idx in inspector.get_indexes("product_variants")}
        if "ix_product_variants_tenant_barcode_unique" in existing:
            op.drop_index("ix_product_variants_tenant_barcode_unique", table_name="product_variants")
        if "ix_product_variants_tenant_barcode" not in existing:
            op.create_index(
                "ix_product_variants_tenant_barcode",
                "product_variants",
                ["tenant_id", "barcode"],
                unique=False,
            )

    if "products" in tables:
        existing = {idx["name"] for idx in inspector.get_indexes("products")}
        if "ix_products_tenant_barcode_unique" in existing:
            op.drop_index("ix_products_tenant_barcode_unique", table_name="products")
