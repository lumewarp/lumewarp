"""Daily partition creation, on-demand late events and retention drops."""

import asyncio
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from lumewarp_control_plane.metrics import Metrics
from lumewarp_control_plane.models import AuditLog, UsageEvent
from lumewarp_control_plane.settings import Settings
from lumewarp_control_plane.usage import partitions
from tests import factories
from tests.api.helpers import usage_event


def test_retention_days_reject_negative() -> None:
    assert Settings(usage_retention_days=0).usage_retention_days == 0
    with pytest.raises(ValidationError):
        Settings(usage_retention_days=-1)


async def test_ensure_partitions_creates_the_rolling_window(session: AsyncSession) -> None:
    today = date(2030, 1, 15)
    created = await partitions.ensure_partitions(session, today)

    expected = {today.fromordinal(today.toordinal() + offset) for offset in range(-7, 8)}
    assert set(created) == expected
    assert created == sorted(created)
    assert set(await partitions.partition_days(session)) >= expected

    # A second pass creates nothing.
    assert await partitions.ensure_partitions(session, today) == []

    metrics = Metrics()
    partitions.count_committed_partition_changes(session, metrics)
    assert metrics.value("lumewarp_cp_usage_partitions_created_total") == 15
    assert await partitions.refresh_gauge(session, metrics) == len(
        await partitions.partition_days(session)
    )


async def test_short_retention_never_creates_partitions_it_drops(session: AsyncSession) -> None:
    today = date(2031, 3, 15)
    created = await partitions.ensure_partitions(session, today, retention_days=3)
    assert min(created) == date(2031, 3, 12)
    assert max(created) == date(2031, 3, 22)
    now = datetime(2031, 3, 15, 12, tzinfo=UTC)
    dropped = await partitions.apply_retention(session, 3, now=now)
    # The fixture's own partitions (real dates) may go; none just created does.
    assert not {drop.day for drop in dropped} & set(created)


async def test_ensure_partition_for_late_event(session: AsyncSession) -> None:
    metrics = Metrics()
    late_day = date(2030, 1, 9)
    assert await partitions.ensure_partition_for(
        session,
        datetime(2030, 1, 9, 23, 59, tzinfo=UTC),
        now=datetime(2030, 1, 15, 12, tzinfo=UTC),
        metrics=metrics,
    )
    assert late_day in await partitions.partition_days(session)

    # The cutoff day is now - retention_days: that day is kept, the day before is too old.
    now = datetime(2030, 1, 15, 12, tzinfo=UTC)
    assert await partitions.ensure_partition_for(
        session, datetime(2030, 1, 8, 0, 1, tzinfo=UTC), retention_days=7, now=now
    )
    assert date(2030, 1, 8) in await partitions.partition_days(session)
    assert not await partitions.ensure_partition_for(
        session,
        datetime(2030, 1, 7, 23, 59, tzinfo=UTC),
        retention_days=7,
        now=now,
        metrics=metrics,
    )
    assert date(2030, 1, 7) not in await partitions.partition_days(session)
    assert metrics.value("lumewarp_cp_usage_partitions_late_events_dropped_total") == 1


async def test_ensure_partition_for_refuses_far_future_days(session: AsyncSession) -> None:
    now = datetime(2030, 1, 15, 12, tzinfo=UTC)
    assert await partitions.ensure_partition_for(
        session, datetime(2030, 1, 22, 1, tzinfo=UTC), now=now
    )
    with pytest.raises(ValueError, match="refusing"):
        await partitions.ensure_partition_for(
            session, datetime(2030, 1, 23, 1, tzinfo=UTC), now=now
        )
    assert date(2030, 1, 23) not in await partitions.partition_days(session)


async def test_maintenance_loop_retries_after_a_failed_pass(monkeypatch) -> None:
    calls = 0

    async def flaky(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("lock timeout")

    monkeypatch.setattr(partitions, "maintain_partitions", flaky)
    monkeypatch.setattr(partitions, "RETRY_SECONDS", 0.05)
    # Midnight is "due" immediately; afterwards the next one is far away.
    waits = iter([0.01])
    monkeypatch.setattr(
        partitions,
        "_seconds_until_next_utc_midnight",
        lambda now: next(waits, 3600.0),
    )
    metrics = Metrics()
    stop = asyncio.Event()
    task = asyncio.create_task(
        partitions.run_partition_maintenance(Settings(), None, stop, metrics)  # type: ignore[arg-type]
    )
    for _ in range(100):
        if calls >= 3:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 5)
    assert calls == 3
    assert (
        metrics.value("lumewarp_cp_usage_partitions_errors_total", {"operation": "maintain"}) == 2
    )


