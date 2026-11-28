"""allow multiple mappings per display name

A display name could map to exactly one real name. The same client-visible
model is often called differently on different nodes, so the unique index on
``display_name`` becomes a plain index and uniqueness moves to the pair
(``display_name``, ``real_name``).

Existing rows are untouched: one mapping per display name stays valid.

Downgrading needs every display name to have a single mapping again. It
refuses to run otherwise instead of picking which mappings to throw away.

Revision ID: e8f0a2c4b6d5
Revises: d6e8f0a2c4b3
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e8f0a2c4b6d5'
down_revision = 'd6e8f0a2c4b3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_model_mappings_display_name", table_name="model_mappings")
    op.create_index(
        "ix_model_mappings_display_name", "model_mappings", ["display_name"], unique=False
    )
    op.create_unique_constraint(
        "uq_model_mappings_display_real", "model_mappings", ["display_name", "real_name"]
    )


def downgrade() -> None:
    shared = op.get_bind().execute(sa.text(
        "SELECT display_name FROM model_mappings "
        "GROUP BY display_name HAVING count(*) > 1 ORDER BY display_name"
    )).scalars().all()
    if shared:
        raise RuntimeError(
            "Cannot downgrade: these display names have several mappings, which the "
            "older schema cannot hold. Delete the extra mappings first: " + ", ".join(shared)
        )

    op.drop_constraint("uq_model_mappings_display_real", "model_mappings", type_="unique")
    op.drop_index("ix_model_mappings_display_name", table_name="model_mappings")
    op.create_index(
        "ix_model_mappings_display_name", "model_mappings", ["display_name"], unique=True
    )
