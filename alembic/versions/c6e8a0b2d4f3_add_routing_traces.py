"""add routing traces

One row per request that a flow group routed: which path the flow took, every
retry / hand-over / cooldown on the way, and how the request ended. Rows are
pruned after ROUTING_TRACE_RETENTION_DAYS.

Revision ID: c6e8a0b2d4f3
Revises: b4d6f8a0c2e1
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = 'c6e8a0b2d4f3'
down_revision = 'b4d6f8a0c2e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "routing_traces",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("group_name", sa.String(length=255), nullable=False),
        sa.Column("strategy", sa.String(length=50), nullable=False),
        sa.Column("username", sa.String(length=255), nullable=True),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("selected_model", sa.String(length=255), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("context", postgresql.JSONB(), nullable=True),
        sa.Column("path", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_routing_traces_id", "routing_traces", ["id"])
    op.create_index("ix_routing_traces_group_name", "routing_traces", ["group_name"])
    op.create_index("ix_routing_traces_created_at", "routing_traces", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_routing_traces_created_at", table_name="routing_traces")
    op.drop_index("ix_routing_traces_group_name", table_name="routing_traces")
    op.drop_index("ix_routing_traces_id", table_name="routing_traces")
    op.drop_table("routing_traces")
