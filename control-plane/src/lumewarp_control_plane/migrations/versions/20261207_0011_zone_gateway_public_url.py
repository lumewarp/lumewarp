"""add zones.gateway_public_url

Revision ID: 0011
Revises: 0010

Adds the nullable `zones.gateway_public_url` column: the gateway base URL users call for
this zone, shown in the Admin UI's connect snippets (NULL = unknown). Existing zone rows
keep NULL and need no backfill.

Downgrades are not supported (restore a database backup instead).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("zones", sa.Column("gateway_public_url", sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrades are not supported: restore a database backup instead."""
    raise NotImplementedError("restore a database backup")
