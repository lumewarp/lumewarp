"""The hourly `usage_rollup`: ingest writes, replay dedupe, concurrency and late events.

The expected aggregation below is written independently of `usage.rollup`, the same way
`tests/migrations/test_usage_partitions.py` checks migration 0005's SQL backfill: dimension
derivation, status class, error rule and histogram bounds must all agree.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, time, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from lumewarp_control_plane._proto.lumewarp.usage.v1 import usage_pb2
from lumewarp_control_plane.db import SessionFactory, create_session_factory
from lumewarp_control_plane.ids import uuid7
from lumewarp_control_plane.metrics import Metrics
from lumewarp_control_plane.models import (
    ApiKey,
    RequestOutcome,
    TrafficKind,
    UsageEvent,
    UsageRollup,
    Zone,
)
from lumewarp_control_plane.usage import ingest
from lumewarp_control_plane.usage.partitions import (
    ENDPOINT_MODEL_TYPES,
    LATENCY_HIST_BUCKETS_MS,
    ROLLUP_DIMENSIONS,
    latency_histogram,
    partition_days,
    rollup_dims_key,
)
from lumewarp_control_plane.usage.rollup import rebuild_rollup
from tests import factories

START = datetime(2026, 3, 10, 0, tzinfo=UTC)
END = datetime(2026, 3, 11, 0, tzinfo=UTC)
MEASURES = (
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


@pytest.fixture(scope="module")
async def rollup_engine() -> AsyncEngine:
    from tests.conftest import migrated_database

    async with migrated_database() as url:
        engine = create_async_engine(url)
        try:
            yield engine
        finally:
            await engine.dispose()


@pytest.fixture(scope="module")
async def session_factory(rollup_engine: AsyncEngine) -> SessionFactory:
    return create_session_factory(rollup_engine)


async def _seed(factory: SessionFactory, zone: str) -> tuple[ApiKey, uuid.UUID]:
    """A zone, team and key; returns the key and its team id."""
    async with factory() as session, session.begin():
        session.add(Zone(id=zone, name=zone))
        await session.flush()
        team = await factories.make_team(session, zone=zone)
        user = await factories.make_user(session)
        await factories.make_member(session, team, user)
        key = await factories.make_key(session, team, user, zone=zone)
        team_id = team.id
        key_id = key.id
    async with factory() as session:
        key = await session.get(ApiKey, key_id)
        assert key is not None
        return key, team_id


def _event(
    key: ApiKey,
    *,
    ts: datetime,
    request_id: uuid.UUID | None = None,
    kind: TrafficKind = TrafficKind.LLM,
    **values,
) -> usage_pb2.UsageEvent:
    """A valid event; `values` overrides the proto fields after the LLM/MCP defaults."""
    llm = kind is TrafficKind.LLM
    event = usage_pb2.UsageEvent(
        request_id=str(request_id or uuid7()),
        timestamp_unix_ms=int(ts.timestamp() * 1000),
        key_id=str(key.id),
        team_id=str(key.team_id),
        kind={
            TrafficKind.LLM: usage_pb2.TRAFFIC_KIND_LLM,
            TrafficKind.MCP: usage_pb2.TRAFFIC_KIND_MCP,
            TrafficKind.A2A: usage_pb2.TRAFFIC_KIND_A2A,
        }[kind],
        requested="chat" if llm else "",
        model="served" if llm else "",
        endpoint="chat_completions" if llm else "mcp",
        status=200,
        prompt_tokens=10 if llm else 0,
        completion_tokens=5 if llm else 0,
        cost_nano_usd=100 if llm else 0,
        cost_known=llm,
        duration_ms=10,
        config_version=1,
        usage_state=usage_pb2.USAGE_STATE_REPORTED,
        outcome=usage_pb2.REQUEST_OUTCOME_COMPLETED,
    )
    if not llm:
        event.target = "srv"
        event.method = "tools/call"
        event.tool = "echo"
    for field, value in values.items():
        setattr(event, field, value)
    return event


def _status_class(status: int) -> str:
    if 200 <= status <= 299:
        return "2xx"
    if 400 <= status <= 499:
        return "4xx"
    if 500 <= status <= 599:
        return "5xx"
    return "other"


def _dims(row: UsageEvent) -> dict[str, object]:
    """The migration's dimension tuple, derived independently of `usage.rollup`."""
    return {
        "zone": row.zone,
        "team_id": row.team_id,
        "key_id": row.key_id,
        "owner_kind": row.owner_kind,
        "owner_id": row.owner_id,
        "kind": row.kind,
        "endpoint": row.endpoint,
        "model_type": ENDPOINT_MODEL_TYPES.get(row.endpoint),
        "target": row.target,
        "method": row.method,
        "tool": row.tool,
        "requested": row.requested,
        "model": row.model,
        "upstream_model": row.upstream_model,
        "alias": row.alias,
        "router": row.router,
        "model_id": row.model_id,
        "alias_id": row.alias_id,
        "router_id": row.router_id,
        "status_class": _status_class(row.status),
        "outcome": row.outcome,
        "fallback": row.fallback,
    }


