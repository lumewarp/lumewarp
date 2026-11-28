"""gateway config warnings and visible env names

Revision ID: 0006
Revises: 0005

Adds the two status-only columns a gateway's stream mirrors on `gateway_sessions`:

- `config_warnings` (JSONB): the `ConfigWarning {kind, name, reason}` list of the version
  the gateway serves, from `Hello.warnings` and replaced by every `Ack.warnings`.
- `visible_env` (text[]): env var names from `Hello.visible_env` the gateway's process can
  see, never values.

Both default to empty, so existing rows keep their status and need no backfill; a row
whose stream reconnects carries whatever its new Hello sends.

Downgrades are not supported (restore a database backup instead).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "gateway_sessions",
        sa.Column(
            "config_warnings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "gateway_sessions",
        sa.Column(
            "visible_env",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrades are not supported: restore a database backup instead."""
    raise NotImplementedError("restore a database backup")
