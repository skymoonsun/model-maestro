"""add credential vault

A ``credentials`` table holds provider secrets encrypted with Fernet
(app/crypto.py). A node can point at one through ``nodes.credential_id``
instead of carrying its own key, so one key can serve several nodes and be
replaced in one place.

``nodes.service_key`` records which catalog service (app/ai_services.py) a
node belongs to. It is filled in for the node types that map to exactly one
service; an ``openai`` node can be any OpenAI-compatible provider, so it is
left unset.

Existing nodes are not touched otherwise: a node without a credential keeps
using the secrets stored on its own row.

Downgrading drops the stored credentials. Nodes that relied on one have no
key afterwards and must be given one again.

Revision ID: d6e8f0a2c4b3
Revises: c5d7e9f1a3b2
Create Date: 2026-11-27 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd6e8f0a2c4b3'
down_revision = 'c5d7e9f1a3b2'
branch_labels = None
depends_on = None

# Node types that correspond to exactly one catalog service.
_ONE_TO_ONE_TYPES = ("ollama", "vllm", "antigravity", "bedrock", "cursor")


def upgrade() -> None:
    op.create_table(
        "credentials",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=60), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("service_key", sa.String(length=50), nullable=False),
        sa.Column("secret_encrypted", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_credentials_id", "credentials", ["id"])
    op.create_index("ix_credentials_slug", "credentials", ["slug"], unique=True)
    op.create_index("ix_credentials_service_key", "credentials", ["service_key"])

    op.add_column("nodes", sa.Column("service_key", sa.String(length=50), nullable=True))
    op.add_column("nodes", sa.Column("credential_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_nodes_credential_id", "nodes", "credentials", ["credential_id"], ["id"]
    )
    op.create_index("ix_nodes_credential_id", "nodes", ["credential_id"])

    types = ", ".join(f"'{t}'" for t in _ONE_TO_ONE_TYPES)
    op.execute(
        f"UPDATE nodes SET service_key = node_type "
        f"WHERE service_key IS NULL AND node_type IN ({types})"
    )


def downgrade() -> None:
    op.drop_index("ix_nodes_credential_id", table_name="nodes")
    op.drop_constraint("fk_nodes_credential_id", "nodes", type_="foreignkey")
    op.drop_column("nodes", "credential_id")
    op.drop_column("nodes", "service_key")

    op.drop_index("ix_credentials_service_key", table_name="credentials")
    op.drop_index("ix_credentials_slug", table_name="credentials")
    op.drop_index("ix_credentials_id", table_name="credentials")
    op.drop_table("credentials")
