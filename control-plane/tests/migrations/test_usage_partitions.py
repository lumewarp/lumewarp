"""Migration 0005: partitioned `usage_events`, sequence continuity and rollup backfill."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from lumewarp_control_plane import migrate
from lumewarp_control_plane.usage.partitions import (
    ENDPOINT_MODEL_TYPES,
    latency_histogram,
    rollup_dims_key,
)
from tests.conftest import create_database, drop_database

_INSERT = text(
    "INSERT INTO usage_events ("
    " request_id, gateway_id, ts, started_at, key_id, team_id, zone, owner_kind,"
    " owner_id, requested, model, alias, router, upstream, upstream_model, fallback,"
    " attempts, kind, target, method, tool, model_id, alias_id, router_id, audio_ms,"
    " error_code, ttft_ms, endpoint, status, stream, prompt_tokens, completion_tokens,"
    " cost_nano_usd, cost_known, duration_ms, config_version, usage_state, outcome"
    ") VALUES ("
    " :request_id, :gateway_id, :ts, :started_at, :key_id, :team_id, :zone, :owner_kind,"
    " :owner_id, :requested, :model, :alias, :router, :upstream, :upstream_model,"
    " :fallback, :attempts, :kind, :target, :method, :tool, :model_id, :alias_id,"
    " :router_id, :audio_ms, :error_code, :ttft_ms, :endpoint, :status, :stream,"
    " :prompt_tokens, :completion_tokens, :cost_nano_usd, :cost_known, :duration_ms,"
    " :config_version, :usage_state, :outcome"
    ")"
)


def _row(
    ts: datetime,
    *,
    request_id: uuid.UUID,
    requested: str = "mock",
    model: str = "dep",
    kind: str = "llm",
    endpoint: str = "chat_completions",
    target: str = "",
    method: str = "",
    status: int = 200,
    outcome: str = "completed",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    cost_nano_usd: int = 100,
    cost_known: bool = True,
    duration_ms: int = 12,
    ttft_ms: int | None = 7,
    fallback: bool = False,
    attempts: int = 1,
    error_code: str | None = None,
) -> dict:
    return {
        "request_id": request_id,
        "gateway_id": "gw-1",
        "ts": ts,
        "started_at": ts,
        "key_id": uuid.uuid4(),
        "team_id": uuid.uuid4(),
        "zone": "default",
        "owner_kind": "user",
        "owner_id": uuid.uuid4(),
        "requested": requested,
        "model": model,
        "alias": "",
        "router": "",
        "upstream": "up",
        "upstream_model": "dep",
        "fallback": fallback,
        "attempts": attempts,
        "kind": kind,
        "target": target,
        "method": method,
        "tool": "",
        "model_id": None,
        "alias_id": None,
        "router_id": None,
        "audio_ms": 0,
        "error_code": error_code,
        "ttft_ms": ttft_ms,
        "endpoint": endpoint,
        "status": status,
        "stream": False,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost_nano_usd": cost_nano_usd,
        "cost_known": cost_known,
        "duration_ms": duration_ms,
        "config_version": 1,
        "usage_state": "reported",
        "outcome": outcome,
    }


def _status_class(status: int) -> str:
    if 200 <= status <= 299:
        return "2xx"
    if 400 <= status <= 499:
        return "4xx"
    if 500 <= status <= 599:
        return "5xx"
    return "other"


def _dims(row) -> dict[str, object]:
    return {
        "zone": row["zone"],
        "team_id": row["team_id"],
        "key_id": row["key_id"],
        "owner_kind": row["owner_kind"],
        "owner_id": row["owner_id"],
        "kind": row["kind"],
        "endpoint": row["endpoint"],
        "model_type": ENDPOINT_MODEL_TYPES.get(row["endpoint"]),
        "target": row["target"],
        "method": row["method"],
        "tool": row["tool"],
        "requested": row["requested"],
        "model": row["model"],
        "upstream_model": row["upstream_model"],
        "alias": row["alias"],
        "router": row["router"],
        "model_id": row["model_id"],
        "alias_id": row["alias_id"],
        "router_id": row["router_id"],
        "status_class": _status_class(row["status"]),
        "outcome": row["outcome"],
        "fallback": row["fallback"],
    }


async def test_partitioned_upgrade_keeps_rows_rollup_and_sequence() -> None:
    url = await create_database()
    engine = create_async_engine(url)
    rows = [
        _row(datetime(2026, 3, 10, 10, 5, tzinfo=UTC), request_id=uuid.uuid4()),
        _row(
            datetime(2026, 3, 10, 10, 55, tzinfo=UTC),
            request_id=uuid.uuid4(),
            requested="broken",
            status=500,
            outcome="upstream_error",
            prompt_tokens=2,
            completion_tokens=0,
            cost_nano_usd=0,
            cost_known=False,
            duration_ms=300,
            ttft_ms=None,
            error_code="upstream_error",
        ),
        _row(
            datetime(2026, 3, 10, 11, 5, tzinfo=UTC),
            request_id=uuid.uuid4(),
            requested="slow",
            fallback=True,
            attempts=2,
            duration_ms=900,
        ),
        # The next UTC day must have its own partition.
        _row(datetime(2026, 3, 11, 0, 1, tzinfo=UTC), request_id=uuid.uuid4()),
        # A non-LLM event has no model type (nullable dimension) and no cost.
        _row(
            datetime(2026, 3, 10, 10, 5, tzinfo=UTC),
            request_id=uuid.uuid4(),
            requested="",
            model="",
            kind="mcp",
            endpoint="mcp",
            target="srv",
            method="tools/call",
            prompt_tokens=0,
            completion_tokens=0,
            cost_nano_usd=0,
            cost_known=False,
        ),
    ]
    try:
        await migrate.upgrade(engine, "0004")
        async with engine.begin() as conn:
            for row in rows:
                await conn.execute(_INSERT, row)
        await migrate.upgrade(engine, "head")

        async with engine.connect() as conn:
            kind = await conn.scalar(
                text("SELECT relkind::text FROM pg_class WHERE relname = 'usage_events'")
            )
            assert kind == "p"
            partitions = set(
                (
                    await conn.execute(
                        text(
                            "SELECT c.relname FROM pg_inherits i"
                            " JOIN pg_class c ON c.oid = i.inhrelid"
                            " WHERE i.inhparent = 'usage_events'::regclass"
                        )
                    )
                ).scalars()
            )
            assert {"usage_events_p20260310", "usage_events_p20260311"} <= partitions
            # Sparse history: no partitions for the empty days between the rows and today.
            assert "usage_events_p20260315" not in partitions
            today = datetime.now(UTC).date()
            expected_days = {today + timedelta(days=d) for d in range(-7, 8)}
            assert len(partitions) == len(expected_days) + 2
            assert "usage_events_old" not in {
                (await conn.execute(text("SELECT relname FROM pg_class"))).scalars()
            }

            stored = (
                (await conn.execute(text("SELECT * FROM usage_events ORDER BY id")))
                .mappings()
                .all()
            )
            assert len(stored) == len(rows)
            assert [row["request_id"] for row in stored] == [row["request_id"] for row in rows]
            assert [row["model"] for row in stored] == [row["model"] for row in rows]

            unique_columns = (
                await conn.execute(
                    text(
                        "SELECT array_agg(a.attname ORDER BY a.attnum)"
                        " FROM pg_constraint c"
                        " JOIN pg_attribute a ON a.attrelid = c.conrelid"
                        "   AND a.attnum = ANY(c.conkey)"
                        " WHERE c.conname = 'uq_usage_events_request_id'"
                    )
                )
            ).scalar_one()
            assert unique_columns == ["request_id", "ts"]
            assert (
                await conn.scalar(
                    text(
                        "SELECT 1 FROM pg_indexes WHERE tablename = 'usage_events'"
                        " AND indexname = 'ix_usage_events_ts_request_id'"
                    )
                )
                == 1
            )

            # Identity continues after the largest copied id, not at 1.
            max_id = max(row["id"] for row in stored)
            new_id = await conn.scalar(
                text(
                    "INSERT INTO usage_events ("
                    " request_id, gateway_id, ts, key_id, team_id, zone, owner_kind, owner_id,"
                    " requested, model, endpoint, status, stream, prompt_tokens,"
                    " completion_tokens, cost_nano_usd, cost_known, duration_ms,"
                    " config_version, usage_state, outcome"
                    ") VALUES ("
                    " :request_id, 'gw-1', '2026-03-10T12:00:00+00', :key_id, :team_id,"
                    " 'default', 'user', :owner_id, 'later', 'dep', 'chat_completions',"
                    " 200, false, 0, 0, 0, true, 1, 1, 'reported', 'completed'"
                    ") RETURNING id"
                ),
                {
                    "request_id": uuid.uuid4(),
                    "key_id": uuid.uuid4(),
                    "team_id": uuid.uuid4(),
                    "owner_id": uuid.uuid4(),
                },
            )
            assert new_id == max_id + 1

            # The rollup equals an independent aggregation of the detail rows.
            expected: dict[tuple[datetime, bytes], dict] = {}
            for row in stored:
                dims = _dims(row)
                bucket = row["ts"].astimezone(UTC).replace(minute=0, second=0, microsecond=0)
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
                        "durations": [],
                    },
                )
                failed = row["outcome"] in ("upstream_error", "rejected") or (
                    row["status"] >= 400 and row["outcome"] != "client_cancelled"
                )
                aggregate["request_count"] += 1
                aggregate["error_count"] += int(failed)
                aggregate["prompt_tokens"] += row["prompt_tokens"]
                aggregate["completion_tokens"] += row["completion_tokens"]
                aggregate["audio_ms"] += row["audio_ms"]
                aggregate["cost_nano_usd"] += row["cost_nano_usd"]
                aggregate["unknown_cost_count"] += int(not row["cost_known"])
                aggregate["duration_sum_ms"] += row["duration_ms"]
                aggregate["ttft_sum_ms"] += row["ttft_ms"] or 0
                aggregate["ttft_count"] += int(row["ttft_ms"] is not None)
                aggregate["fallback_count"] += int(row["fallback"])
                aggregate["retried_count"] += int(row["attempts"] > 1)
                aggregate["durations"].append(row["duration_ms"])
                aggregate["latency_hist"] = latency_histogram(aggregate["durations"])

            rollup = (await conn.execute(text("SELECT * FROM usage_rollup"))).mappings().all()
            assert len(rollup) == len(expected)
            for row in rollup:
                key = (row["bucket_start"], row["dims_hash"])
                assert key in expected
                aggregate = expected.pop(key)
                assert (
                    rollup_dims_key({name: row[name] for name in aggregate["dims"]})
                    == (row["dims_hash"])
                )
                for name in (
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
                    "latency_hist",
                ):
                    assert row[name] == aggregate[name], name
            assert not expected
    finally:
        await engine.dispose()
        await drop_database(url)
