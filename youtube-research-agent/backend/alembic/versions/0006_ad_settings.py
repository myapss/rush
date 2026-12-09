"""Ad handling settings: wait before skipping, ads watched in full per 10

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fail fast instead of queueing every settings read behind this ALTER.
    op.execute("SET LOCAL lock_timeout = '20s'")
    op.add_column("agent_settings",
                  sa.Column("ad_skip_after_seconds", sa.Integer(), server_default="0", nullable=False))
    op.add_column("agent_settings",
                  sa.Column("ads_watched_in_full_per_10", sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    op.drop_column("agent_settings", "ads_watched_in_full_per_10")
    op.drop_column("agent_settings", "ad_skip_after_seconds")
