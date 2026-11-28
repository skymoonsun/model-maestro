"""add the auto strategy's settings to model groups

``auto_rules`` are the ordered rules of the ``auto`` strategy
(app/auto_model.py); ``auto_max_input_tokens`` and ``auto_daily_request_cap``
are its two limits. All nullable and unused by groups on another strategy.

Revision ID: d8f0b2c4e6a5
Revises: c6e8a0b2d4f3
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = 'd8f0b2c4e6a5'
down_revision = 'c6e8a0b2d4f3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_groups", sa.Column("auto_rules", postgresql.JSONB(), nullable=True))
    op.add_column("model_groups", sa.Column("auto_max_input_tokens", sa.Integer(), nullable=True))
    op.add_column("model_groups", sa.Column("auto_daily_request_cap", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("model_groups", "auto_daily_request_cap")
    op.drop_column("model_groups", "auto_max_input_tokens")
    op.drop_column("model_groups", "auto_rules")
