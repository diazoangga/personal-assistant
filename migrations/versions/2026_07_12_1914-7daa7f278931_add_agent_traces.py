"""add agent_traces

Revision ID: 7daa7f278931
Revises: 080a782f40a5
Create Date: 2026-07-12 19:14:42.357169

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '7daa7f278931'
down_revision: Union[str, Sequence[str], None] = '080a782f40a5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_traces (
            id SERIAL PRIMARY KEY,
            span_id TEXT NOT NULL,
            parent_span TEXT,
            session_id TEXT,
            job_id TEXT,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ok',
            detail TEXT,
            duration_ms INTEGER,
            tokens_in INTEGER,
            tokens_out INTEGER,
            created_at TEXT NOT NULL
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_agent_traces_session ON agent_traces(session_id)")
    op.execute("CREATE INDEX IF NOT EXISTS idx_agent_traces_job ON agent_traces(job_id)")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP TABLE IF EXISTS agent_traces CASCADE")