def _expected(detail: list[UsageEvent]) -> dict[tuple[datetime, bytes], dict]:
    """Migration 0005's aggregation over stored detail, written separately."""
    expected: dict[tuple[datetime, bytes], dict] = {}
    for row in detail:
        dims = _dims(row)
        bucket = row.ts.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        key = (bucket, rollup_dims_key(dims))
        aggregate = expected.setdefault(
            key,
            {
                "dims": dims,
                "request_count": 0,
                "error_count": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "audio_ms": 0,
                "cost_nano_usd": 0,
                "unknown_cost_count": 0,
                "duration_sum_ms": 0,
                "ttft_sum_ms": 0,
                "ttft_count": 0,
                "fallback_count": 0,
                "retried_count": 0,
                "latency_hist": [0] * (len(LATENCY_HIST_BUCKETS_MS) + 1),
            },
        )
        failed = row.outcome in (
            RequestOutcome.UPSTREAM_ERROR,
            RequestOutcome.REJECTED,
        ) or (row.status >= 400 and row.outcome is not RequestOutcome.CLIENT_CANCELLED)
        aggregate["request_count"] += 1
        aggregate["error_count"] += int(failed)
        aggregate["prompt_tokens"] += row.prompt_tokens
        aggregate["completion_tokens"] += row.completion_tokens
        aggregate["audio_ms"] += row.audio_ms
        aggregate["cost_nano_usd"] += row.cost_nano_usd
        aggregate["unknown_cost_count"] += int(not row.cost_known)
        aggregate["duration_sum_ms"] += row.duration_ms
        aggregate["ttft_sum_ms"] += row.ttft_ms or 0
        aggregate["ttft_count"] += int(row.ttft_ms is not None)
        aggregate["fallback_count"] += int(row.fallback)
        aggregate["retried_count"] += int(row.attempts > 1)
        aggregate["latency_hist"] = [
            left + right
            for left, right in zip(
                aggregate["latency_hist"],
                latency_histogram([row.duration_ms]),
                strict=True,
            )
        ]
    return expected


async def _detail(factory: SessionFactory, key_ids: set[uuid.UUID]) -> list[UsageEvent]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(UsageEvent)
                    .where(UsageEvent.key_id.in_(key_ids))
                    .order_by(UsageEvent.ts, UsageEvent.id)
                )
            ).all()
        )


async def _rollup(factory: SessionFactory, key_ids: set[uuid.UUID]) -> list[UsageRollup]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(UsageRollup)
                    .where(UsageRollup.key_id.in_(key_ids))
                    .order_by(UsageRollup.bucket_start, UsageRollup.dims_hash)
                )
            ).all()
        )


