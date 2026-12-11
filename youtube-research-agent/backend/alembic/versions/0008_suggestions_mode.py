"""Suggestions mode: follow YouTube's suggestions on the phone when the quota is used up

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fail fast instead of queueing every settings read behind this ALTER.
    op.execute("SET LOCAL lock_timeout = '20s'")
    op.add_column("agent_settings", sa.Column("suggestions_when_quota_out", sa.Boolean(),
                                              server_default="false", nullable=False))


def downgrade() -> None:
    op.drop_column("agent_settings", "suggestions_when_quota_out")
