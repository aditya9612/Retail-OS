"""add sms delivery and return automation toggles

Revision ID: c3d4e5f6a1b2
Revises: b2c3d4e5f6a1
Create Date: 2026-12-14

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c3d4e5f6a1b2"
down_revision: Union[str, None] = "b2c3d4e5f6a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "sms_settings" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("sms_settings")}
    with op.batch_alter_table("sms_settings") as batch_op:
        if "auto_send_delivery" not in existing_cols:
            batch_op.add_column(
                sa.Column(
                    "auto_send_delivery",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )
            )
        if "auto_send_return" not in existing_cols:
            batch_op.add_column(
                sa.Column(
                    "auto_send_return",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "sms_settings" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("sms_settings")}
    with op.batch_alter_table("sms_settings") as batch_op:
        if "auto_send_return" in existing_cols:
            batch_op.drop_column("auto_send_return")
        if "auto_send_delivery" in existing_cols:
            batch_op.drop_column("auto_send_delivery")
