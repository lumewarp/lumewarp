"""`usage_rollup` writes: the Python derivation, the batch upsert and a range rebuild.

The dimensions, the measure derivation and the histogram here are the exact semantics of
migration 0005's backfill; that migration copies the constants instead of importing this
module (a migration must not depend on application code that may change). Both are pinned
to the same expected values by `tests/migrations/test_usage_partitions.py` and
`tests/usage/test_rollup.py`.

`usage.ingest` upserts the rollup for newly inserted events in the detail insert's
transaction, so a replay (deduped by the detail insert) never double counts. `rebuild_rollup`
replaces a range from detail: seed-dev uses it after rewriting catalog ids, tests compare
against it, and operations can use it after a manual backfill.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import text

from lumewarp_control_plane.models import RequestOutcome, UsageEvent, UsageRollup
from lumewarp_control_plane.usage.partitions import (
    ENDPOINT_MODEL_TYPES,
    ROLLUP_DIMENSIONS,
    latency_histogram,
    rollup_dims_key,
)

# asyncpg caps one statement at 32767 bind parameters; 37 columns per rollup row.
_UPSERT_CHUNK_ROWS = 800

# One duration per event: every latency measure and the histogram come from it.
_ADDITIVE_MEASURES: tuple[str, ...] = (
    "request_count",
    "error_count",
    "prompt_tokens",
    "completion_tokens",
    "audio_ms",
    "cost_nano_usd",
    "unknown_cost_count",
    "duration_sum_ms",
    "ttft_sum_ms",
    "ttft_count",
    "fallback_count",
    "retried_count",
)

# Element-wise sum of two equal-length bigint[]. `||` would concatenate; unnest with two
# arrays yields one row per bucket in array order. Both sides always hold 20 buckets.
_HISTOGRAM_SUM = text(
    "ARRAY(SELECT a + b FROM unnest(usage_rollup.latency_hist, excluded.latency_hist) AS x(a, b))"
)

# The detail columns the rollup derivation reads. `rebuild_rollup` selects only these.
DETAIL_COLUMNS: tuple[str, ...] = (
    "ts",
    "zone",
    "team_id",
    "key_id",
    "owner_kind",
    "owner_id",
    "kind",
    "endpoint",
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
    "status",
    "outcome",
    "fallback",
    "attempts",
    "prompt_tokens",
    "completion_tokens",
    "audio_ms",
    "cost_nano_usd",
    "cost_known",
    "duration_ms",
    "ttft_ms",
)


def bucket_start(ts: datetime) -> datetime:
    """The UTC hour a timestamp falls in (`date_trunc('hour', ts, 'UTC')`)."""
    moment = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    return moment.replace(minute=0, second=0, microsecond=0)


def status_class(status: int) -> str:
    """The HTTP class the rollup stores; anything outside 2xx/4xx/5xx is `other`."""
    if 200 <= status <= 299:
        return "2xx"
    if 400 <= status <= 499:
        return "4xx"
    if 500 <= status <= 599:
        return "5xx"
    return "other"


def dimensions(values: Mapping[str, Any]) -> dict[str, Any]:
    """The rollup dimension tuple, with `model_type` derived from `endpoint` as `/usage`."""
    return {
        "zone": values["zone"],
        "team_id": values["team_id"],
        "key_id": values["key_id"],
        "owner_kind": values["owner_kind"],
        "owner_id": values["owner_id"],
        "kind": values["kind"],
        "endpoint": values["endpoint"],
        "model_type": ENDPOINT_MODEL_TYPES.get(str(values["endpoint"])),
        "target": values["target"],
        "method": values["method"],
        "tool": values["tool"],
        "requested": values["requested"],
        "model": values["model"],
        "upstream_model": values["upstream_model"],
        "alias": values["alias"],
        "router": values["router"],
        "model_id": values["model_id"],
        "alias_id": values["alias_id"],
        "router_id": values["router_id"],
        "status_class": status_class(int(values["status"])),
        "outcome": values["outcome"],
        "fallback": bool(values["fallback"]),
    }


def _failed(outcome: Any, status: int) -> bool:
    """Migration 0005: `outcome IN ('upstream_error','rejected') OR (status >= 400 AND
    outcome <> 'client_cancelled')`. A client cancellation is not an error even above 400.
    """
    return outcome in (RequestOutcome.UPSTREAM_ERROR, RequestOutcome.REJECTED) or (
        status >= 400 and outcome != RequestOutcome.CLIENT_CANCELLED
    )


def measures(values: Mapping[str, Any]) -> dict[str, Any]:
    """The additive measures one detail row contributes."""
    ttft = values["ttft_ms"]
    return {
        "request_count": 1,
        "error_count": int(_failed(values["outcome"], int(values["status"]))),
        "prompt_tokens": int(values["prompt_tokens"]),
        "completion_tokens": int(values["completion_tokens"]),
        "audio_ms": int(values["audio_ms"]),
        "cost_nano_usd": int(values["cost_nano_usd"]),
        "unknown_cost_count": int(not values["cost_known"]),
        "duration_sum_ms": int(values["duration_ms"]),
        "ttft_sum_ms": int(ttft or 0),
        "ttft_count": int(ttft is not None),
        "fallback_count": int(values["fallback"]),
        "retried_count": int(values["attempts"] > 1),
        "latency_hist": latency_histogram([int(values["duration_ms"])]),
    }


def rollup_row(values: Mapping[str, Any]) -> dict[str, Any]:
    """One full `usage_rollup` row (dimensions, key and measures) for one detail row."""
    dims = dimensions(values)
    bucket = bucket_start(values["ts"])
    return {
        "bucket_start": bucket,
        "dims_hash": rollup_dims_key(dims),
        **dims,
        **measures(values),
    }


class _Aggregator:
    """One pass over detail rows into `(bucket_start, dims_hash)` aggregates.

    The sha256 over 22 dimensions is the expensive part of a rollup write, so it runs once
    per distinct dimension tuple per bucket, not once per event: a batch of 10k events over
    a few names is normally a handful of rows. The tuple itself is a cheap hashable
    surrogate and never leaves this pass.
    """

    def __init__(self) -> None:
        self.rows: dict[tuple[datetime, bytes], dict[str, Any]] = {}
        self._keys: dict[tuple[Any, ...], tuple[datetime, bytes]] = {}

    def add(self, values: Mapping[str, Any]) -> None:
        dims = dimensions(values)
        bucket = bucket_start(values["ts"])
        surrogate = (bucket, *(dims[name] for name in ROLLUP_DIMENSIONS))
        key = self._keys.get(surrogate)
        measurements = measures(values)
        if key is None:
            key = (bucket, rollup_dims_key(dims))
            self._keys[surrogate] = key
            self.rows[key] = {
                "bucket_start": bucket,
                "dims_hash": key[1],
                **dims,
                **measurements,
            }
            return
        row = self.rows[key]
        for name in _ADDITIVE_MEASURES:
            row[name] += measurements[name]
        row["latency_hist"] = [
            left + right
            for left, right in zip(row["latency_hist"], measurements["latency_hist"], strict=True)
        ]


def aggregate_events(
    events: Iterable[Mapping[str, Any]],
) -> dict[tuple[datetime, bytes], dict[str, Any]]:
    """Group detail rows by `(bucket_start, dims_hash)`, summing measures element-wise."""
    aggregator = _Aggregator()
    for values in events:
        aggregator.add(values)
    return aggregator.rows


def upsert_statement(rows: Sequence[Mapping[str, Any]]):
    """The multi-row upsert; `rows` must all have the same keys (one bucket/dims each)."""
    statement = pg_insert(UsageRollup).values(list(rows))
    return statement.on_conflict_do_update(
        index_elements=[UsageRollup.bucket_start, UsageRollup.dims_hash],
        set_={
            **{
                name: getattr(UsageRollup, name) + getattr(statement.excluded, name)
                for name in _ADDITIVE_MEASURES
            },
            "latency_hist": _HISTOGRAM_SUM,
        },
    )


async def upsert_rollup(
    session: AsyncSession,
    aggregates: Mapping[tuple[datetime, bytes], Mapping[str, Any]],
) -> int:
    """Write all aggregates in one transaction, one chunk at a time.

    Rows are ordered by the primary key so concurrent ingests lock the same rows in the
    same order. Returns the number of rows written.
    """
    ordered = [aggregates[key] for key in sorted(aggregates)]
    for start in range(0, len(ordered), _UPSERT_CHUNK_ROWS):
        await session.execute(upsert_statement(ordered[start : start + _UPSERT_CHUNK_ROWS]))
    return len(ordered)


def values_from_event(event: UsageEvent) -> dict[str, Any]:
    """The derivation input for an ORM detail row (used by the test helper)."""
    return {name: getattr(event, name) for name in DETAIL_COLUMNS}


async def rebuild_rollup(
    session: AsyncSession,
    start: datetime,
    end: datetime,
    *,
    team_ids: Collection[uuid.UUID] | None = None,
) -> int:
    """Delete and recompute the rollup for `[start, end)` from `usage_events` detail.

    With `team_ids`, only those teams' rows are deleted and recomputed, leaving other
    teams' rollups in range (seed-dev rewrites only its own history). Returns the number
    of rollup rows written.
    """
    if start >= end:
        return 0
    if team_ids is not None and not team_ids:
        return 0
    # A rollup row covers a whole UTC hour, so the replaced range is widened to bucket
    # boundaries: a mid-hour range must not delete a partial bucket and then add a partial
    # recomputation on top of the remainder.
    first = bucket_start(start)
    last = bucket_start(end - timedelta(microseconds=1)) + timedelta(hours=1)
    rollup_filter = [UsageRollup.bucket_start >= first, UsageRollup.bucket_start < last]
    detail_filter = [UsageEvent.ts >= first, UsageEvent.ts < last]
    if team_ids is not None:
        teams = list(team_ids)
        rollup_filter.append(UsageRollup.team_id.in_(teams))
        detail_filter.append(UsageEvent.team_id.in_(teams))
    await session.execute(delete(UsageRollup).where(*rollup_filter))

    statement = (
        select(*(getattr(UsageEvent, name) for name in DETAIL_COLUMNS))
        .where(*detail_filter)
        .order_by(UsageEvent.ts, UsageEvent.id)
        .execution_options(yield_per=1000)
    )
    aggregator = _Aggregator()
    result = await session.stream(statement)
    try:
        async for row in result.mappings():
            aggregator.add(row)
    finally:
        await result.close()
    return await upsert_rollup(session, aggregator.rows)
