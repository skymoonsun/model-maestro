"""add is_vision_source to model_group_members

A member flagged is_vision_source is chosen first for requests that carry
images, before other members that are merely tagged "vision".

Revision ID: b4c6d8e0f2a1
Revises: a3b5c7d9e1f2
Create Date: 2026-11-27 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b4c6d8e0f2a1'
down_revision = 'a3b5c7d9e1f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'model_group_members',
        sa.Column('is_vision_source', sa.Boolean(), server_default='false', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('model_group_members', 'is_vision_source')
