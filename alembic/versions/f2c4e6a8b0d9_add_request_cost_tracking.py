"""add request cost tracking

Two tables for prices (app/pricing.py) and seven columns on the request log:

- ``model_prices``: what a model costs at a provider, USD per million tokens.
- ``model_price_bindings``: an admin's choice of price for a model on a node.
- ``user_activity_logs``: ``model_group`` (the group a request was addressed
  to), ``node_id`` (the node that served it), ``cached_tokens`` and the cost
  columns. All nullable: rows written before this have none of it, and
  ``POST /admin/costs/reprice`` can only price those whose node is known —
  which older rows are not.

Revision ID: f2c4e6a8b0d9
Revises: e0b2d4f6a8c7
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'f2c4e6a8b0d9'
down_revision = 'e0b2d4f6a8c7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_prices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider_key", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("model_key", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("input_per_1m", sa.Numeric(14, 6), nullable=True),
        sa.Column("output_per_1m", sa.Numeric(14, 6), nullable=True),
        sa.Column("cache_read_per_1m", sa.Numeric(14, 6), nullable=True),
        sa.Column("cache_write_per_1m", sa.Numeric(14, 6), nullable=True),
        sa.Column("billing_mode", sa.String(length=16), nullable=False, server_default="usage"),
        sa.Column("source", sa.String(length=32), nullable=False, server_default="manual"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("provider_key", "model_key", name="uq_model_prices_provider_model"),
    )
    op.create_index("ix_model_prices_id", "model_prices", ["id"])
    op.create_index("ix_model_prices_model_key", "model_prices", ["model_key"])

    op.create_table(
        "model_price_bindings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("node_id", sa.Integer(), sa.ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model_name", sa.String(length=255), nullable=False),
        sa.Column("price_id", sa.Integer(), sa.ForeignKey("model_prices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("node_id", "model_name", name="uq_model_price_bindings_node_model"),
    )
    op.create_index("ix_model_price_bindings_id", "model_price_bindings", ["id"])
    op.create_index("ix_model_price_bindings_price_id", "model_price_bindings", ["price_id"])

    op.add_column("user_activity_logs", sa.Column("model_group", sa.String(length=255), nullable=True))
    op.add_column("user_activity_logs", sa.Column("node_id", sa.Integer(), nullable=True))
    op.add_column("user_activity_logs", sa.Column("cached_tokens", sa.Integer(), nullable=True))
    op.add_column("user_activity_logs", sa.Column("cost_usd", sa.Numeric(16, 8), nullable=True))
    op.add_column("user_activity_logs", sa.Column("price_input_per_1m", sa.Numeric(14, 6), nullable=True))
    op.add_column("user_activity_logs", sa.Column("price_output_per_1m", sa.Numeric(14, 6), nullable=True))
    op.add_column("user_activity_logs", sa.Column("billing_mode", sa.String(length=16), nullable=True))
    op.create_foreign_key(
        "fk_user_activity_logs_node_id", "user_activity_logs", "nodes", ["node_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_user_activity_logs_model_group", "user_activity_logs", ["model_group"])
    op.create_index("ix_user_activity_logs_node_id", "user_activity_logs", ["node_id"])


def downgrade() -> None:
    op.drop_index("ix_user_activity_logs_node_id", table_name="user_activity_logs")
    op.drop_index("ix_user_activity_logs_model_group", table_name="user_activity_logs")
    op.drop_constraint("fk_user_activity_logs_node_id", "user_activity_logs", type_="foreignkey")
    for column in ("billing_mode", "price_output_per_1m", "price_input_per_1m", "cost_usd",
                   "cached_tokens", "node_id", "model_group"):
        op.drop_column("user_activity_logs", column)

    op.drop_index("ix_model_price_bindings_price_id", table_name="model_price_bindings")
    op.drop_index("ix_model_price_bindings_id", table_name="model_price_bindings")
    op.drop_table("model_price_bindings")
    op.drop_index("ix_model_prices_model_key", table_name="model_prices")
    op.drop_index("ix_model_prices_id", table_name="model_prices")
    op.drop_table("model_prices")
