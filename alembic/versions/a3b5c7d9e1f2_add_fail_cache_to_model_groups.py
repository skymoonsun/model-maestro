"""add fail cache settings to model_groups

Adds two columns to model_groups:
  - fail_cache_enabled (bool, default false): when true, a node that fails a
    group member with a retryable error is remembered in Redis and skipped for
    that member during the cooldown.
  - fail_cache_ttl (int, default 600): cooldown in seconds.

Revision ID: a3b5c7d9e1f2
Revises: f2a8c4e6b1d3
Create Date: 2026-11-27 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a3b5c7d9e1f2'
down_revision = 'f2a8c4e6b1d3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'model_groups',
        sa.Column('fail_cache_enabled', sa.Boolean(), server_default='false', nullable=False),
    )
    op.add_column(
        'model_groups',
        sa.Column('fail_cache_ttl', sa.Integer(), server_default='600', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('model_groups', 'fail_cache_ttl')
    op.drop_column('model_groups', 'fail_cache_enabled')
