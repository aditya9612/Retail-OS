"""enhance notifications with tenant-scoped idempotency, target_roles, and channels

Revision ID: m6f7a8b9c0d1
Revises: k5e6f7a8b9c0
Create Date: 2026-12-28

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


revision: str = "m6f7a8b9c0d1"
down_revision: Union[str, None] = "k5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.drop_constraint("uq_notifications_idempotency_key", "notifications", type_="unique")
        op.add_column(
            "notifications",
            sa.Column(
                "tenant_scope_key",
                sa.Integer(),
                sa.Computed("COALESCE(tenant_id, 0)", persisted=False),
                nullable=False,
            ),
        )
        op.add_column("notifications", sa.Column("target_roles", sa.JSON(), nullable=True))
        op.add_column("notifications", sa.Column("channels", sa.JSON(), nullable=True))
        op.create_unique_constraint(
            "uq_notifications_tenant_idempotency_key",
            "notifications",
            ["tenant_scope_key", "idempotency_key"],
        )
        return

    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "notifications" not in set(inspector.get_table_names()):
        return

    cols = {col["name"] for col in inspector.get_columns("notifications")}
    uqs = {uq["name"] for uq in inspector.get_unique_constraints("notifications")}

    with op.batch_alter_table("notifications") as batch_op:
        if "uq_notifications_idempotency_key" in uqs:
            batch_op.drop_constraint("uq_notifications_idempotency_key", type_="unique")
        if "tenant_scope_key" not in cols:
            batch_op.add_column(
                sa.Column(
                    "tenant_scope_key",
                    sa.Integer(),
                    sa.Computed("COALESCE(tenant_id, 0)", persisted=False),
                    nullable=False,
                )
            )
        if "target_roles" not in cols:
            batch_op.add_column(sa.Column("target_roles", sa.JSON(), nullable=True))
        if "channels" not in cols:
            batch_op.add_column(sa.Column("channels", sa.JSON(), nullable=True))
        if "uq_notifications_tenant_idempotency_key" not in uqs:
            batch_op.create_unique_constraint(
                "uq_notifications_tenant_idempotency_key",
                ["tenant_scope_key", "idempotency_key"],
            )


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_constraint("uq_notifications_tenant_idempotency_key", "notifications", type_="unique")
        op.drop_column("notifications", "channels")
        op.drop_column("notifications", "target_roles")
        op.drop_column("notifications", "tenant_scope_key")
        op.create_unique_constraint(
            "uq_notifications_idempotency_key",
            "notifications",
            ["idempotency_key"],
        )
        return

    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "notifications" not in set(inspector.get_table_names()):
        return

    cols = {col["name"] for col in inspector.get_columns("notifications")}
    uqs = {uq["name"] for uq in inspector.get_unique_constraints("notifications")}

    with op.batch_alter_table("notifications") as batch_op:
        if "uq_notifications_tenant_idempotency_key" in uqs:
            batch_op.drop_constraint("uq_notifications_tenant_idempotency_key", type_="unique")
        if "channels" in cols:
            batch_op.drop_column("channels")
        if "target_roles" in cols:
            batch_op.drop_column("target_roles")
        if "tenant_scope_key" in cols:
            batch_op.drop_column("tenant_scope_key")
        if "uq_notifications_idempotency_key" not in uqs:
            batch_op.create_unique_constraint(
                "uq_notifications_idempotency_key",
                ["idempotency_key"],
            )
