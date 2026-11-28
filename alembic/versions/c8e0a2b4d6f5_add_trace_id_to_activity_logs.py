"""add trace_id to the request log

The id of a request's exported OpenTelemetry trace
(app/services/request_trace.py), so that a row in Request Logs can be matched
with its trace. NULL when tracing is off, which is the default.

Revision ID: c8e0a2b4d6f5
Revises: b6d8f0a2c4e3
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c8e0a2b4d6f5'
down_revision = 'b6d8f0a2c4e3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_activity_logs", sa.Column("trace_id", sa.String(length=32), nullable=True))
    op.create_index("ix_user_activity_logs_trace_id", "user_activity_logs", ["trace_id"])


def downgrade() -> None:
    op.drop_index("ix_user_activity_logs_trace_id", table_name="user_activity_logs")
    op.drop_column("user_activity_logs", "trace_id")
