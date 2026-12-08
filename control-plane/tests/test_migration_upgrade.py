"""Upgrades keep existing rows; the rebuilt baseline has no downgrade path.

The baseline shipped in v0.3.0 and is frozen; every schema change is a new revision. A
downgrade always asks for a database backup.
"""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from lumewarp_control_plane import migrate
from tests.conftest import create_database, drop_database


async def test_downgrade_is_refused() -> None:
    url = await create_database()
    engine = create_async_engine(url)
    try:
        await migrate.upgrade(engine, "head")
        with pytest.raises(NotImplementedError, match="restore"):
            await migrate.downgrade(engine, "base")
    finally:
        await engine.dispose()
        await drop_database(url)


async def test_router_session_affinity_upgrade_keeps_existing_routers() -> None:
    """The switch defaults off for rows written before the revision."""
    url = await create_database()
    engine = create_async_engine(url)
    name_id = uuid.uuid4()
    try:
        await migrate.upgrade(engine, "0001")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO catalog_names (id, name, kind)"
                    " VALUES (:id, 'existing-router', 'router')"
                ),
                {"id": name_id},
            )
            await conn.execute(text("INSERT INTO routers (name_id) VALUES (:id)"), {"id": name_id})
        await migrate.upgrade(engine, "head")
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT session_affinity FROM routers WHERE name_id = :id"),
                    {"id": name_id},
                )
            ).one()
        assert row == (False,)
    finally:
        await engine.dispose()
        await drop_database(url)


async def test_dropping_the_session_affinity_header_keeps_the_router() -> None:
    """0010 drops the column and its constraints; the router and its switch stay."""
    url = await create_database()
    engine = create_async_engine(url)
    name_id = uuid.uuid4()
    try:
        await migrate.upgrade(engine, "0009")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO catalog_names (id, name, kind)"
                    " VALUES (:id, 'sticky-router', 'router')"
                ),
                {"id": name_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO routers (name_id, session_affinity, session_affinity_header)"
                    " VALUES (:id, true, 'x-conversation-id')"
                ),
                {"id": name_id},
            )
        await migrate.upgrade(engine, "head")
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT session_affinity FROM routers WHERE name_id = :id"),
                    {"id": name_id},
                )
            ).one()
            columns = await conn.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns"
                    " WHERE table_schema = current_schema() AND table_name = 'routers'"
                    " AND column_name = 'session_affinity_header'"
                )
            )
            constraints = await conn.scalar(
                text(
                    "SELECT count(*) FROM pg_constraint"
                    " WHERE conname LIKE 'ck_routers_session_affinity_header%'"
                )
            )
        assert row == (True,)
        assert columns == 0
        assert constraints == 0
    finally:
        await engine.dispose()
        await drop_database(url)


async def test_alerts_upgrade_keeps_existing_usage_events() -> None:
    """The new diagnostics are NULL on rows written before the revision."""
    url = await create_database()
    engine = create_async_engine(url)
    request_id = uuid.uuid4()
    try:
        await migrate.upgrade(engine, "0002")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO usage_events ("
                    " request_id, gateway_id, ts, key_id, team_id, zone, owner_kind,"
                    " owner_id, requested, model, endpoint, status, stream, prompt_tokens,"
                    " completion_tokens, cost_nano_usd, cost_known, duration_ms,"
                    " config_version, usage_state, outcome"
                    " ) VALUES ("
                    " :request_id, 'gw-1', now(), :key_id, :team_id, 'default', 'user',"
                    " :owner_id, 'existing-model', 'existing-model', 'chat_completions',"
                    " 200, false, 10, 5, 100, true, 12, 1, 'reported', 'completed'"
                    " )"
                ),
                {
                    "request_id": request_id,
                    "key_id": uuid.uuid4(),
                    "team_id": uuid.uuid4(),
                    "owner_id": uuid.uuid4(),
                },
            )
        await migrate.upgrade(engine, "head")
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT error_code, ttft_ms FROM usage_events"
                        " WHERE request_id = :request_id"
                    ),
                    {"request_id": request_id},
                )
            ).one()
            tables = set(
                (
                    await conn.execute(
                        text(
                            "SELECT table_name FROM information_schema.tables"
                            " WHERE table_schema = current_schema()"
                        )
                    )
                ).scalars()
            )
        assert row == (None, None)
        assert {"incidents", "alerts", "alert_targets"} <= tables
        assert "prometheus_panels" not in tables
    finally:
        await engine.dispose()
        await drop_database(url)


