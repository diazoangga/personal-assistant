"""add worker_runs and opportunity status

Revision ID: 184adce0116f
Revises: eada6816eab3
Create Date: 2026-07-12 20:13:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '184adce0116f'
down_revision: Union[str, Sequence[str], None] = 'eada6816eab3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'new'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS worker_runs (
            id SERIAL PRIMARY KEY,
            worker TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            detail TEXT,
            job_id TEXT,
            started_at TEXT NOT NULL,
            finished_at TEXT
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS idx_worker_runs_worker ON worker_runs(worker)")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP TABLE IF EXISTS worker_runs CASCADE")
    op.execute("ALTER TABLE opportunities DROP COLUMN IF EXISTS status")
