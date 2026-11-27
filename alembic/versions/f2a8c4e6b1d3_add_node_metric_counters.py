"""add request / error / response-time counters to node_load_metrics

node_load_metrics.avg_response_time_ms was never populated: nothing on the
request path recorded per-node results. These columns hold the lifetime
counters that the proxy now updates for every upstream attempt
(NodeLoadMetricRepository.record_request).

Revision ID: f2a8c4e6b1d3
Revises: e9a1c5d7b3f2
Create Date: 2026-11-27 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'f2a8c4e6b1d3'
down_revision = 'e9a1c5d7b3f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'node_load_metrics',
        sa.Column('total_requests', sa.BigInteger(), server_default='0', nullable=False),
    )
    op.add_column(
        'node_load_metrics',
        sa.Column('sum_response_time_ms', sa.BigInteger(), server_default='0', nullable=False),
    )
    op.add_column(
        'node_load_metrics',
        sa.Column('error_count', sa.BigInteger(), server_default='0', nullable=False),
    )
    op.add_column(
        'node_load_metrics',
        sa.Column('last_request_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('node_load_metrics', 'last_request_at')
    op.drop_column('node_load_metrics', 'error_count')
    op.drop_column('node_load_metrics', 'sum_response_time_ms')
    op.drop_column('node_load_metrics', 'total_requests')
