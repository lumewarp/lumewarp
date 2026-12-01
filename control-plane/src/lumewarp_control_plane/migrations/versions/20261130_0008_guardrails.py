"""guardrails and their attachments; guardrail outcome on usage events

Revision ID: 0008
Revises: 0007

Adds the request-path guardrail model:

- `guardrails`: a WASM `llm-middleware` plugin (settings, timeout, body bound), the mode
  (`enforce`/`monitor`) and what a failed call means (`fail_closed`/`fail_open`). Global,
  like a model group: the same definition is attached in any zone.
- `guardrail_attachments`: one guardrail bound to exactly one scope in one zone — an org,
  a team, a key or a catalog name (`org_id`/`team_id`/`key_id`/`name_id`, CHECKed to exactly
  one) — unique per (guardrail, zone, scope). Deleting the guardrail, org, team, key or name
  removes the binding.
- `usage_events.guardrail_action` / `guardrail_name`: the decision that affected an LLM
  request (`denied`, `rewritten`, `monitor_denied`, `error_open`, `error_closed`) and the
  guardrail that produced it; NULL when no guardrail acted. The parent is partitioned, so
  the columns and the CHECK reach every existing and future partition. The CHECK is
  added NOT VALID and validated after this revision's transaction commits, so the scan of
  existing partitions does not hold the lock that blocks usage ingest. `usage_rollup` is
  deliberately unchanged (its dimensions feed `dims_hash`).

Downgrades are not supported (restore a database backup instead).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # `gateway_plugins.kind` gets its fourth value; the check is recreated rather than
    # extended so its name and definition stay in one place.
    op.drop_constraint(op.f("ck_gateway_plugins_plugin_kind"), "gateway_plugins", type_="check")
    op.create_check_constraint(
        op.f("ck_gateway_plugins_plugin_kind"),
        "gateway_plugins",
        "kind IN ('router-strategy', 'upstream-auth', 'a2a-middleware', 'llm-middleware')",
    )

    op.create_table(
        "guardrails",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column(
            "mode",
            sa.Enum(
                "enforce",
                "monitor",
                name="guardrail_mode",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            server_default="enforce",
            nullable=False,
        ),
        sa.Column("plugin", sa.String(length=63), nullable=False),
        sa.Column(
            "params",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("timeout_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "on_error",
            sa.Enum(
                "fail_closed",
                "fail_open",
                name="guardrail_on_error",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            server_default="fail_closed",
            nullable=False,
        ),
        sa.Column("max_body_bytes", sa.Integer(), server_default="4194304", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "mode IN ('enforce', 'monitor')", name=op.f("ck_guardrails_guardrail_mode")
        ),
        sa.CheckConstraint(
            "on_error IN ('fail_closed', 'fail_open')",
            name=op.f("ck_guardrails_guardrail_on_error"),
        ),
        sa.CheckConstraint(
            "timeout_ms BETWEEN 0 AND 2147483647", name=op.f("ck_guardrails_timeout_bound")
        ),
        sa.CheckConstraint(
            "max_body_bytes BETWEEN 1 AND 33554432",
            name=op.f("ck_guardrails_max_body_bytes_range"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_guardrails")),
        sa.UniqueConstraint("name", name=op.f("uq_guardrails_name")),
    )

    op.create_table(
        "guardrail_attachments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("guardrail_id", sa.Uuid(), nullable=False),
        sa.Column("zone", sa.String(length=64), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=True),
        sa.Column("team_id", sa.Uuid(), nullable=True),
        sa.Column("key_id", sa.Uuid(), nullable=True),
        sa.Column("name_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(org_id IS NOT NULL)::int + (team_id IS NOT NULL)::int"
            " + (key_id IS NOT NULL)::int + (name_id IS NOT NULL)::int = 1",
            name=op.f("ck_guardrail_attachments_one_scope"),
        ),
        sa.ForeignKeyConstraint(
            ["guardrail_id"],
            ["guardrails.id"],
            name=op.f("fk_guardrail_attachments_guardrail_id_guardrails"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["zone"],
            ["zones.id"],
            name=op.f("fk_guardrail_attachments_zone_zones"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["orgs.id"],
            name=op.f("fk_guardrail_attachments_org_id_orgs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name=op.f("fk_guardrail_attachments_team_id_teams"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["key_id"],
            ["api_keys.id"],
            name=op.f("fk_guardrail_attachments_key_id_api_keys"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["name_id"],
            ["catalog_names.id"],
            name=op.f("fk_guardrail_attachments_name_id_catalog_names"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_guardrail_attachments")),
    )
    op.create_index(
        op.f("ix_guardrail_attachments_zone"), "guardrail_attachments", ["zone"], unique=False
    )
    op.create_index(
        op.f("ix_guardrail_attachments_guardrail_id"),
        "guardrail_attachments",
        ["guardrail_id"],
        unique=False,
    )
    op.create_index(
        "uq_guardrail_attachments_org",
        "guardrail_attachments",
        ["guardrail_id", "zone", "org_id"],
        unique=True,
        postgresql_where=sa.text("org_id IS NOT NULL"),
    )
    op.create_index(
        "uq_guardrail_attachments_team",
        "guardrail_attachments",
        ["guardrail_id", "zone", "team_id"],
        unique=True,
        postgresql_where=sa.text("team_id IS NOT NULL"),
    )
    op.create_index(
        "uq_guardrail_attachments_key",
        "guardrail_attachments",
        ["guardrail_id", "zone", "key_id"],
        unique=True,
        postgresql_where=sa.text("key_id IS NOT NULL"),
    )
    op.create_index(
        "uq_guardrail_attachments_name",
        "guardrail_attachments",
        ["guardrail_id", "zone", "name_id"],
        unique=True,
        postgresql_where=sa.text("name_id IS NOT NULL"),
    )

    op.add_column("usage_events", sa.Column("guardrail_action", sa.String(length=32)))
    op.add_column("usage_events", sa.Column("guardrail_name", sa.String(length=200)))
    # Adding a CHECK scans every partition, and doing that under the ACCESS EXCLUSIVE lock
    # of ADD CONSTRAINT would stall usage ingest for the whole scan on a large table. The
    # constraint is added NOT VALID (enforced for new rows, no scan), this migration's
    # transaction commits, and VALIDATE then scans under SHARE UPDATE EXCLUSIVE, which lets
    # inserts continue. Every existing row has the new column NULL, so it cannot fail.
    op.execute(
        "ALTER TABLE usage_events ADD CONSTRAINT ck_usage_events_guardrail_action"
        " CHECK (guardrail_action IS NULL OR guardrail_action IN"
        " ('denied', 'rewritten', 'monitor_denied', 'error_open', 'error_closed')) NOT VALID"
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE usage_events VALIDATE CONSTRAINT ck_usage_events_guardrail_action")


def downgrade() -> None:
    """Downgrades are not supported: restore a database backup instead."""
    raise NotImplementedError("restore a database backup")
