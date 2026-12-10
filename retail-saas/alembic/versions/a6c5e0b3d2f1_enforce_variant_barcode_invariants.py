"""Require unique, assigned product variant barcodes.

Revision ID: a6c5e0b3d2f1
Revises: e6b35abfad00, f1a2b3c4d5e8
Create Date: 2026-12-10

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a6c5e0b3d2f1"
down_revision: Union[str, Sequence[str], None] = (
    "e6b35abfad00",
    "f1a2b3c4d5e8",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ean13(tenant_id: int, variant_id: int, attempt: int) -> str:
    sequence = (variant_id + attempt) % 1_000_000
    base = f"890{tenant_id % 1_000:03d}{sequence:06d}"
    weighted_sum = sum(
        int(digit) * (1 if index % 2 == 0 else 3)
        for index, digit in enumerate(base)
    )
    check_digit = (10 - weighted_sum % 10) % 10
    return f"{base}{check_digit}"


def _backfill_missing_barcodes(bind) -> None:
    duplicate = bind.execute(
        sa.text(
            "SELECT tenant_id, barcode, COUNT(*) "
            "FROM product_variants "
            "WHERE barcode IS NOT NULL AND TRIM(barcode) <> '' "
            "GROUP BY tenant_id, barcode HAVING COUNT(*) > 1 "
            "LIMIT 1"
        )
    ).first()
    if duplicate:
        raise RuntimeError(
            "Resolve duplicate product variant barcodes within each tenant "
            "before applying this migration."
        )

    product_collision = bind.execute(
        sa.text(
            "SELECT v.id "
            "FROM product_variants AS v "
            "JOIN products AS p "
            "ON p.tenant_id = v.tenant_id AND p.barcode = v.barcode "
            "WHERE v.barcode IS NOT NULL AND TRIM(v.barcode) <> '' "
            "LIMIT 1"
        )
    ).first()
    if product_collision:
        raise RuntimeError(
            "Resolve product/variant barcode collisions before applying "
            "this migration."
        )

    used_by_tenant: dict[int, set[str]] = {}
    existing_variants = bind.execute(
        sa.text(
            "SELECT tenant_id, barcode FROM product_variants "
            "WHERE barcode IS NOT NULL AND TRIM(barcode) <> ''"
        )
    )
    for tenant_id, barcode in existing_variants:
        used_by_tenant.setdefault(tenant_id, set()).add(barcode.strip())

    product_barcodes = bind.execute(
        sa.text(
            "SELECT tenant_id, barcode FROM products "
            "WHERE barcode IS NOT NULL AND TRIM(barcode) <> ''"
        )
    )
    for tenant_id, barcode in product_barcodes:
        used_by_tenant.setdefault(tenant_id, set()).add(barcode.strip())

    missing_variants = bind.execute(
        sa.text(
            "SELECT id, tenant_id FROM product_variants "
            "WHERE barcode IS NULL OR TRIM(barcode) = '' "
            "ORDER BY tenant_id, id"
        )
    ).all()
    for variant_id, tenant_id in missing_variants:
        used = used_by_tenant.setdefault(tenant_id, set())
        for attempt in range(1_000_000):
            barcode = _ean13(tenant_id, variant_id, attempt)
            if barcode in used:
                continue
            bind.execute(
                sa.text(
                    "UPDATE product_variants SET barcode = :barcode WHERE id = :id"
                ),
                {"barcode": barcode, "id": variant_id},
            )
            used.add(barcode)
            break
        else:
            raise RuntimeError(
                f"Could not assign a unique barcode to product variant {variant_id}."
            )


def upgrade() -> None:
    bind = op.get_bind()
    _backfill_missing_barcodes(bind)

    indexes = {
        index["name"]
        for index in sa.inspect(bind).get_indexes("product_variants")
    }
    with op.batch_alter_table("product_variants") as batch_op:
        if "ix_product_variants_tenant_barcode" in indexes:
            batch_op.drop_index("ix_product_variants_tenant_barcode")
        batch_op.alter_column(
            "barcode",
            existing_type=sa.String(length=100),
            nullable=False,
        )
        if "uq_product_variants_tenant_barcode" not in indexes:
            batch_op.create_index(
                "uq_product_variants_tenant_barcode",
                ["tenant_id", "barcode"],
                unique=True,
            )


def downgrade() -> None:
    bind = op.get_bind()
    indexes = {
        index["name"]
        for index in sa.inspect(bind).get_indexes("product_variants")
    }
    with op.batch_alter_table("product_variants") as batch_op:
        if "uq_product_variants_tenant_barcode" in indexes:
            batch_op.drop_index("uq_product_variants_tenant_barcode")
        if "ix_product_variants_tenant_barcode" not in indexes:
            batch_op.create_index(
                "ix_product_variants_tenant_barcode",
                ["tenant_id", "barcode"],
                unique=False,
            )
        batch_op.alter_column(
            "barcode",
            existing_type=sa.String(length=100),
            nullable=True,
        )
