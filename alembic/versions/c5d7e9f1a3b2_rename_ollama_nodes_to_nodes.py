"""rename ollama_nodes to nodes

The table has long held more than Ollama servers (vLLM, Bedrock, Cursor,
Antigravity nodes).

PostgreSQL keeps foreign keys and indexes attached to the table itself, so
they follow the rename; the old constraint / index / sequence names
(ollama_nodes_pkey, ollama_nodes_id_seq, ...) stay as they are, which is
cosmetic.

Revision ID: c5d7e9f1a3b2
Revises: b4c6d8e0f2a1
Create Date: 2026-11-27 00:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = 'c5d7e9f1a3b2'
down_revision = 'b4c6d8e0f2a1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.rename_table("ollama_nodes", "nodes")


def downgrade() -> None:
    op.rename_table("nodes", "ollama_nodes")
