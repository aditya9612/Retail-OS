"""add per-event DLT template ID columns to sms_settings

Revision ID: k5e6f7a8b9c0
Revises: eod_close_001
Create Date: 2026-12-23

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "k5e6f7a8b9c0"
down_revision: Union[str, None] = "eod_close_001"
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
    if "sms_settings" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("sms_settings")}
    with op.batch_alter_table("sms_settings") as batch_op:
        for col_name in _EVENT_DLT_COLUMNS:
            if col_name not in existing_cols:
                batch_op.add_column(sa.Column(col_name, sa.String(length=100), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "sms_settings" not in set(inspector.get_table_names()):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("sms_settings")}
    with op.batch_alter_table("sms_settings") as batch_op:
        for col_name in reversed(_EVENT_DLT_COLUMNS):
            if col_name in existing_cols:
                batch_op.drop_column(col_name)
