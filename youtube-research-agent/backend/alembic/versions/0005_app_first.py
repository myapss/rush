"""App-first discovery: where a video was found, daily cap on app-only lookups

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("discovered_videos",
                  sa.Column("discovered_via", sa.String(10), server_default="api", nullable=False))
    op.add_column("agent_settings",
                  sa.Column("daily_app_lookup_limit", sa.Integer(), server_default="10", nullable=False))


def downgrade() -> None:
    op.drop_column("agent_settings", "daily_app_lookup_limit")
    op.drop_column("discovered_videos", "discovered_via")
