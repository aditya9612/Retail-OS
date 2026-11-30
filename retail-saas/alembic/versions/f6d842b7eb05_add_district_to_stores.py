"""add_district_to_stores

Revision ID: f6d842b7eb05
Revises: f1ebe5f23a40
Create Date: 2026-11-30 17:21:16.526459

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f6d842b7eb05'
down_revision: Union[str, None] = 'f1ebe5f23a40'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    columns = [c["name"] for c in inspector.get_columns("stores")]
    if "district" not in columns:
        op.add_column('stores', sa.Column('district', sa.String(length=100), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    columns = [c["name"] for c in inspector.get_columns("stores")]
    if "district" in columns:
        op.drop_column('stores', 'district')
