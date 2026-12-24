"""separate gst credit notes from wallet store credit and add refund/wallet integrity constraints

Revision ID: k6a7b8c9d0e1
Revises: k5e6f7a8b9c0
Create Date: 2026-12-23

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "k6a7b8c9d0e1"
down_revision: Union[str, None] = "k5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _col_names(inspector, table_name: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table_name)}


def _idx_names(inspector, table_name: str) -> set[str]:
    return {i["name"] for i in inspector.get_indexes(table_name) if i.get("name")}


def _uq_names(inspector, table_name: str) -> set[str]:
    return {u["name"] for u in inspector.get_unique_constraints(table_name) if u.get("name")}


def _fk_names(inspector, table_name: str) -> set[str]:
    return {fk["name"] for fk in inspector.get_foreign_keys(table_name) if fk.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "refunds" in tables:
        refund_col_meta = {c["name"]: c for c in inspector.get_columns("refunds")}
        cols = set(refund_col_meta.keys())
        idxs = _idx_names(inspector, "refunds")
        uqs = _uq_names(inspector, "refunds")

        with op.batch_alter_table("refunds") as batch_op:
            if "idempotency_key" not in cols:
                batch_op.add_column(sa.Column("idempotency_key", sa.String(length=100), nullable=True))
            if "gateway_provider" not in cols:
                batch_op.add_column(sa.Column("gateway_provider", sa.String(length=30), nullable=True))
            if "gateway_refund_id" not in cols:
                batch_op.add_column(sa.Column("gateway_refund_id", sa.String(length=100), nullable=True))
            if "initiated_at" not in cols:
                batch_op.add_column(sa.Column("initiated_at", sa.DateTime(), nullable=True))
            if "settled_at" not in cols:
                batch_op.add_column(sa.Column("settled_at", sa.DateTime(), nullable=True))
            if "failure_reason" not in cols:
                batch_op.add_column(sa.Column("failure_reason", sa.Text(), nullable=True))
            if "customer_consent" not in cols:
                batch_op.add_column(
                    sa.Column("customer_consent", sa.Boolean(), nullable=False, server_default=sa.false())
                )

            if "ix_refunds_idempotency_key" not in idxs:
                batch_op.create_index("ix_refunds_idempotency_key", ["idempotency_key"])
            if "ix_refunds_gateway_refund_id" not in idxs:
                batch_op.create_index("ix_refunds_gateway_refund_id", ["gateway_refund_id"])

            if "uq_refunds_tenant_idempotency" not in uqs:
                batch_op.create_unique_constraint(
                    "uq_refunds_tenant_idempotency", ["tenant_id", "idempotency_key"]
                )
            if "uq_refunds_tenant_gateway_refund_id" not in uqs:
                batch_op.create_unique_constraint(
                    "uq_refunds_tenant_gateway_refund_id", ["tenant_id", "gateway_refund_id"]
                )
            if "uq_refunds_tenant_refund_reference" not in uqs:
                batch_op.create_unique_constraint(
                    "uq_refunds_tenant_refund_reference", ["tenant_id", "refund_reference"]
                )

        # Backfill NULL customer_consent (unrecorded consent -> False, never True) before enforcing NOT NULL
        bind.execute(
            sa.text("UPDATE refunds SET customer_consent = 0 WHERE customer_consent IS NULL")
        )
        if "customer_consent" in cols and refund_col_meta["customer_consent"].get("nullable", True):
            with op.batch_alter_table("refunds") as batch_op:
                batch_op.alter_column(
                    "customer_consent",
                    existing_type=sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )

    if "credit_notes" in tables:
        cn_col_meta = {c["name"]: c for c in inspector.get_columns("credit_notes")}
        cols = set(cn_col_meta.keys())
        with op.batch_alter_table("credit_notes") as batch_op:
            if "document_type" not in cols:
                batch_op.add_column(
                    sa.Column(
                        "document_type",
                        sa.String(length=30),
                        nullable=False,
                        server_default="gst_credit_note",
                    )
                )
            if "is_redeemable" not in cols:
                batch_op.add_column(
                    sa.Column("is_redeemable", sa.Boolean(), nullable=False, server_default=sa.false())
                )
        # Backfill any NULLs from pre-existing out-of-band nullable columns, then enforce NOT NULL + defaults
        bind.execute(
            sa.text(
                "UPDATE credit_notes SET document_type = 'gst_credit_note' "
                "WHERE document_type IS NULL OR document_type = ''"
            )
        )
        bind.execute(
            sa.text("UPDATE credit_notes SET is_redeemable = 0 WHERE is_redeemable IS NULL")
        )
        with op.batch_alter_table("credit_notes") as batch_op:
            if "document_type" in cols and cn_col_meta["document_type"].get("nullable", True):
                batch_op.alter_column(
                    "document_type",
                    existing_type=sa.String(length=30),
                    nullable=False,
                    server_default="gst_credit_note",
                )
            if "is_redeemable" in cols and cn_col_meta["is_redeemable"].get("nullable", True):
                batch_op.alter_column(
                    "is_redeemable",
                    existing_type=sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )

    if "customer_wallets" in tables:
        cols = _col_names(inspector, "customer_wallets")
        idxs = _idx_names(inspector, "customer_wallets")
        with op.batch_alter_table("customer_wallets") as batch_op:
            if "tenant_id" not in cols:
                batch_op.add_column(sa.Column("tenant_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_customer_wallets_tenant_id", "tenants", ["tenant_id"], ["id"]
                )
            if "ix_customer_wallets_tenant_id" not in idxs:
                batch_op.create_index("ix_customer_wallets_tenant_id", ["tenant_id"])

    if "wallet_transactions" in tables:
        cols = _col_names(inspector, "wallet_transactions")
        idxs = _idx_names(inspector, "wallet_transactions")
        uqs = _uq_names(inspector, "wallet_transactions")
        with op.batch_alter_table("wallet_transactions") as batch_op:
            if "tenant_id" not in cols:
                batch_op.add_column(sa.Column("tenant_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_wallet_tx_tenant_id", "tenants", ["tenant_id"], ["id"]
                )
            if "refund_id" not in cols:
                batch_op.add_column(sa.Column("refund_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_wallet_tx_refund_id", "refunds", ["refund_id"], ["id"], ondelete="SET NULL"
                )
            if "invoice_id" not in cols:
                batch_op.add_column(sa.Column("invoice_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_wallet_tx_invoice_id", "invoices", ["invoice_id"], ["id"], ondelete="SET NULL"
                )
            if "order_id" not in cols:
                batch_op.add_column(sa.Column("order_id", sa.Integer(), nullable=True))
                batch_op.create_foreign_key(
                    "fk_wallet_tx_order_id", "orders", ["order_id"], ["id"], ondelete="SET NULL"
                )
            if "expires_at" not in cols:
                batch_op.add_column(sa.Column("expires_at", sa.DateTime(), nullable=True))

            if "ix_wallet_transactions_tenant_id" not in idxs:
                batch_op.create_index("ix_wallet_transactions_tenant_id", ["tenant_id"])
            if "ix_wallet_transactions_refund_id" not in idxs:
                batch_op.create_index("ix_wallet_transactions_refund_id", ["refund_id"])
            if "ix_wallet_transactions_invoice_id" not in idxs:
                batch_op.create_index("ix_wallet_transactions_invoice_id", ["invoice_id"])
            if "ix_wallet_transactions_order_id" not in idxs:
                batch_op.create_index("ix_wallet_transactions_order_id", ["order_id"])

            if "uq_wallet_tx_tenant_refund" not in uqs:
                batch_op.create_unique_constraint(
                    "uq_wallet_tx_tenant_refund", ["tenant_id", "refund_id"]
                )
            if "uq_wallet_tx_tenant_type_ref" not in uqs:
                batch_op.create_unique_constraint(
                    "uq_wallet_tx_tenant_type_ref", ["tenant_id", "transaction_type", "reference_no"]
                )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "wallet_transactions" in tables:
        cols = _col_names(inspector, "wallet_transactions")
        idxs = _idx_names(inspector, "wallet_transactions")
        uqs = _uq_names(inspector, "wallet_transactions")
        fks = _fk_names(inspector, "wallet_transactions")
        if fks:
            with op.batch_alter_table("wallet_transactions") as batch_op:
                for fk_name in (
                    "fk_wallet_tx_order_id",
                    "fk_wallet_tx_invoice_id",
                    "fk_wallet_tx_refund_id",
                    "fk_wallet_tx_tenant_id",
                ):
                    if fk_name in fks:
                        batch_op.drop_constraint(fk_name, type_="foreignkey")
        with op.batch_alter_table("wallet_transactions") as batch_op:
            if "uq_wallet_tx_tenant_type_ref" in uqs:
                batch_op.drop_constraint("uq_wallet_tx_tenant_type_ref", type_="unique")
            if "uq_wallet_tx_tenant_refund" in uqs:
                batch_op.drop_constraint("uq_wallet_tx_tenant_refund", type_="unique")
            for idx_name in (
                "ix_wallet_transactions_order_id",
                "ix_wallet_transactions_invoice_id",
                "ix_wallet_transactions_refund_id",
                "ix_wallet_transactions_tenant_id",
            ):
                if idx_name in idxs:
                    batch_op.drop_index(idx_name)
            for col_name in ("expires_at", "order_id", "invoice_id", "refund_id", "tenant_id"):
                if col_name in cols:
                    batch_op.drop_column(col_name)

    if "customer_wallets" in tables:
        cols = _col_names(inspector, "customer_wallets")
        idxs = _idx_names(inspector, "customer_wallets")
        fks = _fk_names(inspector, "customer_wallets")
        if "fk_customer_wallets_tenant_id" in fks:
            with op.batch_alter_table("customer_wallets") as batch_op:
                batch_op.drop_constraint("fk_customer_wallets_tenant_id", type_="foreignkey")
        with op.batch_alter_table("customer_wallets") as batch_op:
            if "ix_customer_wallets_tenant_id" in idxs:
                batch_op.drop_index("ix_customer_wallets_tenant_id")
            if "tenant_id" in cols:
                batch_op.drop_column("tenant_id")

    if "credit_notes" in tables:
        cols = _col_names(inspector, "credit_notes")
        with op.batch_alter_table("credit_notes") as batch_op:
            if "is_redeemable" in cols:
                batch_op.drop_column("is_redeemable")
            if "document_type" in cols:
                batch_op.drop_column("document_type")

    if "refunds" in tables:
        cols = _col_names(inspector, "refunds")
        idxs = _idx_names(inspector, "refunds")
        uqs = _uq_names(inspector, "refunds")
        with op.batch_alter_table("refunds") as batch_op:
            for uq_name in (
                "uq_refunds_tenant_refund_reference",
                "uq_refunds_tenant_gateway_refund_id",
                "uq_refunds_tenant_idempotency",
            ):
                if uq_name in uqs:
                    batch_op.drop_constraint(uq_name, type_="unique")
            for idx_name in ("ix_refunds_gateway_refund_id", "ix_refunds_idempotency_key"):
                if idx_name in idxs:
                    batch_op.drop_index(idx_name)
            for col_name in (
                "customer_consent",
                "failure_reason",
                "settled_at",
                "initiated_at",
                "gateway_refund_id",
                "gateway_provider",
                "idempotency_key",
            ):
                if col_name in cols:
                    batch_op.drop_column(col_name)
