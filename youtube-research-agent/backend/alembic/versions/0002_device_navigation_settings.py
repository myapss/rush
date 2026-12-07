"""device navigation settings

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-07 09:33:57.101427
"""
from alembic import op
import sqlalchemy as sa


revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('agent_settings', sa.Column('device_navigation_enabled', sa.Boolean(), server_default='true', nullable=False))
    op.add_column('agent_settings', sa.Column('device_read_transcript', sa.Boolean(), server_default='true', nullable=False))
    # 0001 declared this FK with use_alter, which op.create_table skips; add it here.
    op.create_foreign_key('fk_campaign_active_sample', 'research_campaigns', 'sample_videos', ['active_sample_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('fk_campaign_active_sample', 'research_campaigns', type_='foreignkey')
    op.drop_column('agent_settings', 'device_read_transcript')
    op.drop_column('agent_settings', 'device_navigation_enabled')
