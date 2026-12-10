"""add_sale_and_transfer_batch_allocations

Revision ID: f8a9b0c1d2e3
Revises: e20fd421250b
Create Date: 2026-12-10 11:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f8a9b0c1d2e3'
down_revision: Union[str, None] = 'e20fd421250b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "store_transfer_items" in existing_tables:
        sti_cols = {c["name"] for c in inspector.get_columns("store_transfer_items")}
        if "batch_number" not in sti_cols:
            op.add_column(
                "store_transfer_items",
                sa.Column("batch_number", sa.String(64), nullable=True),
            )

    if "store_transfer_batch_allocations" not in existing_tables:
        op.create_table(
            "store_transfer_batch_allocations",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "transfer_item_id",
                sa.Integer(),
                sa.ForeignKey("store_transfer_items.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "source_batch_id",
                sa.Integer(),
                sa.ForeignKey("product_batches.id", ondelete="RESTRICT"),
                nullable=False,
            ),
            sa.Column(
                "destination_batch_id",
                sa.Integer(),
                sa.ForeignKey("product_batches.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("batch_number", sa.String(64), nullable=False),
            sa.Column("expiry_date", sa.Date(), nullable=True),
            sa.Column("unit_cost", sa.Numeric(12, 4), nullable=False),
            sa.Column("dispatched_quantity", sa.Numeric(12, 4), nullable=False),
            sa.Column("received_quantity", sa.Numeric(12, 4), server_default="0.0000", nullable=False),
            sa.Column("damaged_quantity", sa.Numeric(12, 4), server_default="0.0000", nullable=False),
            sa.Column("missing_quantity", sa.Numeric(12, 4), server_default="0.0000", nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    stba_indexes = {
        idx["name"] for idx in inspector.get_indexes("store_transfer_batch_allocations")
    } if "store_transfer_batch_allocations" in set(sa.inspect(bind).get_table_names()) else set()
    for idx_name, cols in (
        ("ix_store_transfer_batch_allocations_transfer_item_id", ["transfer_item_id"]),
        ("ix_store_transfer_batch_allocations_source_batch_id", ["source_batch_id"]),
        ("ix_store_transfer_batch_allocations_destination_batch_id", ["destination_batch_id"]),
    ):
        if idx_name not in stba_indexes:
            op.create_index(idx_name, "store_transfer_batch_allocations", cols)

    if "sale_item_batch_allocations" not in existing_tables:
        op.create_table(
            "sale_item_batch_allocations",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "sale_item_id",
                sa.Integer(),
                sa.ForeignKey("sale_items.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "batch_id",
                sa.Integer(),
                sa.ForeignKey("product_batches.id", ondelete="RESTRICT"),
                nullable=False,
            ),
            sa.Column("quantity", sa.Numeric(12, 4), nullable=False),
            sa.Column("unit_cost", sa.Numeric(12, 4), nullable=False),
            sa.Column("returned_quantity", sa.Numeric(12, 4), server_default="0.0000", nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    siba_indexes = {
        idx["name"] for idx in inspector.get_indexes("sale_item_batch_allocations")
    } if "sale_item_batch_allocations" in set(sa.inspect(bind).get_table_names()) else set()
    for idx_name, cols in (
        ("ix_sale_item_batch_allocations_sale_item_id", ["sale_item_id"]),
        ("ix_sale_item_batch_allocations_batch_id", ["batch_id"]),
    ):
        if idx_name not in siba_indexes:
            op.create_index(idx_name, "sale_item_batch_allocations", cols)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # Drop tables directly so MySQL InnoDB drops FK constraints + secondary indexes atomically
    # without raising Error 1553 ("Cannot drop index needed in a foreign key constraint").
    if "sale_item_batch_allocations" in existing_tables:
        op.drop_table("sale_item_batch_allocations")

    if "store_transfer_batch_allocations" in existing_tables:
        op.drop_table("store_transfer_batch_allocations")

    if "store_transfer_items" in existing_tables:
        sti_cols = {c["name"] for c in inspector.get_columns("store_transfer_items")}
        if "batch_number" in sti_cols:
            op.drop_column("store_transfer_items", "batch_number")
