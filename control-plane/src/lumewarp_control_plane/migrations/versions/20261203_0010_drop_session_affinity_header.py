"""drop the router's session affinity header

Revision ID: 0010
Revises: 0009

The gateway reads `x-lumewarp-session-id` and any `x-session-id` or `x-<name>-session-id`
request header as a session id, so the per-router header is gone. A stored header of that
shape is still read; any other stored header stops being read. Routers and their
`session_affinity` switch are kept.

Downgrades are not supported (restore a database backup instead).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_routers_session_affinity_header_format"), "routers", type_="check")
    op.drop_constraint(op.f("ck_routers_session_affinity_header_iff"), "routers", type_="check")
    op.drop_column("routers", "session_affinity_header")


def downgrade() -> None:
    """Downgrades are not supported: restore a database backup instead."""
    raise NotImplementedError("restore a database backup")
