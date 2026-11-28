"""add the response cache's switches and log columns

- ``model_groups.cache_enabled`` / ``cache_scope``: whether requests to a
  group are answered from the response cache (app/response_cache.py), and
  whether users share answers.
- ``user_activity_logs.cache_status`` / ``cost_saved_usd``: a request that
  was answered from the cache, and what asking a model would have cost.

The cached answers themselves live in Redis, not in the database.

Revision ID: a4c6e8b0d2f1
Revises: f2c4e6a8b0d9
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a4c6e8b0d2f1'
down_revision = 'f2c4e6a8b0d9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_groups", sa.Column("cache_enabled", sa.Boolean(), nullable=True))
    op.add_column("model_groups", sa.Column(
        "cache_scope", sa.String(length=16), nullable=False, server_default="isolated"))
    op.add_column("user_activity_logs", sa.Column("cache_status", sa.String(length=16), nullable=True))
    op.add_column("user_activity_logs", sa.Column("cost_saved_usd", sa.Numeric(16, 8), nullable=True))
    op.create_index("ix_user_activity_logs_cache_status", "user_activity_logs", ["cache_status"])


def downgrade() -> None:
    op.drop_index("ix_user_activity_logs_cache_status", table_name="user_activity_logs")
    op.drop_column("user_activity_logs", "cost_saved_usd")
    op.drop_column("user_activity_logs", "cache_status")
    op.drop_column("model_groups", "cache_scope")
    op.drop_column("model_groups", "cache_enabled")
