"""add sign-in accounts to users

A user row gains what it takes to sign in (app/services/account_service.py):

- ``role``: ``user`` or ``admin``. Everyone starts as ``user``; the first
  admin is created at startup from ADMIN_USERNAME / ADMIN_PASSWORD, or made
  one through the admin API with ADMIN_TOKEN.
- ``hashed_password``: NULL until a password is set.
- ``session_version``: raised to end the sign-in sessions issued so far.

API keys are untouched: every existing key keeps working.

Revision ID: d0f2b4c6e8a7
Revises: c8e0a2b4d6f5
Create Date: 2026-11-28 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd0f2b4c6e8a7'
down_revision = 'c8e0a2b4d6f5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("role", sa.String(length=20), nullable=False, server_default="user"))
    op.add_column("users", sa.Column("hashed_password", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("session_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("users", "session_version")
    op.drop_column("users", "hashed_password")
    op.drop_column("users", "role")
