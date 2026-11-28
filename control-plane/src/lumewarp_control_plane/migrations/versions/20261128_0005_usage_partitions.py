"""partition usage_events and add the hourly usage_rollup

Revision ID: 0005
Revises: 0004

Rebuilds `usage_events` as a daily range-partitioned table on `ts` and adds
`usage_rollup`, the UTC-hour aggregate every usage read path can sum instead of scanning
detail. Existing rows are copied and the identity sequence continues after the largest
copied id, so post-upgrade ids do not repeat.

The copy runs in one transaction: it holds the whole table for the duration and needs about
twice the table's size in free disk space, so schedule a maintenance window (the operations
manual will document it).

Partitioning rules:
- The primary key is `(id, ts)` and the unique request key `(request_id, ts)`: Postgres
  requires every unique constraint to include the partition key. A replay keeps its `ts`,
  so dedupe is unchanged for an honest replay.
- Existing index and constraint names are kept; the old table's copies are renamed with an
  `_old` suffix first.
- There is no `DEFAULT` partition on purpose. Late events inside retention get a partition
  created on demand, and older events are dropped; a default partition would have to be
  scanned for every attach and would collect rows in a partition retention can never drop.
- Partitions cover every day that already holds rows plus today +/- 7 days (UTC); the
  control plane keeps that window topped up at startup and daily.

`usage_rollup` is not partitioned: one row per distinct dimension set per UTC hour keeps it
much smaller than detail, and reads always bound it by `bucket_start`. Its dimensions are
exactly what `/usage`, the leaderboard and org usage group or filter by; `dims_hash` is the
sha256 of the canonical dimension tuple (see `usage/partitions.py`) and is the upsert key
together with `bucket_start`. The fixed log-scale latency histogram lives in
`latency_hist`; its bucket boundaries are copied below from `usage/partitions.py` so this
migration never imports application code that may change later.

Downgrades are not supported (restore a database backup instead).
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Copied from `lumewarp_control_plane.usage.partitions`: the order defines `dims_hash`.
_ROLLUP_DIMENSIONS: tuple[str, ...] = (
    "zone",
    "team_id",
    "key_id",
    "owner_kind",
    "owner_id",
    "kind",
    "endpoint",
    "model_type",
    "target",
    "method",
    "tool",
    "requested",
    "model",
    "upstream_model",
    "alias",
    "router",
    "model_id",
    "alias_id",
    "router_id",
    "status_class",
    "outcome",
    "fallback",
)
# Copied from `lumewarp_control_plane.usage.partitions`: upper duration bounds in ms.
_LATENCY_HIST_BUCKETS_MS: tuple[int, ...] = (
    4,
    8,
    16,
    32,
    64,
    128,
    256,
    512,
    1024,
    2048,
    4096,
    8192,
    16384,
    32768,
    65536,
    131072,
    262144,
    524288,
    1048576,
)

_EVENT_COLUMNS = (
    "id",
    "request_id",
    "gateway_id",
    "ts",
    "started_at",
    "received_at",
    "key_id",
    "team_id",
    "zone",
    "owner_kind",
    "owner_id",
    "requested",
    "model",
    "alias",
    "router",
    "upstream",
    "upstream_model",
    "fallback",
    "attempts",
    "kind",
    "target",
    "method",
    "tool",
    "model_id",
    "alias_id",
    "router_id",
    "audio_ms",
    "error_code",
    "ttft_ms",
    "endpoint",
    "status",
    "stream",
    "prompt_tokens",
    "completion_tokens",
    "cost_nano_usd",
    "cost_known",
    "duration_ms",
    "config_version",
    "usage_state",
    "outcome",
)
_EVENT_INDEXES = (
    "ix_usage_events_alias_id_ts",
    "ix_usage_events_key_ts",
    "ix_usage_events_kind_ts",
    "ix_usage_events_model_id_ts",
    "ix_usage_events_model_ts",
    "ix_usage_events_owner_ts",
    "ix_usage_events_router_id_ts",
    "ix_usage_events_team_model_id_ts",
    "ix_usage_events_team_ts",
    "ix_usage_events_ts",
    "ix_usage_events_upstream_model_ts",
)
_EVENT_CHECKS = (
    "ck_usage_events_traffic_kind",
    "ck_usage_events_request_outcome",
    "ck_usage_events_key_owner_kind",
    "ck_usage_events_usage_state",
    "ck_usage_events_attempts_nonneg",
    "ck_usage_events_nonneg",
)

_MODEL_TYPE_SQL = """CASE endpoint
        WHEN 'chat_completions' THEN 'llm'
        WHEN 'completions' THEN 'llm'
        WHEN 'responses' THEN 'llm'
        WHEN 'embeddings' THEN 'embedding'
        WHEN 'audio_transcriptions' THEN 'transcription'
        WHEN 'audio_translations' THEN 'transcription'
        WHEN 'decisions' THEN 'decision'
        WHEN 'systemone' THEN 'decision'
    END"""
_STATUS_CLASS_SQL = """CASE
        WHEN status BETWEEN 200 AND 299 THEN '2xx'
        WHEN status BETWEEN 400 AND 499 THEN '4xx'
        WHEN status BETWEEN 500 AND 599 THEN '5xx'
        ELSE 'other'
    END"""


def _partition_name(day: date) -> str:
    return f"usage_events_p{day:%Y%m%d}"


def _utc_date(value: datetime) -> date:
    return (value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)).date()


def _canonical_text(expression: str, *, nullable: bool = False) -> str:
    """Length-prefixed text of one dimension; NULL is `-;`.

    The same encoding is `usage.partitions.rollup_dims_key` in Python:
    a non-null value is `<length>;<value>;`, so no value can imitate a separator.
    """
    if nullable:
        return (
            f"CASE WHEN ({expression}) IS NULL THEN '-;' ELSE"
            f" length(({expression})::text)::text || ';' || ({expression})::text || ';' END"
        )
    return f"length(({expression})::text)::text || ';' || ({expression})::text || ';'"


def _canonical_bool(expression: str) -> str:
    return f"CASE WHEN ({expression}) THEN '4;true;' ELSE '5;false;' END"


def _dims_hash_sql() -> str:
    expressions = {
        "zone": _canonical_text("zone"),
        "team_id": _canonical_text("team_id"),
        "key_id": _canonical_text("key_id"),
        "owner_kind": _canonical_text("owner_kind"),
        "owner_id": _canonical_text("owner_id"),
        "kind": _canonical_text("kind"),
        "endpoint": _canonical_text("endpoint"),
        "model_type": _canonical_text(f"({_MODEL_TYPE_SQL})", nullable=True),
        "target": _canonical_text("target"),
        "method": _canonical_text("method"),
        "tool": _canonical_text("tool"),
        "requested": _canonical_text("requested"),
        "model": _canonical_text("model"),
        "upstream_model": _canonical_text("upstream_model"),
        "alias": _canonical_text("alias"),
        "router": _canonical_text("router"),
        "model_id": _canonical_text("model_id", nullable=True),
        "alias_id": _canonical_text("alias_id", nullable=True),
        "router_id": _canonical_text("router_id", nullable=True),
        "status_class": _canonical_text(f"({_STATUS_CLASS_SQL})"),
        "outcome": _canonical_text("outcome"),
        "fallback": _canonical_bool("fallback"),
    }
    parts = ", ".join(expressions[name] for name in _ROLLUP_DIMENSIONS)
    return f"sha256(convert_to(concat({parts}), 'UTF8'))"


def _latency_hist_sql(column: str) -> str:
    parts = []
    previous = None
    for bound in _LATENCY_HIST_BUCKETS_MS:
        condition = f"{column} <= {bound}"
        if previous is not None:
            condition = f"{column} > {previous} AND {condition}"
        parts.append(f"count(*) FILTER (WHERE {column} IS NOT NULL AND {condition})")
        previous = bound
    parts.append(f"count(*) FILTER (WHERE {column} IS NOT NULL AND {column} > {previous})")
    return "ARRAY[" + ", ".join(parts) + "]::bigint[]"


def _create_partitions(first: date, last: date) -> None:
    day = first
    while day <= last:
        end = day + timedelta(days=1)
        op.execute(
            sa.text(
                f'CREATE TABLE "{_partition_name(day)}" PARTITION OF usage_events_new'
                f" FOR VALUES FROM ('{day.isoformat()} 00:00:00+00')"
                f" TO ('{end.isoformat()} 00:00:00+00')"
            )
        )
        day = end


def upgrade() -> None:
    bind = op.get_bind()

    # --- move the old table's schema-global names out of the way -------------------------
    op.execute("ALTER TABLE usage_events RENAME TO usage_events_old")
    for constraint in (
        "pk_usage_events",
        "uq_usage_events_request_id",
        *_EVENT_CHECKS,
    ):
        op.execute(
            f'ALTER TABLE usage_events_old RENAME CONSTRAINT "{constraint}" TO "{constraint}_old"'
        )
    for index in _EVENT_INDEXES:
        op.execute(f'ALTER INDEX "{index}" RENAME TO "{index}_old"')
    old_sequence = bind.execute(
        sa.text("SELECT pg_get_serial_sequence('usage_events_old', 'id')")
    ).scalar_one()
    op.execute(f"ALTER SEQUENCE {old_sequence} RENAME TO usage_events_old_id_seq")

    # --- the partitioned replacement -----------------------------------------------------
    op.create_table(
        "usage_events_new",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.String(length=100), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("zone", sa.String(length=64), nullable=False),
        sa.Column(
            "owner_kind",
            sa.Enum(
                "user",
                "service_account",
                name="key_owner_kind",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("requested", sa.String(length=400), nullable=False),
        sa.Column("model", sa.String(length=400), nullable=False),
        sa.Column("alias", sa.String(length=400), server_default="", nullable=False),
        sa.Column("router", sa.String(length=400), server_default="", nullable=False),
        sa.Column("upstream", sa.String(length=200), server_default="", nullable=False),
        sa.Column("upstream_model", sa.String(length=400), server_default="", nullable=False),
        sa.Column("fallback", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("attempts", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "llm",
                "mcp",
                "a2a",
                name="traffic_kind",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            server_default="llm",
            nullable=False,
        ),
        sa.Column("target", sa.String(length=200), server_default="", nullable=False),
        sa.Column("method", sa.String(length=128), server_default="", nullable=False),
        sa.Column("tool", sa.String(length=400), server_default="", nullable=False),
        sa.Column("model_id", sa.Uuid(), nullable=True),
        sa.Column("alias_id", sa.Uuid(), nullable=True),
        sa.Column("router_id", sa.Uuid(), nullable=True),
        sa.Column("audio_ms", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("ttft_ms", sa.Integer(), nullable=True),
        sa.Column("endpoint", sa.String(length=64), nullable=False),
        sa.Column("status", sa.SmallInteger(), nullable=False),
        sa.Column("stream", sa.Boolean(), nullable=False),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=False),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_nano_usd", sa.BigInteger(), nullable=False),
        sa.Column("cost_known", sa.Boolean(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("config_version", sa.BigInteger(), nullable=False),
        sa.Column(
            "usage_state",
            sa.Enum(
                "unspecified",
                "reported",
                "missing",
                "partial",
                "invalid",
                name="usage_state",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "outcome",
            sa.Enum(
                "unspecified",
                "completed",
                "client_cancelled",
                "upstream_error",
                "rejected",
                name="request_outcome",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('llm', 'mcp', 'a2a')", name=op.f("ck_usage_events_traffic_kind")
        ),
        sa.CheckConstraint(
            "outcome IN ('unspecified', 'completed', 'client_cancelled', 'upstream_error', 'rejected')",
            name=op.f("ck_usage_events_request_outcome"),
        ),
        sa.CheckConstraint(
            "owner_kind IN ('user', 'service_account')", name=op.f("ck_usage_events_key_owner_kind")
        ),
        sa.CheckConstraint(
            "usage_state IN ('unspecified', 'reported', 'missing', 'partial', 'invalid')",
            name=op.f("ck_usage_events_usage_state"),
        ),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_usage_events_attempts_nonneg")),
        sa.CheckConstraint(
            "prompt_tokens >= 0 AND completion_tokens >= 0 AND audio_ms >= 0 AND cost_nano_usd >= 0",
            name=op.f("ck_usage_events_nonneg"),
        ),
        sa.PrimaryKeyConstraint("id", "ts", name=op.f("pk_usage_events")),
        sa.UniqueConstraint("request_id", "ts", name=op.f("uq_usage_events_request_id")),
        postgresql_partition_by="RANGE (ts)",
    )
    op.create_index(
        "ix_usage_events_alias_id_ts",
        "usage_events_new",
        ["alias_id", "ts"],
        unique=False,
        postgresql_where=sa.text("alias_id IS NOT NULL"),
    )
    op.create_index("ix_usage_events_key_ts", "usage_events_new", ["key_id", "ts"], unique=False)
    op.create_index("ix_usage_events_kind_ts", "usage_events_new", ["kind", "ts"], unique=False)
    op.create_index(
        "ix_usage_events_model_id_ts", "usage_events_new", ["model_id", "ts"], unique=False
    )
    op.create_index("ix_usage_events_model_ts", "usage_events_new", ["model", "ts"], unique=False)
    op.create_index(
        "ix_usage_events_owner_ts", "usage_events_new", ["owner_id", "ts"], unique=False
    )
    op.create_index(
        "ix_usage_events_router_id_ts",
        "usage_events_new",
        ["router_id", "ts"],
        unique=False,
        postgresql_where=sa.text("router_id IS NOT NULL"),
    )
    op.create_index(
        "ix_usage_events_team_model_id_ts",
        "usage_events_new",
        ["team_id", "model_id", "ts"],
        unique=False,
    )
    op.create_index("ix_usage_events_team_ts", "usage_events_new", ["team_id", "ts"], unique=False)
    op.create_index("ix_usage_events_ts", "usage_events_new", ["ts"], unique=False)
    op.create_index(
        "ix_usage_events_upstream_model_ts",
        "usage_events_new",
        ["upstream_model", "ts"],
        unique=False,
    )
    # Dedupe looks a request id up in one day's partition; the per-partition index covers it.
    op.create_index(
        "ix_usage_events_ts_request_id",
        "usage_events_new",
        ["ts", "request_id"],
        unique=False,
    )

    # --- partitions: existing rows, plus the rolling window ------------------------------
    min_ts, max_ts = bind.execute(sa.text("SELECT min(ts), max(ts) FROM usage_events_old")).one()
    today = datetime.now(UTC).date()
    first = min(today - timedelta(days=7), _utc_date(min_ts) if min_ts else today)
    last = max(today + timedelta(days=7), _utc_date(max_ts) if max_ts else today)
    _create_partitions(first, last)

    # --- copy, keep the id sequence increasing -------------------------------------------
    columns = ", ".join(f'"{column}"' for column in _EVENT_COLUMNS)
    op.execute(
        sa.text(f"INSERT INTO usage_events_new ({columns}) SELECT {columns} FROM usage_events_old")
    )
    new_sequence = bind.execute(
        sa.text("SELECT pg_get_serial_sequence('usage_events_new', 'id')")
    ).scalar_one()
    max_id = bind.execute(sa.text("SELECT max(id) FROM usage_events_new")).scalar_one()
    if max_id is None:
        op.execute(f"SELECT setval('{new_sequence}', 1, false)")
    else:
        op.execute(f"SELECT setval('{new_sequence}', {max_id}, true)")
    op.execute("DROP TABLE usage_events_old")
    op.execute("ALTER TABLE usage_events_new RENAME TO usage_events")
    op.execute(f"ALTER SEQUENCE {new_sequence} RENAME TO usage_events_id_seq")

    # --- the hourly rollup ---------------------------------------------------------------
    op.create_table(
        "usage_rollup",
        sa.Column("bucket_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dims_hash", sa.LargeBinary(length=32), nullable=False),
        sa.Column("zone", sa.String(length=64), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column(
            "owner_kind",
            sa.Enum(
                "user",
                "service_account",
                name="key_owner_kind",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "llm",
                "mcp",
                "a2a",
                name="traffic_kind",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("endpoint", sa.String(length=64), nullable=False),
        sa.Column(
            "model_type",
            sa.Enum(
                "llm",
                "embedding",
                "transcription",
                "decision",
                name="model_type",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("target", sa.String(length=200), server_default="", nullable=False),
        sa.Column("method", sa.String(length=128), server_default="", nullable=False),
        sa.Column("tool", sa.String(length=400), server_default="", nullable=False),
        sa.Column("requested", sa.String(length=400), nullable=False),
        sa.Column("model", sa.String(length=400), nullable=False),
        sa.Column("upstream_model", sa.String(length=400), server_default="", nullable=False),
        sa.Column("alias", sa.String(length=400), server_default="", nullable=False),
        sa.Column("router", sa.String(length=400), server_default="", nullable=False),
        sa.Column("model_id", sa.Uuid(), nullable=True),
        sa.Column("alias_id", sa.Uuid(), nullable=True),
        sa.Column("router_id", sa.Uuid(), nullable=True),
        sa.Column("status_class", sa.String(length=16), nullable=False),
        sa.Column(
            "outcome",
            sa.Enum(
                "unspecified",
                "completed",
                "client_cancelled",
                "upstream_error",
                "rejected",
                name="request_outcome",
                native_enum=False,
                create_constraint=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("fallback", sa.Boolean(), nullable=False),
        sa.Column("request_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("error_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("prompt_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("completion_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("audio_ms", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("cost_nano_usd", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("unknown_cost_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("duration_sum_ms", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("ttft_sum_ms", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("ttft_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("fallback_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("retried_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("latency_hist", postgresql.ARRAY(sa.BigInteger()), nullable=False),
        sa.CheckConstraint(
            "kind IN ('llm', 'mcp', 'a2a')", name=op.f("ck_usage_rollup_traffic_kind")
        ),
        sa.CheckConstraint(
            "outcome IN ('unspecified', 'completed', 'client_cancelled', 'upstream_error', 'rejected')",
            name=op.f("ck_usage_rollup_request_outcome"),
        ),
        sa.CheckConstraint(
            "owner_kind IN ('user', 'service_account')",
            name=op.f("ck_usage_rollup_key_owner_kind"),
        ),
        sa.CheckConstraint(
            "model_type IN ('llm', 'embedding', 'transcription', 'decision')",
            name=op.f("ck_usage_rollup_model_type"),
        ),
        sa.CheckConstraint(
            "status_class IN ('2xx', '4xx', '5xx', 'other')",
            name=op.f("ck_usage_rollup_status_class"),
        ),
        sa.CheckConstraint(
            "request_count >= 0 AND error_count >= 0 AND prompt_tokens >= 0"
            " AND completion_tokens >= 0 AND audio_ms >= 0 AND cost_nano_usd >= 0"
            " AND unknown_cost_count >= 0 AND duration_sum_ms >= 0 AND ttft_sum_ms >= 0"
            " AND ttft_count >= 0 AND fallback_count >= 0 AND retried_count >= 0",
            name=op.f("ck_usage_rollup_nonneg"),
        ),
        sa.CheckConstraint(
            "octet_length(dims_hash) = 32", name=op.f("ck_usage_rollup_dims_hash_len")
        ),
        sa.PrimaryKeyConstraint("bucket_start", "dims_hash", name=op.f("pk_usage_rollup")),
    )
    op.create_index(
        "ix_usage_rollup_team_bucket", "usage_rollup", ["team_id", "bucket_start"], unique=False
    )
    op.create_index(
        "ix_usage_rollup_key_bucket", "usage_rollup", ["key_id", "bucket_start"], unique=False
    )
    op.create_index(
        "ix_usage_rollup_owner_bucket", "usage_rollup", ["owner_id", "bucket_start"], unique=False
    )
    op.create_index(
        "ix_usage_rollup_requested_bucket",
        "usage_rollup",
        ["requested", "bucket_start"],
        unique=False,
    )
    op.create_index(
        "ix_usage_rollup_model_bucket", "usage_rollup", ["model", "bucket_start"], unique=False
    )
    op.create_index(
        "ix_usage_rollup_zone_bucket", "usage_rollup", ["zone", "bucket_start"], unique=False
    )

    dim_columns = (
        "zone",
        "team_id",
        "key_id",
        "owner_kind",
        "owner_id",
        "kind",
        "endpoint",
        "model_type",
        "target",
        "method",
        "tool",
        "requested",
        "model",
        "upstream_model",
        "alias",
        "router",
        "model_id",
        "alias_id",
        "router_id",
        "status_class",
        "outcome",
        "fallback",
    )
    dim_select = ", ".join(
        f"{_MODEL_TYPE_SQL} AS model_type"
        if name == "model_type"
        else f"{_STATUS_CLASS_SQL} AS status_class"
        if name == "status_class"
        else name
        for name in dim_columns
    )
    op.execute(
        sa.text(
            f"""
            INSERT INTO usage_rollup (
                bucket_start, dims_hash, {", ".join(dim_columns)},
                request_count, error_count, prompt_tokens, completion_tokens, audio_ms,
                cost_nano_usd, unknown_cost_count, duration_sum_ms, ttft_sum_ms,
                ttft_count, fallback_count, retried_count, latency_hist
            )
            SELECT
                date_trunc('hour', ts, 'UTC') AS bucket_start,
                {_dims_hash_sql()} AS dims_hash,
                {dim_select},
                count(*) AS request_count,
                count(*) FILTER (
                    WHERE outcome IN ('upstream_error', 'rejected')
                       OR (status >= 400 AND outcome <> 'client_cancelled')
                ) AS error_count,
                coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                coalesce(sum(completion_tokens), 0) AS completion_tokens,
                coalesce(sum(audio_ms), 0) AS audio_ms,
                coalesce(sum(cost_nano_usd), 0) AS cost_nano_usd,
                count(*) FILTER (WHERE NOT cost_known) AS unknown_cost_count,
                coalesce(sum(duration_ms), 0) AS duration_sum_ms,
                coalesce(sum(ttft_ms), 0) AS ttft_sum_ms,
                count(ttft_ms) AS ttft_count,
                count(*) FILTER (WHERE fallback) AS fallback_count,
                count(*) FILTER (WHERE attempts > 1) AS retried_count,
                {_latency_hist_sql("duration_ms")} AS latency_hist
            FROM usage_events
            GROUP BY bucket_start, {", ".join(dim_columns)}
            """
        )
    )


def downgrade() -> None:
    """Downgrades are not supported: restore a database backup instead."""
    raise NotImplementedError("restore a database backup")
