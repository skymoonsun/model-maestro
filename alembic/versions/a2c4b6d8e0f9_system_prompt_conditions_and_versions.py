"""system prompt conditions and version history

``system_prompts.conditions`` is a second filter on top of a prompt's scope
(NULL = the prompt always applies, as before). ``system_prompts.version``
numbers its content, and ``system_prompt_versions`` keeps one snapshot per
change so that an earlier version can be read and restored.

Every prompt that already exists gets its current content recorded as
version 1, so the first edit after this migration cannot lose the original.

Revision ID: a2c4b6d8e0f9
Revises: f0a2c4b6d8e7
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = 'a2c4b6d8e0f9'
down_revision = 'f0a2c4b6d8e7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("system_prompts", sa.Column("conditions", postgresql.JSONB(), nullable=True))
    op.add_column(
        "system_prompts",
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )

    op.create_table(
        "system_prompt_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("prompt_id", sa.Integer(),
                  sa.ForeignKey("system_prompts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("scope_type", sa.String(length=20), nullable=False),
        sa.Column("scope_value", sa.String(length=255), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("conditions", postgresql.JSONB(), nullable=True),
        sa.Column("change_note", sa.String(length=255), nullable=True),
        sa.Column("created_by", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("prompt_id", "version", name="uq_system_prompt_versions_prompt_version"),
    )
    op.create_index("ix_system_prompt_versions_id", "system_prompt_versions", ["id"])
    op.create_index("ix_system_prompt_versions_prompt_id", "system_prompt_versions", ["prompt_id"])

    op.execute(
        "INSERT INTO system_prompt_versions "
        "(prompt_id, version, scope_type, scope_value, prompt, priority, description, is_active, "
        " conditions, change_note, created_at) "
        "SELECT id, 1, scope_type, scope_value, prompt, COALESCE(priority, 0), description, is_active, "
        "       NULL, 'imported', COALESCE(updated_at, created_at, now()) "
        "FROM system_prompts"
    )


def downgrade() -> None:
    op.drop_index("ix_system_prompt_versions_prompt_id", table_name="system_prompt_versions")
    op.drop_index("ix_system_prompt_versions_id", table_name="system_prompt_versions")
    op.drop_table("system_prompt_versions")
    op.drop_column("system_prompts", "version")
    op.drop_column("system_prompts", "conditions")
