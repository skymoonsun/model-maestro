"""redact node secrets in audit_logs

update_node used to copy the whole change-set into audit_logs.details,
including api_key, AWS credentials, OAuth tokens and auth headers. New rows
are redacted by the application; this masks the rows written before that.

One-way: the original values are not kept, so downgrade is a no-op. The
secrets themselves still live on the node rows.

Revision ID: e9a1c5d7b3f2
Revises: d4e5f6a7b8c9
Create Date: 2026-11-27 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


# revision identifiers, used by Alembic.
revision = 'e9a1c5d7b3f2'
down_revision = 'd4e5f6a7b8c9'
branch_labels = None
depends_on = None

# Kept in the migration (not imported from app.node_redaction) so the
# migration keeps meaning what it meant when it was written.
_MASK = "••••••••"
_SECRET_FIELDS = ("api_key", "aws_secret_key", "aws_session_token", "oauth_tokens")
_SENSITIVE_HEADER_NAMES = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "xi-api-key",
    "api-key",
    "x-goog-api-key",
})
_SENSITIVE_HEADER_MARKERS = (
    "token", "secret", "password", "apikey", "api-key", "api_key", "auth", "session", "cookie",
)


def _is_sensitive_header(name) -> bool:
    lowered = str(name).strip().lower()
    return lowered in _SENSITIVE_HEADER_NAMES or any(m in lowered for m in _SENSITIVE_HEADER_MARKERS)


def redact_details(details):
    """Return (redacted_details, changed) for one audit row's details value."""
    if not isinstance(details, dict):
        return details, False
    redacted = dict(details)
    changed = False
    for field in _SECRET_FIELDS:
        if redacted.get(field) is not None and redacted[field] != _MASK:
            redacted[field] = _MASK
            changed = True
    headers = redacted.get("headers")
    if isinstance(headers, dict):
        masked = {k: (_MASK if v and _is_sensitive_header(k) else v) for k, v in headers.items()}
        if masked != headers:
            redacted["headers"] = masked
            changed = True
    return redacted, changed


def upgrade() -> None:
    bind = op.get_bind()
    audit_logs = sa.table(
        "audit_logs",
        sa.column("id", sa.Integer),
        sa.column("entity_type", sa.String),
        sa.column("details", JSONB),
    )
    rows = bind.execute(
        sa.select(audit_logs.c.id, audit_logs.c.details).where(
            audit_logs.c.entity_type == "node",
            audit_logs.c.details.isnot(None),
        )
    ).fetchall()
    for row_id, details in rows:
        redacted, changed = redact_details(details)
        if changed:
            bind.execute(
                audit_logs.update().where(audit_logs.c.id == row_id).values(details=redacted)
            )


def downgrade() -> None:
    pass