async def test_drop_max_parallel_keeps_other_limits_and_removes_empty_rows() -> None:
    """0007 drops the column and constraints; rows that only carried it are deleted."""
    url = await create_database()
    engine = create_async_engine(url)
    org, team, empty_team, user, key = (uuid.uuid4() for _ in range(5))
    try:
        await migrate.upgrade(engine, "0006")
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO zones (id, name) VALUES ('mig', 'migration')"))
            await conn.execute(
                text("INSERT INTO orgs (id, name) VALUES (:id, 'mig-org')"), {"id": org}
            )
            await conn.execute(
                text("INSERT INTO teams (id, org_id, name) VALUES (:id, :org, 'mig-team')"),
                {"id": team, "org": org},
            )
            await conn.execute(
                text("INSERT INTO teams (id, org_id, name) VALUES (:id, :org, 'mig-empty')"),
                {"id": empty_team, "org": org},
            )
            await conn.execute(
                text("INSERT INTO users (id, email) VALUES (:id, 'mig@example.com')"),
                {"id": user},
            )
            await conn.execute(
                text(
                    "INSERT INTO zone_limits (id, zone, org_id, max_parallel)"
                    " VALUES (:id, 'mig', :org, 5)"
                ),
                {"id": uuid.uuid4(), "org": org},
            )
            await conn.execute(
                text(
                    "INSERT INTO zone_limits (id, zone, team_id, rpm_limit, max_parallel)"
                    " VALUES (:id, 'mig', :team, 10, 3)"
                ),
                {"id": uuid.uuid4(), "team": team},
            )
            await conn.execute(
                text(
                    "INSERT INTO zone_member_defaults (zone, team_id, max_parallel)"
                    " VALUES ('mig', :team, 9)"
                ),
                {"team": team},
            )
            await conn.execute(
                text(
                    "INSERT INTO zone_member_defaults (zone, team_id, tpm_limit, max_parallel)"
                    " VALUES ('mig', :team, 100, 4)"
                ),
                {"team": empty_team},
            )
            await conn.execute(
                text(
                    "INSERT INTO api_keys ("
                    " id, team_id, zone, owner_kind, user_id, name, key_hash,"
                    " display_prefix, rpm_limit, max_parallel"
                    ") VALUES (:id, :team, 'mig', 'user', :user, 'legacy', :hash, 'lw-mig', 7, 2)"
                ),
                {"id": key, "team": team, "user": user, "hash": b"\x01" * 32},
            )
        await migrate.upgrade(engine, "head")
        async with engine.connect() as conn:
            columns = set(
                (
                    await conn.execute(
                        text(
                            "SELECT table_name FROM information_schema.columns"
                            " WHERE table_schema = current_schema()"
                            " AND column_name = 'max_parallel'"
                        )
                    )
                ).scalars()
            )
            constraints = set(
                (
                    await conn.execute(
                        text(
                            "SELECT conname FROM pg_constraint WHERE conname IN ("
                            " 'ck_zone_limits_parallel_positive',"
                            " 'ck_zone_member_defaults_parallel_positive',"
                            " 'ck_api_keys_parallel_positive')"
                        )
                    )
                ).scalars()
            )
            limits = (
                await conn.execute(
                    text(
                        "SELECT team_id, rpm_limit, tpm_limit, budget_nano_usd"
                        " FROM zone_limits WHERE zone = 'mig'"
                    )
                )
            ).all()
            defaults = (
                await conn.execute(
                    text(
                        "SELECT team_id, rpm_limit, tpm_limit"
                        " FROM zone_member_defaults WHERE zone = 'mig'"
                    )
                )
            ).all()
            key_row = (
                await conn.execute(
                    text("SELECT rpm_limit, name FROM api_keys WHERE id = :id"), {"id": key}
                )
            ).one()
            revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert columns == set()
        assert constraints == set()
        # The org row carried only max_parallel and is gone; the team row keeps its rpm.
        assert limits == [(team, 10, None, None)]
        # The default carrying only max_parallel is gone; the tpm one remains.
        assert defaults == [(empty_team, None, 100)]
        assert key_row == (7, "legacy")
        assert revision == "0011"
    finally:
        await engine.dispose()
        await drop_database(url)


