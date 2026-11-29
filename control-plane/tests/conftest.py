"""Fixtures on a real Postgres.

Each test session creates a uniquely named database `lumewarp_test_<hex>` on the server
from LUMEWARP_TEST_DATABASE_URL (default: the dev compose DB), migrates it to head and
drops it afterwards. Only databases with that prefix are ever dropped.
"""

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from lumewarp_control_plane import migrate
from lumewarp_control_plane.settings import DEV_DATABASE_URL, Settings
from lumewarp_control_plane.usage import partitions as usage_partitions

# Tests that start background services bind the metrics listener to an ephemeral port
# instead of the fixed default.
os.environ.setdefault("LUMEWARP_METRICS_BIND", "127.0.0.1:0")
# The 2 s production default bounds an external authz backend. Here the built-in backend
# queries a Postgres shared with the whole suite, and a slow CI runner exceeds it: the
# request then answers 503 authz_unavailable and an unrelated test fails.
os.environ.setdefault("LUMEWARP_AUTHZ_TIMEOUT_SECONDS", "30")

TEST_DB_PREFIX = "lumewarp_test_"
SERVER_URL = os.environ.get("LUMEWARP_TEST_DATABASE_URL", DEV_DATABASE_URL)

# Fixed UTC days whose `usage_events` rows tests insert directly (module-level TS/END
# constants, and the 5/4/3-day seed-dev histories ending 2026-11-23). The partition
# maintenance window (today +/- 7) covers relative timestamps; this list covers the fixed
# ones. Add a day here when a test starts using a new fixed timestamp.
TEST_USAGE_EVENT_DAYS: tuple[date, ...] = (
    date(2026, 2, 15),
    # `CREATED - 25s` in test_resolution_tolerance crosses into the previous day.
    date(2026, 2, 28),
    date(2026, 3, 1),
    date(2026, 3, 2),
    date(2026, 3, 3),
    date(2026, 3, 4),
    date(2026, 3, 5),
    date(2026, 3, 6),
    date(2026, 3, 7),
    date(2026, 3, 10),
    date(2026, 3, 15),
    date(2026, 4, 1),
    date(2026, 10, 22),
    date(2026, 11, 1),
    *(date(2026, 11, day) for day in range(19, 24)),
)


async def ensure_test_partitions(engine: AsyncEngine) -> None:
    """Give a freshly migrated test database every partition its tests can insert into."""
    today = datetime.now(UTC).date()
    # The late-event ingest test inserts at the last instant before the current UTC month.
    first_of_month = today.replace(day=1)
    extra_days = {first_of_month, first_of_month - timedelta(days=1)}
    async with AsyncSession(engine) as session, session.begin():
        await usage_partitions.ensure_partitions(session, today)
        for day in {*TEST_USAGE_EVENT_DAYS, *extra_days}:
            await usage_partitions.ensure_partition_day(session, day)


async def create_database() -> str:
    """Create an empty test database; return its URL."""
    name = f"{TEST_DB_PREFIX}{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(SERVER_URL, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        await admin.dispose()
    return make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)


async def drop_database(url: str) -> None:
    name = make_url(url).database
    if not name or not name.startswith(TEST_DB_PREFIX):
        raise RuntimeError(f"refusing to drop non-test database {name!r}")
    admin = create_async_engine(SERVER_URL, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin.dispose()


@asynccontextmanager
async def migrated_database() -> AsyncIterator[str]:
    """A fresh database at the migration head, dropped on exit even if setup fails.

    Every database gets the `usage_events` partitions the suite inserts into, because a
    partitioned table with no matching partition rejects the row.
    """
    url = await create_database()
    try:
        engine = create_async_engine(url)
        try:
            await migrate.upgrade(engine)
            await ensure_test_partitions(engine)
        finally:
            await engine.dispose()
        yield url
    finally:
        await drop_database(url)


@pytest.fixture(scope="session")
async def database_url() -> AsyncIterator[str]:
    async with migrated_database() as url:
        yield url


@pytest.fixture(scope="session")
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session inside an outer transaction that is rolled back after the test; commits
    inside the test become savepoints.
    """
    async with engine.connect() as conn:
        trans = await conn.begin()
        async with AsyncSession(
            bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ) as s:
            yield s
        await trans.rollback()


@pytest.fixture
def settings(database_url: str) -> Settings:
    return Settings(
        database_url=database_url,
        background_enabled=False,
        dev_mode=True,
        break_glass_password="test-bootstrap-token",
    )
