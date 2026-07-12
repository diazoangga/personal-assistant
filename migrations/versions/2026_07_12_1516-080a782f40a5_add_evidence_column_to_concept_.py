"""add evidence column to concept_relationships

Revision ID: 080a782f40a5
Revises: 70fe6e4df64a
Create Date: 2026-07-12 15:16:53.456188

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '080a782f40a5'
down_revision: Union[str, Sequence[str], None] = '70fe6e4df64a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TABLE concept_relationships ADD COLUMN IF NOT EXISTS evidence TEXT")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("ALTER TABLE concept_relationships DROP COLUMN IF EXISTS evidence")
