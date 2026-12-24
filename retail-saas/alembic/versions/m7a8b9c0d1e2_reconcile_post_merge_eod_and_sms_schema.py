"""reconcile post-merge EOD, SMS DLT, and refund nullability schema across historical branches

Revision ID: m7a8b9c0d1e2
Revises: l6f7a8b9c0d1
Create Date: 2026-12-24

This post-merge reconciliation migration ensures databases previously upgraded to either
the Testing branch (eod_close_001 -> k5e6f7a8b9c0 SMS DLT templates) or the legacy
Mansi branch (k5e6f7a8b9c0 Refund/CN -> l6f7a8b9c0d1 Credit Note wallet reconciliation)
converge to the exact same schema without manual alembic stamp/repair intervention.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "m7a8b9c0d1e2"
down_revision: Union[str, None] = "l6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_EVENT_DLT_COLUMNS = (
    "dlt_order_template_id",
    "dlt_payment_template_id",
    "dlt_delivery_template_id",
    "dlt_return_template_id",
    "dlt_khata_template_id",
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    # 1. Ensure store_eod_closes table (Testing revision eod_close_001) exists on legacy Mansi DBs
    if "store_eod_closes" not in tables:
        op.create_table(
            "store_eod_closes",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("tenant_id", sa.Integer(), nullable=False),
            sa.Column("store_id", sa.Integer(), nullable=False),
            sa.Column("eod_date", sa.Date(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="open"),
            sa.Column("closed_by", sa.Integer(), nullable=True),
            sa.Column("closed_at", sa.DateTime(), nullable=True),
            sa.Column("total_cash_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("total_card_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("total_upi_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("total_other_sales", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("total_sales_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("total_transactions", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("expected_cash", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("counted_cash", sa.Numeric(12, 2), nullable=True),
            sa.Column("cash_variance", sa.Numeric(12, 2), nullable=True),
            sa.Column("variance_status", sa.String(length=20), nullable=True),
            sa.Column("open_shifts_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("closed_shifts_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("pending_refunds_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("pending_returns_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("pending_transfers_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("settlement_reference", sa.String(length=100), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["closed_by"], ["users.id"]),
            sa.ForeignKeyConstraint(["store_id"], ["stores.id"]),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            op.f("ix_store_eod_closes_tenant_store_date"),
            "store_eod_closes",
            ["tenant_id", "store_id", "eod_date"],
            unique=True,
        )
        op.create_index(
            op.f("ix_store_eod_closes_store_status"),
            "store_eod_closes",
            ["store_id", "status"],
            unique=False,
        )
        op.create_index(
            op.f("ix_store_eod_closes_eod_date"),
            "store_eod_closes",
            ["eod_date"],
            unique=False,
        )
    else:
        existing_idxs = {i["name"] for i in inspector.get_indexes("store_eod_closes") if i.get("name")}
        if "ix_store_eod_closes_tenant_store_date" not in existing_idxs:
            op.create_index(
                "ix_store_eod_closes_tenant_store_date",
                "store_eod_closes",
                ["tenant_id", "store_id", "eod_date"],
                unique=True,
            )
        if "ix_store_eod_closes_store_status" not in existing_idxs:
            op.create_index(
                "ix_store_eod_closes_store_status",
                "store_eod_closes",
                ["store_id", "status"],
                unique=False,
            )
        if "ix_store_eod_closes_eod_date" not in existing_idxs:
            op.create_index(
                "ix_store_eod_closes_eod_date",
                "store_eod_closes",
                ["eod_date"],
                unique=False,
            )

    # 2. Ensure sms_settings per-event DLT columns (Testing revision k5e6f7a8b9c0) exist on legacy Mansi DBs
    if "sms_settings" in tables:
        existing_sms_cols = {c["name"] for c in inspector.get_columns("sms_settings")}
        with op.batch_alter_table("sms_settings") as batch_op:
            for col_name in _EVENT_DLT_COLUMNS:
                if col_name not in existing_sms_cols:
                    batch_op.add_column(sa.Column(col_name, sa.String(length=100), nullable=True))

    # 3. Ensure legacy Mansi l6 DBs created prior to NULL-safety hardening have NOT NULL backfilled
    if "refunds" in tables:
        rf_cols = {c["name"]: c for c in inspector.get_columns("refunds")}
        if "customer_consent" in rf_cols:
            bind.execute(sa.text("UPDATE refunds SET customer_consent = 0 WHERE customer_consent IS NULL"))
            if rf_cols["customer_consent"].get("nullable", True):
                with op.batch_alter_table("refunds") as batch_op:
                    batch_op.alter_column(
                        "customer_consent",
                        existing_type=sa.Boolean(),
                        nullable=False,
                        server_default=sa.false(),
                    )

    if "credit_notes" in tables:
        cn_cols = {c["name"]: c for c in inspector.get_columns("credit_notes")}
        if "document_type" in cn_cols:
            bind.execute(
                sa.text(
                    "UPDATE credit_notes SET document_type = 'gst_credit_note' "
                    "WHERE document_type IS NULL OR document_type = ''"
                )
            )
            if cn_cols["document_type"].get("nullable", True):
                with op.batch_alter_table("credit_notes") as batch_op:
                    batch_op.alter_column(
                        "document_type",
                        existing_type=sa.String(length=30),
                        nullable=False,
                        server_default="gst_credit_note",
                    )
        if "is_redeemable" in cn_cols:
            bind.execute(sa.text("UPDATE credit_notes SET is_redeemable = 0 WHERE is_redeemable IS NULL"))
            if cn_cols["is_redeemable"].get("nullable", True):
                with op.batch_alter_table("credit_notes") as batch_op:
                    batch_op.alter_column(
                        "is_redeemable",
                        existing_type=sa.Boolean(),
                        nullable=False,
                        server_default=sa.false(),
                    )


def downgrade() -> None:
    # Convergence reconciliation only; schema drops belong to eod_close_001, k5e6f7a8b9c0, and k6a7b8c9d0e1.
    pass
