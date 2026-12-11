"""add payment uniqueness, inventory idempotency, and variant batch guard

Revision ID: g1a2b3c4d5e6
Revises: f8a9b0c1d2e3
Create Date: 2026-12-11 16:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "g1a2b3c4d5e6"
down_revision: Union[str, None] = "f8a9b0c1d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ensure_no_duplicates(bind, sql: str, label: str) -> None:
    rows = bind.execute(sa.text(sql)).fetchall()
    if rows:
        raise RuntimeError(
            f"Cannot apply migration g1a2b3c4d5e6: found duplicate or invalid records for {label}: {rows[:5]}"
        )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name
    existing_tables = set(inspector.get_table_names())

    # 1. Payment & webhook uniqueness pre-checks + constraints
    if "payments" in existing_tables:
        _ensure_no_duplicates(
            bind,
            "SELECT id, tenant_id FROM payments WHERE transaction_id IS NOT NULL AND TRIM(transaction_id) = ''",
            "payments.transaction_id empty string",
        )
        _ensure_no_duplicates(
            bind,
            "SELECT id, tenant_id FROM payments WHERE gateway_transaction_id IS NOT NULL AND TRIM(gateway_transaction_id) = ''",
            "payments.gateway_transaction_id empty string",
        )
        _ensure_no_duplicates(
            bind,
            "SELECT tenant_id, transaction_id, COUNT(*) AS cnt FROM payments WHERE transaction_id IS NOT NULL GROUP BY tenant_id, transaction_id HAVING COUNT(*) > 1",
            "payments (tenant_id, transaction_id)",
        )
        _ensure_no_duplicates(
            bind,
            "SELECT tenant_id, gateway_transaction_id, COUNT(*) AS cnt FROM payments WHERE gateway_transaction_id IS NOT NULL GROUP BY tenant_id, gateway_transaction_id HAVING COUNT(*) > 1",
            "payments (tenant_id, gateway_transaction_id)",
        )
        pay_uqs = {uq["name"] for uq in inspector.get_unique_constraints("payments")}
        pay_idxs = {ix["name"] for ix in inspector.get_indexes("payments")}
        if "uq_payments_tenant_transaction_id" not in pay_uqs and "uq_payments_tenant_transaction_id" not in pay_idxs:
            op.create_unique_constraint(
                "uq_payments_tenant_transaction_id",
                "payments",
                ["tenant_id", "transaction_id"],
            )
        if "uq_payments_tenant_gateway_transaction_id" not in pay_uqs and "uq_payments_tenant_gateway_transaction_id" not in pay_idxs:
            op.create_unique_constraint(
                "uq_payments_tenant_gateway_transaction_id",
                "payments",
                ["tenant_id", "gateway_transaction_id"],
            )

    if "payment_webhook_logs" in existing_tables:
        _ensure_no_duplicates(
            bind,
            "SELECT tenant_id, event_type, transaction_id, COUNT(*) AS cnt FROM payment_webhook_logs GROUP BY tenant_id, event_type, transaction_id HAVING COUNT(*) > 1",
            "payment_webhook_logs (tenant_id, event_type, transaction_id)",
        )
        pwl_uqs = {uq["name"] for uq in inspector.get_unique_constraints("payment_webhook_logs")}
        pwl_idxs = {ix["name"] for ix in inspector.get_indexes("payment_webhook_logs")}
        if "uq_payment_webhook_logs_tenant_event_tx" not in pwl_uqs and "uq_payment_webhook_logs_tenant_event_tx" not in pwl_idxs:
            op.create_unique_constraint(
                "uq_payment_webhook_logs_tenant_event_tx",
                "payment_webhook_logs",
                ["tenant_id", "event_type", "transaction_id"],
            )

    # 2. Inventory API idempotency table
    # Mark migration-owned tables with MySQL table comment so downgrade() never drops a
    # pre-existing table (e.g., created out-of-band by Base.metadata.create_all()).
    if "inventory_idempotency_records" not in existing_tables:
        op.create_table(
            "inventory_idempotency_records",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id"), nullable=True),
            sa.Column("endpoint", sa.String(80), nullable=False),
            sa.Column("idempotency_key", sa.String(128), nullable=False),
            sa.Column("request_hash", sa.String(64), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="in_progress"),
            sa.Column("response_status_code", sa.Integer(), nullable=False, server_default="201"),
            sa.Column("response_payload", sa.Text(), nullable=True),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint(
                "tenant_id",
                "endpoint",
                "idempotency_key",
                name="uq_inv_idempotency_tenant_ep_key",
            ),
            comment="created_by_alembic:g1a2b3c4d5e6",
        )
    else:
        pre_inspector = sa.inspect(bind)
        idemp_uqs = pre_inspector.get_unique_constraints("inventory_idempotency_records")
        idemp_uq_idxs = pre_inspector.get_indexes("inventory_idempotency_records")
        has_named_uq = any(
            uq.get("name") == "uq_inv_idempotency_tenant_ep_key" for uq in idemp_uqs
        ) or any(
            ix.get("name") == "uq_inv_idempotency_tenant_ep_key" and ix.get("unique")
            for ix in idemp_uq_idxs
        )
        if not has_named_uq:
            _ensure_no_duplicates(
                bind,
                "SELECT tenant_id, endpoint, idempotency_key, COUNT(*) AS cnt "
                "FROM inventory_idempotency_records "
                "GROUP BY tenant_id, endpoint, idempotency_key "
                "HAVING COUNT(*) > 1",
                "inventory_idempotency_records (tenant_id, endpoint, idempotency_key)",
            )
            op.create_unique_constraint(
                "uq_inv_idempotency_tenant_ep_key",
                "inventory_idempotency_records",
                ["tenant_id", "endpoint", "idempotency_key"],
            )

    idemp_idxs = {
        ix["name"] for ix in sa.inspect(bind).get_indexes("inventory_idempotency_records")
    }
    if "ix_inventory_idempotency_records_tenant_id" not in idemp_idxs:
        op.create_index(
            "ix_inventory_idempotency_records_tenant_id",
            "inventory_idempotency_records",
            ["tenant_id"],
        )
    if "ix_inventory_idempotency_records_store_id" not in idemp_idxs:
        op.create_index(
            "ix_inventory_idempotency_records_store_id",
            "inventory_idempotency_records",
            ["store_id"],
        )

    # 3. M3: Variant-safe ProductBatch unique constraint (preserve NULL variant uniqueness on MySQL)
    if "product_batches" in existing_tables and dialect == "mysql":
        _ensure_no_duplicates(
            bind,
            "SELECT tenant_id, store_id, product_id, batch_number, COUNT(*) AS cnt FROM product_batches WHERE variant_id IS NULL GROUP BY tenant_id, store_id, product_id, batch_number HAVING COUNT(*) > 1",
            "product_batches (unvarianted duplicates)",
        )
        pb_cols = {c["name"] for c in inspector.get_columns("product_batches")}
        pb_idxs = {ix["name"] for ix in inspector.get_indexes("product_batches")}
        if "variant_null_guard" not in pb_cols:
            op.execute(
                sa.text(
                    "ALTER TABLE product_batches "
                    "ADD COLUMN variant_null_guard TINYINT "
                    "GENERATED ALWAYS AS (CASE WHEN variant_id IS NULL THEN 1 ELSE NULL END) VIRTUAL"
                )
            )
        if "uq_product_batches_product_unvarianted" not in pb_idxs:
            op.create_index(
                "uq_product_batches_product_unvarianted",
                "product_batches",
                ["tenant_id", "store_id", "product_id", "batch_number", "variant_null_guard"],
                unique=True,
            )
        if "uq_product_batches_product" in pb_idxs:
            op.drop_index("uq_product_batches_product", table_name="product_batches")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name
    existing_tables = set(inspector.get_table_names())

    if "product_batches" in existing_tables and dialect == "mysql":
        pb_idxs = {ix["name"] for ix in inspector.get_indexes("product_batches")}
        pb_cols = {c["name"] for c in inspector.get_columns("product_batches")}
        if "uq_product_batches_product" not in pb_idxs:
            _ensure_no_duplicates(
                bind,
                "SELECT tenant_id, store_id, product_id, batch_number, COUNT(*) AS cnt FROM product_batches GROUP BY tenant_id, store_id, product_id, batch_number HAVING COUNT(*) > 1",
                "product_batches multi-variant batch collisions on downgrade",
            )
            op.create_index(
                "uq_product_batches_product",
                "product_batches",
                ["tenant_id", "store_id", "product_id", "batch_number"],
                unique=True,
            )
        if "uq_product_batches_product_unvarianted" in pb_idxs:
            op.drop_index("uq_product_batches_product_unvarianted", table_name="product_batches")
        if "variant_null_guard" in pb_cols:
            op.drop_column("product_batches", "variant_null_guard")

    if "inventory_idempotency_records" in existing_tables:
        # Ownership check: only drop inventory_idempotency_records if this migration created it.
        # On MySQL, migration-created tables carry TABLE_COMMENT='created_by_alembic:g1a2b3c4d5e6'.
        # Tables created beforehand (e.g. via app startup lifespan -> init_db -> create_all()) or
        # on dialects where ownership cannot be verified are intentionally preserved along with
        # their existing data and indexes. Note: if app code still includes InventoryIdempotencyRecord,
        # startup create_all() will also recreate an omitted table unless app code is rolled back.
        is_migration_owned = False
        if dialect == "mysql":
            table_comment = bind.execute(
                sa.text(
                    "SELECT TABLE_COMMENT "
                    "FROM information_schema.TABLES "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'inventory_idempotency_records'"
                )
            ).scalar()
            is_migration_owned = (table_comment or "") == "created_by_alembic:g1a2b3c4d5e6"

        if is_migration_owned:
            op.drop_table("inventory_idempotency_records")
        else:
            import logging

            logging.getLogger("alembic.runtime.migration").warning(
                "Preserving pre-existing/unowned table 'inventory_idempotency_records' during downgrade of g1a2b3c4d5e6"
            )

    if "payment_webhook_logs" in existing_tables:
        pwl_uqs = {uq["name"] for uq in inspector.get_unique_constraints("payment_webhook_logs")}
        if "uq_payment_webhook_logs_tenant_event_tx" in pwl_uqs:
            op.drop_constraint(
                "uq_payment_webhook_logs_tenant_event_tx",
                "payment_webhook_logs",
                type_="unique",
            )

    if "payments" in existing_tables:
        pay_uqs = {uq["name"] for uq in inspector.get_unique_constraints("payments")}
        if "uq_payments_tenant_gateway_transaction_id" in pay_uqs:
            op.drop_constraint(
                "uq_payments_tenant_gateway_transaction_id",
                "payments",
                type_="unique",
            )
        if "uq_payments_tenant_transaction_id" in pay_uqs:
            op.drop_constraint(
                "uq_payments_tenant_transaction_id",
                "payments",
                type_="unique",
            )
