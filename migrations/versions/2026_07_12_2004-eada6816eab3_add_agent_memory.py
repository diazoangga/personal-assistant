"""add agent_memory

Revision ID: eada6816eab3
Revises: 7daa7f278931
Create Date: 2026-07-12 20:04:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'eada6816eab3'
down_revision: Union[str, Sequence[str], None] = '7daa7f278931'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_memory (
            id SERIAL PRIMARY KEY,
            scope TEXT NOT NULL,
            content TEXT NOT NULL,
            dedup_key TEXT NOT NULL,
            source_session TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(scope, dedup_key)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_agent_memory_scope ON agent_memory(scope)")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP TABLE IF EXISTS agent_memory CASCADE")
