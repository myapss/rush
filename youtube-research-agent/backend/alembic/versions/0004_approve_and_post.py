"""Approve & post: connected YouTube account, posted-comment fields, daily cap

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "youtube_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("channel_id", sa.String(64), nullable=False),
        sa.Column("channel_title", sa.String(300), nullable=False),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
    )
    op.add_column("comment_drafts", sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("comment_drafts", sa.Column("posted_comment_id", sa.String(100), nullable=True))
    op.add_column("comment_drafts", sa.Column("posted_channel_title", sa.String(300), nullable=True))
    op.add_column("comment_drafts", sa.Column("post_error", sa.Text(), nullable=True))
    op.create_index("ix_comment_drafts_posted_at", "comment_drafts", ["posted_at"])
    op.add_column("agent_settings",
                  sa.Column("daily_comment_post_limit", sa.Integer(), server_default="5", nullable=False))


def downgrade() -> None:
    op.drop_column("agent_settings", "daily_comment_post_limit")
    op.drop_index("ix_comment_drafts_posted_at", table_name="comment_drafts")
    for col in ("post_error", "posted_channel_title", "posted_comment_id", "posted_at"):
        op.drop_column("comment_drafts", col)
    op.drop_table("youtube_accounts")
