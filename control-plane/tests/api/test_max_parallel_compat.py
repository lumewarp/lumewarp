"""`max_parallel` is gone from the control plane but its request fields are still accepted.

Andy's decision: the stored values are dropped, and a body that still sends the field must
not fail. The field is ignored everywhere: not stored, not validated, not audited, and it
does not keep an otherwise empty limit row alive.
"""

import json

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from lumewarp_control_plane.models import AuditLog, ZoneLimit, ZoneMemberDefaults
from tests.api.helpers import (
    ADMIN_AUTH,
    auth,
    put_member_defaults,
    put_zone_limits,
    user_with_token,
)
from tests.factories import make_member, make_org, make_team


async def test_key_endpoints_ignore_max_parallel(client, committed) -> None:
    team = await make_team(committed, rpm_limit=100)
    user, token = await user_with_token(committed)
    await make_member(committed, team, user, rpm_limit=20)
    await committed.commit()
    headers = auth(token)

    # Any int is accepted, including the 0 the removed CHECK used to refuse.
    created = client.post(
        f"/api/v1/teams/{team.id}/keys",
        json={"name": "legacy", "rpm_limit": 5, "max_parallel": 0},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    key = created.json()["key"]
    assert "max_parallel" not in key
    assert key["rpm_limit"] == 5

    patched = client.patch(f"/api/v1/keys/{key['id']}", json={"max_parallel": -3}, headers=headers)
    assert patched.status_code == 200, patched.text
    assert "max_parallel" not in patched.json()
    # Ignored means unchanged: the key keeps its rpm limit.
    assert patched.json()["rpm_limit"] == 5


async def test_zone_limit_endpoints_ignore_max_parallel(
    client, committed, api_scope, api_engine: AsyncEngine
) -> None:
    team = await make_team(committed, rpm_limit=100)
    org = await make_org(committed)
    await committed.commit()
    async with AsyncSession(api_engine) as session:
        last_audit = await session.scalar(select(func.max(AuditLog.id)))

    limits = put_zone_limits(
        client, api_scope, {"team_id": str(team.id)}, rpm_limit=10, max_parallel=-1
    )
    assert "max_parallel" not in limits
    assert limits["rpm_limit"] == 10
    defaults = put_member_defaults(client, api_scope, str(team.id), tpm_limit=50, max_parallel=0)
    assert "max_parallel" not in defaults
    assert defaults["tpm_limit"] == 50

    # A body carrying only the ignored field is an all-null write: no row is stored.
    only = put_zone_limits(client, api_scope, {"org_id": str(org.id)}, max_parallel=5)
    assert (only["rpm_limit"], only["tpm_limit"], only["budget_nano_usd"]) == (
        None,
        None,
        None,
    )
    assert "max_parallel" not in only
    cleared = put_member_defaults(client, api_scope, str(team.id), max_parallel=5)
    assert (cleared["rpm_limit"], cleared["tpm_limit"]) == (None, None)
    assert "max_parallel" not in cleared

    async with AsyncSession(api_engine) as session:
        assert (
            await session.scalar(
                select(ZoneLimit).where(ZoneLimit.zone == api_scope, ZoneLimit.org_id == org.id)
            )
            is None
        )
        assert (
            await session.scalar(
                select(ZoneMemberDefaults).where(ZoneMemberDefaults.team_id == team.id)
            )
            is None
        )
        stmt = select(AuditLog)
        if last_audit is not None:
            stmt = stmt.where(AuditLog.id > last_audit)
        rows = (await session.scalars(stmt)).all()
    # The ignored field is not part of any audit detail.
    assert rows
    assert all("max_parallel" not in json.dumps(row.details) for row in rows)

    # The response models no longer expose it either.
    team_out = client.get(f"/api/v1/teams/{team.id}", headers=ADMIN_AUTH).json()
    assert "member_max_parallel_default" not in team_out
    assert "max_parallel" not in team_out["limits_by_zone"].get(api_scope, {})