async def test_ingest_rollup_matches_the_detail_aggregation(session_factory: SessionFactory):
    key_a, team_a = await _seed(session_factory, f"rollup-a-{uuid7().hex}")
    key_b, team_b = await _seed(session_factory, f"rollup-b-{uuid7().hex}")

    success = _event(
        key_a,
        ts=datetime(2026, 3, 10, 10, 5, tzinfo=UTC),
        ttft_ms=5,
        duration_ms=4,
        stream=True,
    )
    failed = _event(
        key_a,
        ts=datetime(2026, 3, 10, 10, 55, tzinfo=UTC),
        status=500,
        duration_ms=8,
        outcome=usage_pb2.REQUEST_OUTCOME_UPSTREAM_ERROR,
        usage_state=usage_pb2.USAGE_STATE_MISSING,
        prompt_tokens=0,
        completion_tokens=0,
        cost_nano_usd=0,
        cost_known=False,
        error_code="upstream_500",
    )
    fell_back = _event(
        key_a,
        ts=datetime(2026, 3, 10, 11, 5, tzinfo=UTC),
        requested="chat-ab",
        model="other",
        alias="chat-latest",
        router="chat-ab",
        upstream_model="real-name",
        fallback=True,
        attempts=3,
        duration_ms=900,
        cost_nano_usd=250,
    )
    mcp_ok = _event(
        key_a,
        ts=datetime(2026, 3, 10, 10, 30, tzinfo=UTC),
        kind=TrafficKind.MCP,
        duration_ms=20,
    )
    mcp_failed = _event(
        key_a,
        ts=datetime(2026, 3, 10, 10, 31, tzinfo=UTC),
        kind=TrafficKind.MCP,
        status=500,
        duration_ms=25,
        outcome=usage_pb2.REQUEST_OUTCOME_UPSTREAM_ERROR,
        usage_state=usage_pb2.USAGE_STATE_MISSING,
        error_code="mcp_error",
    )
    a2a_ok = _event(
        key_a,
        ts=datetime(2026, 3, 10, 11, 10, tzinfo=UTC),
        kind=TrafficKind.A2A,
        endpoint="a2a",
        method="message/stream",
        tool="",
        duration_ms=40,
    )
    rerank = _event(
        key_a,
        ts=datetime(2026, 3, 10, 11, 20, tzinfo=UTC),
        endpoint="vllm_rerank",
        prompt_tokens=3,
        completion_tokens=0,
        cost_nano_usd=42,
    )
    # A second zone, and a rejection that never chose a model (4xx + rejected).
    other_zone_ok = _event(
        key_b,
        ts=datetime(2026, 3, 10, 10, 5, tzinfo=UTC),
        requested="chat-default",
        model="served-b",
        endpoint="embeddings",
        prompt_tokens=7,
        completion_tokens=0,
        ttft_ms=2,
    )
    rejected = _event(
        key_b,
        ts=datetime(2026, 3, 10, 11, 30, tzinfo=UTC),
        requested="unknown-model",
        model="",
        status=404,
        outcome=usage_pb2.REQUEST_OUTCOME_REJECTED,
        usage_state=usage_pb2.USAGE_STATE_MISSING,
        prompt_tokens=0,
        completion_tokens=0,
        cost_nano_usd=0,
        cost_known=False,
        error_code="model_not_found",
    )

    async with session_factory() as session, session.begin():
        accepted = await ingest(
            session,
            "gateway-a",
            [success, failed, fell_back, mcp_ok, mcp_failed, a2a_ok, rerank],
            zone=key_a.zone,
        )
        assert accepted == 7
    async with session_factory() as session, session.begin():
        assert await ingest(session, "gateway-b", [other_zone_ok, rejected], zone=key_b.zone) == 2

    key_ids = {key_a.id, key_b.id}
    detail = await _detail(session_factory, key_ids)
    assert len(detail) == 9
    expected = _expected(detail)
    rows = await _rollup(session_factory, key_ids)
    assert len(rows) == len(expected) == 9

    seen_dims: dict[str, set[str]] = {"kind": set(), "endpoint": set(), "status_class": set()}
    by_hour: dict[datetime, UsageRollup] = {}
    for row in rows:
        key = (row.bucket_start, row.dims_hash)
        assert key in expected
        aggregate = expected.pop(key)
        assert rollup_dims_key({name: getattr(row, name) for name in ROLLUP_DIMENSIONS}) == (
            row.dims_hash
        )
        for name, value in aggregate["dims"].items():
            assert getattr(row, name) == value, name
        for name in (*MEASURES, "latency_hist"):
            assert getattr(row, name) == aggregate[name], name
        seen_dims["kind"].add(row.kind)
        seen_dims["endpoint"].add(row.endpoint)
        seen_dims["status_class"].add(row.status_class)
        by_hour.setdefault(row.bucket_start, row)
    assert not expected
    # MCP and A2A are rolled up too: the write happens before the LLM-only totals path.
    assert seen_dims["kind"] == {"llm", "mcp", "a2a"}
    assert {"chat_completions", "embeddings", "mcp", "a2a", "vllm_rerank"} <= seen_dims["endpoint"]
    assert seen_dims["status_class"] == {"2xx", "4xx", "5xx"}

    # Histogram bucket edges include the upper bound: 4 ms is the first bucket, 8 ms the
    # second bucket (bounds 4 and 8), 10 ms the third (16).
    success_row = next(
        row
        for row in rows
        if row.bucket_start == datetime(2026, 3, 10, 10, tzinfo=UTC)
        and row.requested == "chat"
        and row.status_class == "2xx"
    )
    assert success_row.latency_hist[:3] == [1, 0, 0]
    failed_row = next(row for row in rows if row.status_class == "5xx" and row.kind == "llm")
    assert failed_row.latency_hist[:3] == [0, 1, 0]
    assert all(row.ttft_count <= row.request_count for row in rows)

    # The rollup was written in the detail transaction, and a rebuild from detail is a
    # round trip: same rows, same hashes, same measures.
    before = {
        (row.bucket_start, row.dims_hash): (
            tuple(getattr(row, name) for name in (*MEASURES, "latency_hist")),
            {name: getattr(row, name) for name in ROLLUP_DIMENSIONS},
        )
        for row in rows
    }
    async with session_factory() as session, session.begin():
        written = await rebuild_rollup(session, START, END, team_ids={team_a, team_b})
    assert written == len(before)
    after = {
        (row.bucket_start, row.dims_hash): (
            tuple(getattr(row, name) for name in (*MEASURES, "latency_hist")),
            {name: getattr(row, name) for name in ROLLUP_DIMENSIONS},
        )
        for row in await _rollup(session_factory, key_ids)
    }
    assert after == before

    # A mid-hour range is widened to whole buckets: it must neither lose the minutes
    # before the range nor add a partial recomputation on top of the existing hour.
    async with session_factory() as session, session.begin():
        await rebuild_rollup(
            session,
            START + timedelta(hours=10, minutes=30),
            START + timedelta(hours=11, minutes=30),
            team_ids={team_a, team_b},
        )
    widened = {
        (row.bucket_start, row.dims_hash): (
            tuple(getattr(row, name) for name in (*MEASURES, "latency_hist")),
            {name: getattr(row, name) for name in ROLLUP_DIMENSIONS},
        )
        for row in await _rollup(session_factory, key_ids)
    }
    assert widened == before


