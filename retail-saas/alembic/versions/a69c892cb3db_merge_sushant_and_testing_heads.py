"""merge sushant and testing heads

Revision ID: a69c892cb3db
Revises: a6c5e0b3d2f1, b9c3d4e5f6a1
Create Date: 2026-12-10 17:55:21.145128

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a69c892cb3db'
down_revision: Union[str, None] = ('a6c5e0b3d2f1', 'b9c3d4e5f6a1')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
