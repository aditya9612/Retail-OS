""" merge testing and mansi heads

Revision ID: 76659a1678c9
Revises: c3d4e5f6a1b2, h1a2b3c4d5e6
Create Date: 2026-12-15 20:32:41.459879

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '76659a1678c9'
down_revision: Union[str, None] = ('c3d4e5f6a1b2', 'h1a2b3c4d5e6')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
