"""add_user_stores_table

Revision ID: n8b9c0d1e2f3
Revises: m6f7a8b9c0d1
Create Date: 2026-12-28 16:50:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "n8b9c0d1e2f3"
down_revision: Union[str, None] = "m6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "user_stores" not in existing_tables:
        op.create_table(
            "user_stores",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
            sa.Column("is_primary", sa.Boolean(), server_default=sa.text("0"), nullable=False),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), onupdate=sa.func.now(), nullable=False),
            sa.UniqueConstraint("user_id", "store_id", name="uq_user_stores_user_store"),
        )

    existing_indexes = {idx["name"] for idx in inspector.get_indexes("user_stores")} if "user_stores" in sa.inspect(bind).get_table_names() else set()
    for idx_name, cols in [
        ("ix_user_stores_tenant_id", ["tenant_id"]),
        ("ix_user_stores_user_id", ["user_id"]),
        ("ix_user_stores_store_id", ["store_id"]),
        ("ix_user_stores_tenant_store", ["tenant_id", "store_id"]),
    ]:
        if idx_name not in existing_indexes:
            op.create_index(idx_name, "user_stores", cols, unique=False)

    # Backfill existing single-store user assignments into user_stores
    op.execute(
        """
        INSERT INTO user_stores (tenant_id, user_id, store_id, is_primary, created_at, updated_at)
        SELECT u.tenant_id, u.id, u.store_id, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        FROM users u
        WHERE u.store_id IS NOT NULL
          AND u.tenant_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_stores us
              WHERE us.user_id = u.id AND us.store_id = u.store_id
          )
        """
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_stores" in inspector.get_table_names():
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("user_stores")}
        for idx_name in [
            "ix_user_stores_tenant_store",
            "ix_user_stores_store_id",
            "ix_user_stores_user_id",
            "ix_user_stores_tenant_id",
        ]:
            if idx_name in existing_indexes:
                op.drop_index(idx_name, table_name="user_stores")
        op.drop_table("user_stores")
