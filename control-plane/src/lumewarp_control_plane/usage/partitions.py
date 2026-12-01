"""Daily partitions of `usage_events` and the hourly `usage_rollup` layout.

`usage_events` is range-partitioned by day on `ts` (migration 0005). The parent owns the
schema; each `usage_events_pYYYYMMDD` partition is created here, either in the rolling
window (today +/- 7 UTC days, maintained at startup and daily) or on demand for a late
event that is still inside retention. A partition that falls out of
`LUMEWARP_USAGE_RETENTION_DAYS` is detached and dropped as one whole table, which is the
point of partitioning; detail is deleted exactly as a unit, never row by row.

There is no `DEFAULT` partition: attaching a new partition would have to scan it, and it
would collect every late event in one partition retention never drops.

The daily loop takes a transaction-scoped advisory lock, so several control-plane replicas
do the same work once per day, not once per replica. Partition DDL is transactional in
Postgres; the loop does everything in one transaction.

Retention uses a plain `DETACH PARTITION` rather than `CONCURRENTLY`: the latter cannot run
inside a transaction, and the whole point here is an atomic detach+drop under the advisory
lock. It briefly takes `ACCESS EXCLUSIVE` on the parent, so the daily job runs at 00:00 UTC.

The rollup constants below (`ROLLUP_DIMENSIONS`, `LATENCY_HIST_BUCKETS_MS`) are copied into
migration 0005 because migrations must not import application code that may change later;
keep both copies in sync.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane import audit
from lumewarp_control_plane.db import SessionFactory
from lumewarp_control_plane.metrics import DISCARD, Metrics
from lumewarp_control_plane.models import ActorType
from lumewarp_control_plane.settings import Settings

log = logging.getLogger(__name__)

PARTITION_PREFIX = "usage_events_p"
PARTITION_DAYS_BEFORE = 7
PARTITION_DAYS_AFTER = 7
# A transaction-scoped lock key only this loop uses ("LWPARTS").
PARTITION_ADVISORY_LOCK_KEY = 0x4C575041525453
# How long a replica waits before retrying a failed daily pass (still once per day).
RETRY_SECONDS = 3600.0

# Fixed log-scale duration histogram (upper bounds in ms; one extra overflow bucket).
# Readers approximate p50/p95/p99 from these; the manual documents that they are
# approximate and the UI does not mention it.
LATENCY_HIST_BUCKETS_MS: tuple[int, ...] = (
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

# Every dimension `/usage`, the leaderboard and org usage group or filter by. The order is
# part of `dims_hash`; migration 0005 copies it verbatim.
ROLLUP_DIMENSIONS: tuple[str, ...] = (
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

# `usage_events.endpoint` to `model_type`, exactly as `/usage` maps it.
ENDPOINT_MODEL_TYPES: dict[str, str] = {
    "chat_completions": "llm",
    "completions": "llm",
    "responses": "llm",
    "messages": "llm",
    "embeddings": "embedding",
    "audio_transcriptions": "transcription",
    "audio_translations": "transcription",
    "decisions": "decision",
    "systemone": "decision",
    "vllm_rerank": "passthrough",
    "vllm_v1_rerank": "passthrough",
    "vllm_v2_rerank": "passthrough",
    "vllm_score": "passthrough",
    "vllm_v1_score": "passthrough",
    "vllm_pooling": "passthrough",
    "vllm_classify": "passthrough",
    "vllm_tokenize": "passthrough",
    "vllm_detokenize": "passthrough",
}

_PARTITION_RE = re.compile(rf"^{PARTITION_PREFIX}(\d{{8}})$")
_CREATED_INFO_KEY = "lumewarp.usage_partitions.created"
_DROPPED_INFO_KEY = "lumewarp.usage_partitions.dropped"


def partition_name(day: date) -> str:
    return f"{PARTITION_PREFIX}{day:%Y%m%d}"


def rollup_dims_key(values: Mapping[str, object]) -> bytes:
    """sha256 of the canonical dimension tuple used as `usage_rollup.dims_hash`.

    Encoding: a NULL is `-;`; anything else is `<length>;<value>;` where length counts
    characters of the UTF-8 text and values render as Python's `str` (UUID lowercase,
    enum value, `true`/`false`). Migration 0005 builds the same bytes in SQL.
    """
    parts: list[str] = []
    for name in ROLLUP_DIMENSIONS:
        value = values[name]
        if value is None:
            parts.append("-;")
            continue
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, uuid.UUID):
            rendered = str(value)
        else:
            rendered = str(value)
        parts.append(f"{len(rendered)};{rendered};")
    return hashlib.sha256("".join(parts).encode("utf-8")).digest()


def latency_histogram(durations_ms: Iterable[int]) -> list[int]:
    """Bucket `durations_ms` into `latency_hist` (one more bucket than upper bounds)."""
    histogram = [0] * (len(LATENCY_HIST_BUCKETS_MS) + 1)
    for duration in durations_ms:
        histogram[bisect_left(LATENCY_HIST_BUCKETS_MS, duration)] += 1
    return histogram


@dataclass(frozen=True)
class PartitionDrop:
    name: str
    day: date


@dataclass
class MaintenanceResult:
    created: list[date] = field(default_factory=list)
    dropped: list[PartitionDrop] = field(default_factory=list)
    partitions: int = 0
    skipped: bool = False


def _note_created(session: AsyncSession, count: int) -> None:
    if count:
        session.info[_CREATED_INFO_KEY] = session.info.get(_CREATED_INFO_KEY, 0) + count


def _note_dropped(session: AsyncSession, count: int) -> None:
    if count:
        session.info[_DROPPED_INFO_KEY] = session.info.get(_DROPPED_INFO_KEY, 0) + count


def count_committed_partition_changes(session: AsyncSession, metrics: Metrics = DISCARD) -> None:
    """Export partition counters noted by a transaction; call after it commits."""
    created = session.info.pop(_CREATED_INFO_KEY, 0)
    dropped = session.info.pop(_DROPPED_INFO_KEY, 0)
    if created:
        metrics.usage_partitions_created.inc(created)
    if dropped:
        metrics.usage_partitions_dropped.inc(dropped)


async def partition_days(session: AsyncSession) -> dict[date, str]:
    """The current child partitions by UTC day (only names this module creates)."""
    rows = await session.execute(
        text(
            "SELECT c.relname"
            " FROM pg_inherits i"
            " JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = 'usage_events'::regclass"
            "   AND c.relkind = 'r'"
        )
    )
    days: dict[date, str] = {}
    for name in rows.scalars():
        match = _PARTITION_RE.match(name)
        if match is not None:
            try:
                days[datetime.strptime(match.group(1), "%Y%m%d").date()] = name
            except ValueError:
                continue
    return days


async def count_partitions(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            text("SELECT count(*) FROM pg_inherits WHERE inhparent = 'usage_events'::regclass")
        )
        or 0
    )


async def _create_partition(session: AsyncSession, day: date) -> None:
    end = day + timedelta(days=1)
    await session.execute(
        text(
            f'CREATE TABLE IF NOT EXISTS "{partition_name(day)}"'
            f" PARTITION OF usage_events"
            f" FOR VALUES FROM ('{day.isoformat()} 00:00:00+00')"
            f" TO ('{end.isoformat()} 00:00:00+00')"
        )
    )


async def ensure_partition_day(session: AsyncSession, day: date) -> bool:
    """Create one day's partition if missing; return whether it was created."""
    if day in await partition_days(session):
        return False
    await _create_partition(session, day)
    _note_created(session, 1)
    return True


