"""merge_district_and_order_item_variant_heads

Revision ID: 37cd9c68a071
Revises: f6d842b7eb05, f7c8d9e0a1b2
Create Date: 2026-11-30 17:54:58.228879

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '37cd9c68a071'
down_revision: Union[str, None] = ('f6d842b7eb05', 'f7c8d9e0a1b2')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
