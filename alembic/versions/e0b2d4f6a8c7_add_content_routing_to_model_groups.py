"""add content routing settings to model groups

``content_categories`` are the categories a request can fall into
(``[{"name", "description"}]``) and ``router_model`` is the model that names
one — what the ``content`` and ``semantic`` routers of a group's flow work
with (app/content_routing.py). Both nullable and unused by a group whose flow
has no such router.

Going back drops both. A flow that uses such a router then no longer
validates, and its group is routed by priority until the flow is changed.

Revision ID: e0b2d4f6a8c7
Revises: d8f0b2c4e6a5
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = 'e0b2d4f6a8c7'
down_revision = 'd8f0b2c4e6a5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_groups", sa.Column("content_categories", postgresql.JSONB(), nullable=True))
    op.add_column("model_groups", sa.Column("router_model", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("model_groups", "router_model")
    op.drop_column("model_groups", "content_categories")
