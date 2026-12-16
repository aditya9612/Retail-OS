"""add shift_schedules and staff_attendance tables

Revision ID: i3c4d5e6f7a8
Revises: h2b3c4d5e6f7
Create Date: 2026-12-16

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "i3c4d5e6f7a8"
down_revision: Union[str, None] = "h2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "shift_schedules" not in existing_tables:
        op.create_table(
            "shift_schedules",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("shift_date", sa.Date(), nullable=False),
            sa.Column("shift_name", sa.String(length=50), nullable=False, server_default="Regular"),
            sa.Column("start_time", sa.Time(), nullable=False),
            sa.Column("end_time", sa.Time(), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="scheduled"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_shift_schedules_tenant_id", "shift_schedules", ["tenant_id"])
        op.create_index("ix_shift_schedules_store_id", "shift_schedules", ["store_id"])
        op.create_index("ix_shift_schedules_user_id", "shift_schedules", ["user_id"])
        op.create_index("ix_shift_schedules_shift_date", "shift_schedules", ["shift_date"])
        op.create_index("ix_shift_schedules_status", "shift_schedules", ["status"])
        op.create_index("ix_shift_schedules_store_date", "shift_schedules", ["tenant_id", "store_id", "shift_date"])
        op.create_index("ix_shift_schedules_user_date", "shift_schedules", ["tenant_id", "user_id", "shift_date"])

    if "staff_attendance" not in existing_tables:
        op.create_table(
            "staff_attendance",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("schedule_id", sa.Integer(), sa.ForeignKey("shift_schedules.id", ondelete="SET NULL"), nullable=True),
            sa.Column("attendance_date", sa.Date(), nullable=False),
            sa.Column("check_in_at", sa.DateTime(), nullable=True),
            sa.Column("check_out_at", sa.DateTime(), nullable=True),
            sa.Column("worked_minutes", sa.Integer(), nullable=True),
            sa.Column("status", sa.String(length=20), nullable=False, server_default="present"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("marked_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("tenant_id", "user_id", "attendance_date", name="uq_staff_attendance_user_date"),
        )
        op.create_index("ix_staff_attendance_tenant_id", "staff_attendance", ["tenant_id"])
        op.create_index("ix_staff_attendance_store_id", "staff_attendance", ["store_id"])
        op.create_index("ix_staff_attendance_user_id", "staff_attendance", ["user_id"])
        op.create_index("ix_staff_attendance_schedule_id", "staff_attendance", ["schedule_id"])
        op.create_index("ix_staff_attendance_attendance_date", "staff_attendance", ["attendance_date"])
        op.create_index("ix_staff_attendance_status", "staff_attendance", ["status"])
        op.create_index("ix_staff_attendance_store_date", "staff_attendance", ["tenant_id", "store_id", "attendance_date"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "staff_attendance" in existing_tables:
        op.drop_table("staff_attendance")
    if "shift_schedules" in existing_tables:
        op.drop_table("shift_schedules")
