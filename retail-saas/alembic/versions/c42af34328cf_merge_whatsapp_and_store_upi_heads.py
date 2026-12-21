"""merge whatsapp and store UPI heads

Revision ID: c42af34328cf
Revises: 8c9d0e1f2a3b, e1f6a2b4c9d0
Create Date: 2026-12-08 15:56:21.036733

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c42af34328cf'
down_revision: Union[str, None] = ('8c9d0e1f2a3b', 'e1f6a2b4c9d0')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