async def test_guardrail_action_check_is_validated_without_rejecting_existing_rows() -> None:
    """0008 adds the CHECK NOT VALID and validates it afterwards; existing rows stay."""
    url = await create_database()
    engine = create_async_engine(url)
    request_id = uuid.uuid4()
    insert = (
        "INSERT INTO usage_events ("
        " request_id, gateway_id, ts, key_id, team_id, zone, owner_kind,"
        " owner_id, requested, model, endpoint, status, stream, prompt_tokens,"
        " completion_tokens, cost_nano_usd, cost_known, duration_ms,"
        " config_version, usage_state, outcome{extra}"
        " ) VALUES ("
        " :request_id, 'gw-1', now(), :id, :id, 'default', 'user',"
        " :id, 'existing-model', 'existing-model', 'chat_completions',"
        " 200, false, 10, 5, 100, true, 12, 1, 'reported', 'completed'{values}"
        " )"
    )
    try:
        await migrate.upgrade(engine, "0007")
        async with engine.begin() as conn:
            await conn.execute(
                text(insert.format(extra="", values="")),
                {"request_id": request_id, "id": uuid.uuid4()},
            )
        await migrate.upgrade(engine, "head")
        async with engine.connect() as conn:
            validated = (
                await conn.execute(
                    text(
                        "SELECT c.relname, k.convalidated FROM pg_constraint k"
                        " JOIN pg_class c ON c.oid = k.conrelid"
                        " WHERE k.conname = 'ck_usage_events_guardrail_action'"
                    )
                )
            ).all()
            kept = await conn.scalar(
                text("SELECT guardrail_action FROM usage_events WHERE request_id = :id"),
                {"id": request_id},
            )
        # The parent and every partition carry the constraint, all validated.
        assert {name for name, _ in validated} >= {"usage_events"}
        assert len(validated) > 1
        assert all(ok for _, ok in validated)
        assert kept is None
        with pytest.raises(Exception, match="ck_usage_events_guardrail_action"):
            async with engine.begin() as conn:
                await conn.execute(
                    text(insert.format(extra=", guardrail_action", values=", 'bogus'")),
                    {"request_id": uuid.uuid4(), "id": uuid.uuid4()},
                )
    finally:
        await engine.dispose()
        await drop_database(url)


async def test_zone_gateway_public_url_upgrade_keeps_existing_zones() -> None:
    """0011 adds nullable `zones.gateway_public_url`; existing rows stay with NULL."""
    url = await create_database()
    engine = create_async_engine(url)
    try:
        await migrate.upgrade(engine, "0010")
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO zones (id, name, color) VALUES ('mig-pub', 'Mig Pub', 'blue')")
            )
        await migrate.upgrade(engine, "head")
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT name, color, gateway_public_url FROM zones WHERE id = 'mig-pub'")
                )
            ).one()
            revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert row == ("Mig Pub", "blue", None)
        assert revision == "0011"
    finally:
        await engine.dispose()
        await drop_database(url)