async def ensure_partitions(
    session: AsyncSession, today: date | None = None, retention_days: int = 0
) -> list[date]:
    """Create every missing partition in today-**7**..today+7 UTC; return the new days.

    A `retention_days` shorter than that window starts it at the oldest day retention
    keeps, so a pass never creates partitions that `apply_retention` drops at once.
    """
    today = today or datetime.now(UTC).date()
    existing = await partition_days(session)
    created: list[date] = []
    day = today - timedelta(days=PARTITION_DAYS_BEFORE)
    if retention_days > 0:
        day = max(day, today - timedelta(days=retention_days))
    last = today + timedelta(days=PARTITION_DAYS_AFTER)
    while day <= last:
        if day not in existing:
            await _create_partition(session, day)
            created.append(day)
        day += timedelta(days=1)
    _note_created(session, len(created))
    return created


async def ensure_partition_for(
    session: AsyncSession,
    ts: datetime,
    *,
    retention_days: int = 0,
    now: datetime | None = None,
    metrics: Metrics = DISCARD,
) -> bool:
    """Create the partition for a late event's UTC day.

    Returns False (and counts the event as dropped) when the event is older than
    `retention_days`; the caller must then skip the row instead of storing it.
    """
    moment = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    if retention_days > 0:
        cutoff_day = (now or datetime.now(UTC)).astimezone(UTC).date() - timedelta(
            days=retention_days
        )
        if moment.date() < cutoff_day:
            metrics.usage_partition_late_events.inc()
            return False
    day = moment.date()
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    if day > today + timedelta(days=PARTITION_DAYS_AFTER):
        raise ValueError(
            f"refusing to create a partition for {day}: beyond today+{PARTITION_DAYS_AFTER}"
        )
    await ensure_partition_day(session, day)
    return True


