import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from lumewarp_control_plane import migrate
from lumewarp_control_plane.migrations.autogenerate import include_object
from lumewarp_control_plane.models import Base
from tests import conftest as fixtures
from tests.conftest import SERVER_URL, create_database, drop_database, migrated_database


async def test_models_match_migrations(engine) -> None:
    """The migrated schema has no drift from models.py (what autogenerate would emit)."""

    def _diff(sync_conn):
        ctx = MigrationContext.configure(
            sync_conn, opts={"compare_type": True, "include_object": include_object}
        )
        return compare_metadata(ctx, Base.metadata)

    async with engine.connect() as conn:
        diff = await conn.run_sync(_diff)
    assert diff == []


async def test_enum_check_constraints_exist(engine) -> None:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT conname FROM pg_constraint WHERE contype = 'c' AND conname LIKE 'ck_%'")
        )
        names = {r[0] for r in rows}
    for name in (
        "ck_api_keys_key_lifecycle",
        "ck_audit_log_actor_type",
        "ck_usage_events_usage_state",
        "ck_teams_model_access",
        "ck_teams_no_inherit",
        "ck_team_members_team_role",
        "ck_service_accounts_model_access",
        "ck_api_keys_owner_matches_kind",
        "ck_config_versions_compaction",
        "ck_routers_strategy_name",
        "ck_catalog_names_catalog_kind",
        "ck_aliases_target_not_alias",
        "ck_routers_sticky_by",
        "ck_routers_sticky_header_iff",
        "ck_routers_retry_shape",
        "ck_routers_retry_status_range",
        "ck_upstreams_health_check_bounds",
        "ck_upstreams_circuit_breaker_shape",
        "ck_model_deployments_chat_check_bounds",
        "ck_model_deployments_chat_check_shape",
        "ck_model_deployments_chat_check_thresholds",
        "ck_router_splits_name_charset",
        "ck_api_keys_model_access",
        "ck_api_keys_no_all_models",
        "ck_policy_grants_owner_shape",
        "ck_policy_group_grants_owner_shape",
        "ck_zones_id_slug",
        "ck_zones_key_min_creator_role",
        "ck_zones_key_lifetime_positive",
        "ck_zones_key_max_positive",
        "ck_zone_limits_owner_shape",
        "ck_zone_limits_rpm_positive",
        "ck_zone_limits_tpm_positive",
        "ck_zone_limits_parallel_positive",
        "ck_zone_limits_budget_nonneg",
        "ck_zone_member_defaults_rpm_positive",
        "ck_zone_member_defaults_tpm_positive",
        "ck_zone_member_defaults_parallel_positive",
    ):
        assert name in names


async def test_fixture_drops_database_when_migration_fails(monkeypatch) -> None:
    created = []

    async def capture_database() -> str:
        url = await create_database()
        created.append(url)
        return url

    async def boom(*_args, **_kwargs) -> None:
        assert await _database_exists(created[0])
        raise RuntimeError("migration failed")

    monkeypatch.setattr(fixtures, "create_database", capture_database)
    monkeypatch.setattr(migrate, "upgrade", boom)
    with pytest.raises(RuntimeError, match="migration failed"):
        async with migrated_database():
            pass
    assert len(created) == 1
    assert not await _database_exists(created[0])


async def test_drop_database_refuses_non_test_names() -> None:
    with pytest.raises(RuntimeError, match="refusing"):
        await drop_database(make_url(SERVER_URL).set(database="lumewarp"))


async def _database_exists(url: str) -> bool:
    name = make_url(url).database
    engine = create_async_engine(SERVER_URL)
    try:
        async with engine.connect() as conn:
            return bool(
                await conn.scalar(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
                )
            )
    finally:
        await engine.dispose()
