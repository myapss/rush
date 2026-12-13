"""NexLev as a video source

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '20s'")
    op.add_column("agent_settings", sa.Column("nexlev_discovery", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("agent_settings", sa.Column("daily_nexlev_searches", sa.Integer(), server_default="20", nullable=False))


def downgrade() -> None:
    op.drop_column("agent_settings", "daily_nexlev_searches")
    op.drop_column("agent_settings", "nexlev_discovery")