async def apply_retention(
    session: AsyncSession,
    retention_days: int,
    *,
    now: datetime | None = None,
) -> list[PartitionDrop]:
    """Detach and drop every whole partition older than the retention window.

    Keeps the current UTC day plus `retention_days` previous days. Each dropped partition
    writes one audit row; the caller counts the drops after the commit.
    """
    if retention_days <= 0:
        return []
    cutoff_day = (now or datetime.now(UTC)).astimezone(UTC).date() - timedelta(days=retention_days)
    drops: list[PartitionDrop] = []
    for day, name in sorted((await partition_days(session)).items()):
        if day >= cutoff_day:
            continue
        await session.execute(text(f'ALTER TABLE usage_events DETACH PARTITION "{name}"'))
        await session.execute(text(f'DROP TABLE "{name}"'))
        audit.record(
            session,
            actor_type=ActorType.SYSTEM,
            actor_id="usage-retention",
            action="usage.partition_drop",
            resource_type="usage_events_partition",
            resource_id=name,
            details={
                "partition": name,
                "range_start": day.isoformat(),
                "range_end": (day + timedelta(days=1)).isoformat(),
                "retention_days": retention_days,
            },
        )
        drops.append(PartitionDrop(name=name, day=day))
    _note_dropped(session, len(drops))
    return drops


async def refresh_gauge(session: AsyncSession, metrics: Metrics = DISCARD) -> int:
    total = await count_partitions(session)
    metrics.usage_partitions.set(total)
    return total


async def maintain_partitions(
    session_factory: SessionFactory,
    settings: Settings,
    metrics: Metrics = DISCARD,
    *,
    today: date | None = None,
    now: datetime | None = None,
    wait_for_lock: bool = False,
) -> MaintenanceResult:
    """One pass under a transaction-scoped advisory lock: ensure, apply retention, gauge.

    Returns `skipped=True` when another replica holds the lock and `wait_for_lock` is
    false. Startup waits (partitions must exist before events arrive); the daily loop does
    not (another replica is already doing the same work).
    """
    async with session_factory() as session, session.begin():
        if wait_for_lock:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": PARTITION_ADVISORY_LOCK_KEY},
            )
            locked = True
        else:
            locked = await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": PARTITION_ADVISORY_LOCK_KEY},
            )
        if not locked:
            return MaintenanceResult(skipped=True)
        created = await ensure_partitions(session, today, settings.usage_retention_days)
        dropped = await apply_retention(session, settings.usage_retention_days, now=now)
        total = await count_partitions(session)
    count_committed_partition_changes(session, metrics)
    metrics.usage_partitions.set(total)
    return MaintenanceResult(created=created, dropped=dropped, partitions=total)


async def startup(
    session_factory: SessionFactory, settings: Settings, metrics: Metrics = DISCARD
) -> MaintenanceResult:
    """Ensure (and apply retention) before the usage service can accept events."""
    try:
        return await maintain_partitions(session_factory, settings, metrics, wait_for_lock=True)
    except Exception:
        metrics.usage_partition_errors.labels("startup").inc()
        raise


def _seconds_until_next_utc_midnight(now: datetime) -> float:
    next_midnight = datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=UTC)
    return max(60.0, (next_midnight - now).total_seconds() + 30.0)


async def run_partition_maintenance(
    settings: Settings,
    session_factory: SessionFactory,
    stop: asyncio.Event,
    metrics: Metrics = DISCARD,
) -> None:
    """Run the daily pass at each UTC midnight until `stop` is set.

    Startup already ran one pass (`startup`); this loop only sleeps first, so the two
    cannot race on the same process.
    """
    while True:
        try:
            await asyncio.wait_for(
                stop.wait(), timeout=_seconds_until_next_utc_midnight(datetime.now(UTC))
            )
            return
        except TimeoutError:
            pass
        last_day = datetime.now(UTC).date()
        while True:
            try:
                await maintain_partitions(session_factory, settings, metrics)
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                metrics.usage_partition_errors.labels("maintain").inc()
                log.exception(
                    "usage partition maintenance failed; retrying in %.0fs", RETRY_SECONDS
                )
            # Retry until it succeeds or the next midnight pass is due.
            wait = min(RETRY_SECONDS, _seconds_until_next_utc_midnight(datetime.now(UTC)))
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
                return
            except TimeoutError:
                pass
            if datetime.now(UTC).date() != last_day:
                break
