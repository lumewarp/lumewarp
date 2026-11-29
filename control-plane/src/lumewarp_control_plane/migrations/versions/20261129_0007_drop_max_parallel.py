"""drop max_parallel

Revision ID: 0007
Revises: 0006

The gateway no longer enforces a concurrency limit, so the control plane stops storing
one. This revision drops the three positive-value CHECK constraints and the
`max_parallel` columns of `zone_limits`, `zone_member_defaults` and `api_keys`.

A row that existed only to carry that column must not survive as an empty row, because
the API deletes a limit row whose values are all NULL. After the columns are gone, the
revision deletes `zone_limits` rows whose rpm, tpm and budget are all NULL and
`zone_member_defaults` rows with neither rpm nor tpm; every other row keeps its values.

Downgrades are not supported (restore a database backup instead).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_zone_limits_parallel_positive"), "zone_limits", type_="check")
    op.drop_constraint(
        op.f("ck_zone_member_defaults_parallel_positive"),
        "zone_member_defaults",
        type_="check",
    )
    op.drop_constraint(op.f("ck_api_keys_parallel_positive"), "api_keys", type_="check")
    op.drop_column("zone_limits", "max_parallel")
    op.drop_column("zone_member_defaults", "max_parallel")
    op.drop_column("api_keys", "max_parallel")
    op.execute(
        "DELETE FROM zone_limits"
        " WHERE rpm_limit IS NULL AND tpm_limit IS NULL AND budget_nano_usd IS NULL"
    )
    op.execute("DELETE FROM zone_member_defaults WHERE rpm_limit IS NULL AND tpm_limit IS NULL")


def downgrade() -> None:
    """Downgrades are not supported: restore a database backup instead."""
    raise NotImplementedError("restore a database backup")
