"""merge testing and gaurav-feature heads

Revision ID: e6b35abfad00
Revises: c42af34328cf, f7e8d9c0b1a2
Create Date: 2026-12-09 18:23:01.915470

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e6b35abfad00'
down_revision: Union[str, None] = ('c42af34328cf', 'f7e8d9c0b1a2')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
