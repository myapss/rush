"""Campaign filters: skip Shorts, English videos only

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fail fast instead of queueing every settings read behind this ALTER.
    op.execute("SET LOCAL lock_timeout = '20s'")
    op.add_column("agent_settings", sa.Column("skip_shorts", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("agent_settings", sa.Column("english_only", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("discovered_videos", sa.Column("language", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("discovered_videos", "language")
    op.drop_column("agent_settings", "english_only")
    op.drop_column("agent_settings", "skip_shorts")
