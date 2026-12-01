"""add chunks

Revision ID: 2905a9347536
Revises: a27bd8f4ad3b
Create Date: 2026-12-01 06:08:10.927759

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2905a9347536'
down_revision: Union[str, Sequence[str], None] = 'a27bd8f4ad3b'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """No-op: preserve the existing migration history safely."""
    pass


def downgrade() -> None:
    """No-op: do not recreate or drop unrelated tables."""
    pass
