"""Suggestions every session; NexLev similar videos

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '20s'")
    op.add_column("agent_settings", sa.Column("suggestions_every_session", sa.Boolean(), server_default="false",
                                              nullable=False))
    op.add_column("agent_settings", sa.Column("daily_nexlev_similar", sa.Integer(), server_default="5", nullable=False))


def downgrade() -> None:
    op.drop_column("agent_settings", "daily_nexlev_similar")
    op.drop_column("agent_settings", "suggestions_every_session")