async def test_replaying_a_batch_does_not_change_the_rollup(session_factory: SessionFactory):
    key, _ = await _seed(session_factory, f"rollup-replay-{uuid7().hex}")
    batch = [
        _event(key, ts=datetime(2026, 3, 10, 9, 15, tzinfo=UTC)),
        _event(key, ts=datetime(2026, 3, 10, 9, 45, tzinfo=UTC), cost_nano_usd=250),
        _event(key, ts=datetime(2026, 3, 10, 9, 50, tzinfo=UTC), kind=TrafficKind.MCP),
    ]

    async def report() -> int:
        async with session_factory() as session, session.begin():
            return await ingest(session, "gateway-a", batch, zone=key.zone)

    assert await report() == 3
    first = [
        (row.bucket_start, row.dims_hash, tuple(getattr(row, name) for name in MEASURES))
        for row in await _rollup(session_factory, {key.id})
    ]
    # A replay is deduped by the detail insert; only its RETURNING rows touch the rollup.
    assert await report() == 3
    second = [
        (row.bucket_start, row.dims_hash, tuple(getattr(row, name) for name in MEASURES))
        for row in await _rollup(session_factory, {key.id})
    ]
    assert second == first
    assert sum(row[2][0] for row in second) == 3
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(UsageEvent).where(UsageEvent.key_id == key.id)
            )
            == 3
        )