async def test_apply_retention_drops_whole_partitions_with_audit(
    session: AsyncSession,
) -> None:
    await partitions.ensure_partition_day(session, date(2031, 1, 1))
    await partitions.ensure_partition_day(session, date(2031, 1, 9))

    team = await factories.make_team(session)
    user = await factories.make_user(session)
    key = await factories.make_key(session, team, user)
    dropped_event = usage_event(key, ts=datetime(2031, 1, 1, 12, tzinfo=UTC), requested="expired")
    kept_event = usage_event(key, ts=datetime(2031, 1, 9, 12, tzinfo=UTC), requested="recent")
    session.add_all([dropped_event, kept_event])
    await session.flush()

    metrics = Metrics()
    drops = await partitions.apply_retention(session, 3, now=datetime(2031, 1, 10, 12, tzinfo=UTC))
    names = {drop.name for drop in drops}
    # Every partition older than the cutoff is dropped; the target and its sibling are the
    # ones this test created besides the suite's fixed-date partitions.
    assert "usage_events_p20310101" in names
    assert "usage_events_p20310109" not in names
    assert date(2031, 1, 1) not in await partitions.partition_days(session)
    assert date(2031, 1, 9) in await partitions.partition_days(session)
    assert (
        await session.scalar(
            select(func.count())
            .select_from(UsageEvent)
            .where(UsageEvent.request_id == dropped_event.request_id)
        )
        == 0
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(UsageEvent)
            .where(UsageEvent.request_id == kept_event.request_id)
        )
        == 1
    )

    row = await session.scalar(
        select(AuditLog).where(
            AuditLog.action == "usage.partition_drop",
            AuditLog.resource_id == "usage_events_p20310101",
        )
    )
    assert row is not None
    assert row.details == {
        "partition": "usage_events_p20310101",
        "range_start": "2031-01-01",
        "range_end": "2031-01-02",
        "retention_days": 3,
    }

    partitions.count_committed_partition_changes(session, metrics)
    assert metrics.value("lumewarp_cp_usage_partitions_dropped_total") == len(drops)


async def test_maintain_partitions_skips_while_another_replica_holds_the_lock(
    database_url: str,
) -> None:
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(database_url=database_url, background_enabled=False, usage_retention_days=0)
    metrics = Metrics()
    try:
        async with engine.connect() as holder:
            await holder.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": partitions.PARTITION_ADVISORY_LOCK_KEY},
            )
            try:
                skipped = await partitions.maintain_partitions(factory, settings, metrics)
            finally:
                await holder.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": partitions.PARTITION_ADVISORY_LOCK_KEY},
                )
        assert skipped.skipped is True
        assert skipped.partitions == 0

        ran = await partitions.maintain_partitions(factory, settings, metrics)
        assert ran.skipped is False
        assert ran.partitions == len(await _partition_names(engine))
        assert metrics.value("lumewarp_cp_usage_partitions") == ran.partitions
        assert (
            metrics.value("lumewarp_cp_usage_partitions_errors_total", {"operation": "startup"})
            == 0
        )
    finally:
        await engine.dispose()


async def test_startup_waits_for_another_replicas_lock(database_url: str) -> None:
    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(database_url=database_url, background_enabled=False, usage_retention_days=0)
    metrics = Metrics()
    try:
        async with engine.connect() as holder:
            await holder.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": partitions.PARTITION_ADVISORY_LOCK_KEY},
            )
            task = asyncio.create_task(partitions.startup(factory, settings, metrics))
            await asyncio.sleep(0.1)
            assert not task.done()
            await holder.execute(
                text("SELECT pg_advisory_unlock(:key)"),
                {"key": partitions.PARTITION_ADVISORY_LOCK_KEY},
            )
            result = await asyncio.wait_for(task, 10)
        assert result.skipped is False
    finally:
        await engine.dispose()


async def _partition_names(engine) -> set[str]:
    async with engine.connect() as conn:
        return set(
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
