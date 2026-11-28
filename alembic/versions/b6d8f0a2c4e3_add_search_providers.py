"""add the web search provider pool

``search_providers`` holds the providers the gateway can ask for a web search
(app/services/search_service.py): their order, quotas with the counters that
go with them, and how the last search went. The API key is encrypted
(app/crypto.py).

Nothing is seeded: without a provider the search endpoint keeps using the
single address from the system settings, as before.

Revision ID: b6d8f0a2c4e3
Revises: a4c6e8b0d2f1
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b6d8f0a2c4e3'
down_revision = 'a4c6e8b0d2f1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "search_providers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("base_url", sa.String(length=500), nullable=True),
        sa.Column("api_key_encrypted", sa.Text(), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("daily_cap", sa.Integer(), nullable=True),
        sa.Column("monthly_cap", sa.Integer(), nullable=True),
        sa.Column("usage_day", sa.String(length=10), nullable=True),
        sa.Column("usage_day_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("usage_month", sa.String(length=7), nullable=True),
        sa.Column("usage_month_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("health_status", sa.String(length=20), nullable=False, server_default="unknown"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("name", name="uq_search_providers_name"),
    )
    op.create_index("ix_search_providers_id", "search_providers", ["id"])


def downgrade() -> None:
    op.drop_index("ix_search_providers_id", table_name="search_providers")
    op.drop_table("search_providers")
