"""Per-campaign DeviceFarm phone choice (NULL = any free phone)

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Fail fast instead of queueing every settings read behind this ALTER.
    op.execute("SET LOCAL lock_timeout = '20s'")
    op.add_column("agent_settings", sa.Column("phone_id", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_settings", "phone_id")
