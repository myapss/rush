"""In-app search rank and full-video watching

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_settings", sa.Column("device_search_enabled", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("agent_settings", sa.Column("watch_full_video", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("discovered_videos", sa.Column("app_search_rank", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("discovered_videos", "app_search_rank")
    op.drop_column("agent_settings", "watch_full_video")
    op.drop_column("agent_settings", "device_search_enabled")
