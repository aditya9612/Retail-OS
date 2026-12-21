"""merge inventory and district order variant heads

Revision ID: 72156e1bb530
Revises: 37cd9c68a071, a7c9e2f1b3d4
Create Date: 2026-12-01 01:00:19.444745

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '72156e1bb530'
down_revision: Union[str, None] = ('37cd9c68a071', 'a7c9e2f1b3d4')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
