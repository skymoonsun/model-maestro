"""add normalised metadata to node_models

Every model a node lists gets its context length and capabilities stored on
its ``node_models`` row at sync time, so a model that has no mapping no longer
falls back to a fixed default context window.

``metadata_locked`` marks a row whose values an admin typed in: sync leaves
those alone.

Existing rows start empty and are filled by the next model sync.

Revision ID: f0a2c4b6d8e7
Revises: e8f0a2c4b6d5
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = 'f0a2c4b6d8e7'
down_revision = 'e8f0a2c4b6d5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("node_models", sa.Column("context_length", sa.Integer(), nullable=True))
    op.add_column("node_models", sa.Column("capabilities", postgresql.ARRAY(sa.String()), nullable=True))
    op.add_column(
        "node_models",
        sa.Column("metadata_locked", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("node_models", "metadata_locked")
    op.drop_column("node_models", "capabilities")
    op.drop_column("node_models", "context_length")