async def test_concurrent_ingests_sum_into_the_same_rollup_row(
    session_factory: SessionFactory,
):
    key, _ = await _seed(session_factory, f"rollup-concurrent-{uuid7().hex}")
    first = _event(key, ts=datetime(2026, 3, 10, 12, 5, tzinfo=UTC), cost_nano_usd=60)
    second = _event(key, ts=datetime(2026, 3, 10, 12, 55, tzinfo=UTC), cost_nano_usd=60)
    # Same dimensions, different request ids: both upserts target one rollup row.
    assert first.requested == second.requested

    async def report(event: usage_pb2.UsageEvent) -> int:
        async with session_factory() as session, session.begin():
            return await ingest(session, "gateway-a", [event], zone=key.zone)

    assert await asyncio.gather(report(first), report(second)) == [1, 1]
    rows = await _rollup(session_factory, {key.id})
    assert len(rows) == 1
    row = rows[0]
    assert (row.request_count, row.cost_nano_usd, row.duration_sum_ms) == (2, 120, 20)
    assert row.latency_hist[2] == 2  # 10 ms is in the 16 ms bucket
    assert sum(row.latency_hist) == row.request_count


async def test_the_api_test_helper_also_writes_the_rollup(session_factory: SessionFactory):
    """`tests.api.helpers.usage_event` must keep the read path's rollup in step."""
    from tests.api.helpers import usage_event

    key, _ = await _seed(session_factory, f"rollup-helper-{uuid7().hex}")
    async with session_factory() as session, session.begin():
        session.add(
            usage_event(
                key,
                ts=datetime(2026, 3, 10, 14, 5, tzinfo=UTC),
                requested="direct",
            )
        )
    rows = await _rollup(session_factory, {key.id})
    assert len(rows) == 1
    row = rows[0]
    assert row.bucket_start == datetime(2026, 3, 10, 14, tzinfo=UTC)
    assert (row.requested, row.request_count, row.prompt_tokens) == ("direct", 1, 10)
    assert (row.cost_nano_usd, row.ttft_count, row.latency_hist[2]) == (1000, 0, 1)


async def test_late_events_get_a_partition_or_are_dropped_by_retention(
    session_factory: SessionFactory,
):
    key, _ = await _seed(session_factory, f"rollup-late-{uuid7().hex}")
    today = datetime.now(UTC).date()
    # A day inside retention but outside the maintained window that no fixed-date test
    # partition already covers (TEST_USAGE_EVENT_DAYS reach into recent months).
    async with session_factory() as session:
        existing = await partition_days(session)
    late_day = next(
        day
        for day in (today - timedelta(days=offset) for offset in range(12, 29))
        if day not in existing
    )

    inside = _event(
        key,
        ts=datetime.combine(late_day, time(12), tzinfo=UTC),
        requested="inside-retention",
        duration_ms=30,
    )
    # The day is outside the maintained window (today -7..today +7), so ingest has to
    # create its partition on demand before the detail insert can land.
    async with session_factory() as session:
        assert late_day not in await partition_days(session)
    metrics = Metrics()
    async with session_factory() as session, session.begin():
        assert (
            await ingest(
                session,
                "gateway-a",
                [inside],
                zone=key.zone,
                retention_days=30,
                metrics=metrics,
            )
            == 1
        )
    async with session_factory() as session:
        assert late_day in await partition_days(session)
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(UsageEvent)
                .where(UsageEvent.request_id == uuid.UUID(inside.request_id))
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(UsageRollup)
                .where(UsageRollup.requested == "inside-retention")
            )
            == 1
        )
    assert metrics.value("lumewarp_cp_usage_partitions_late_events_dropped_total") == 0

    # Same day with a shorter retention: dropped before any partition or rollup write.
    dropped = _event(
        key,
        ts=datetime.combine(late_day, time(13), tzinfo=UTC),
        requested="outside-retention",
        duration_ms=30,
    )
    metrics = Metrics()
    async with session_factory() as session, session.begin():
        assert (
            await ingest(
                session,
                "gateway-a",
                [dropped],
                zone=key.zone,
                retention_days=7,
                metrics=metrics,
            )
            == 0
        )
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(UsageEvent)
                .where(UsageEvent.request_id == uuid.UUID(dropped.request_id))
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(UsageRollup)
                .where(UsageRollup.requested == "outside-retention")
            )
            == 0
        )
    assert metrics.value("lumewarp_cp_usage_partitions_late_events_dropped_total") == 1
