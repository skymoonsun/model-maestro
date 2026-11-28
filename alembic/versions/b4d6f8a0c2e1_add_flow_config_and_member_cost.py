"""add flow_config to model groups and cost to group members

``model_groups.flow_config`` holds the graph of the ``flow`` strategy
(app/flow_schema.py). ``model_group_members.cost_per_1m`` is the price per
million tokens that a flow's cost-based score router compares.

Both are nullable and unused by groups on any other strategy.

Revision ID: b4d6f8a0c2e1
Revises: a2c4b6d8e0f9
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = 'b4d6f8a0c2e1'
down_revision = 'a2c4b6d8e0f9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_groups", sa.Column("flow_config", postgresql.JSONB(), nullable=True))
    op.add_column("model_group_members", sa.Column("cost_per_1m", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("model_group_members", "cost_per_1m")
    op.drop_column("model_groups", "flow_config")
