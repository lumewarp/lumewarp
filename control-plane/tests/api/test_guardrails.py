"""Guardrails: definitions, plugin validation, scope roles, the per-request cap and audit.

The definitions are global; a binding names one zone and one scope (org, team, key or
catalog name). The role a binding needs is the role of its scope, so a team admin binds a
key but not the team, and a member reads their own key's bindings.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from lumewarp_control_plane.models import (
    AuditLog,
    GatewaySession,
    Guardrail,
    GuardrailAttachment,
    Org,
    Team,
    TeamRole,
)
from tests.api.helpers import (
    ADMIN_AUTH,
    auth,
    create_org,
    report_plugins,
    suffix,
    user_with_token,
)
from tests.factories import ensure_zone, make_key, make_member, make_org_admin, make_team

PREFIX = "guardrail-api-"
PARAMS = {
    "type": "object",
    "properties": {"action": {"type": "string", "enum": ["redact", "deny"]}},
    "required": ["action"],
    "additionalProperties": False,
}
NAME_PARAMS = {"type": "object", "properties": {}, "additionalProperties": False}


@pytest.fixture(autouse=True)
async def clean(api_engine: AsyncEngine):
    """Report the plugin every test uses and remove what this module wrote.

    The API tests share one committed database, and the cap counts every binding in the
    zone, so a leftover attachment would change a later test's answer.
    """
    yield
    async with AsyncSession(api_engine) as session, session.begin():
        ids = list(
            await session.scalars(select(Guardrail.id).where(Guardrail.name.like(f"{PREFIX}%")))
        )
        if ids:
            await session.execute(
                delete(GuardrailAttachment).where(GuardrailAttachment.guardrail_id.in_(ids))
            )
            await session.execute(delete(Guardrail).where(Guardrail.id.in_(ids)))
        await session.execute(
            delete(GatewaySession).where(GatewaySession.gateway_id.like(f"{PREFIX}%"))
        )


@pytest.fixture
async def plugin(committed: AsyncSession, api_scope: str):
    await report_plugins(
        committed,
        api_scope,
        f"{PREFIX}gateway",
        {("llm-middleware", "pii_redact"): (PARAMS, None)},
        connected=True,
    )


def create(client, **body):
    payload = {
        "name": f"{PREFIX}{suffix()}",
        "plugin": "pii_redact",
        "params": {"action": "redact"},
        **body,
    }
    return client.post("/api/v1/guardrails", json=payload, headers=ADMIN_AUTH)


def created(client, **body) -> dict:
    response = create(client, **body)
    assert response.status_code == 201, response.text
    return response.json()


def attach(client, guardrail_id: str, headers=ADMIN_AUTH, **scope):
    return client.post(
        f"/api/v1/guardrails/{guardrail_id}/attachments", json=scope, headers=headers
    )


def listed_for_scope(client, headers=ADMIN_AUTH, **params) -> list[dict]:
    response = client.get("/api/v1/guardrail-attachments", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def create_team(client, committed: AsyncSession, org_id: str, **policy) -> Team:
    response = client.post(
        "/api/v1/teams",
        json={"name": f"team-{suffix()}", "org_id": org_id, **policy},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 201, response.text
    team = await committed.get(Team, uuid.UUID(response.json()["id"]))
    assert team is not None
    return team


# --------------------------------------------------------------------------- definitions


async def test_crud_plugin_validation_and_plugin_listing(client, plugin) -> None:
    guardrail = created(client)
    assert guardrail["mode"] == "enforce"
    assert guardrail["on_error"] == "fail_closed"
    assert guardrail["max_body_bytes"] == 4 * 1024 * 1024
    assert guardrail["plugin"] == {
        "plugin": "pii_redact",
        "params": {"action": "redact"},
        "timeout_ms": 0,
    }

    names = {
        item["name"]
        for item in client.get("/api/v1/guardrails", headers=ADMIN_AUTH).json()["items"]
    }
    assert guardrail["name"] in names

    plugins = client.get(
        "/api/v1/plugins", params={"kind": "llm-middleware"}, headers=ADMIN_AUTH
    ).json()["items"]
    assert [item["name"] for item in plugins] == ["pii_redact"]

    assert create(client, name=guardrail["name"]).status_code == 409
    assert create(client, plugin="no_such_plugin").status_code == 422
    # The reported schema decides the params: an unknown action and a missing key are 422.
    assert create(client, params={"action": "explode"}).status_code == 422
    assert create(client, params={}).status_code == 422

    path = f"/api/v1/guardrails/{guardrail['id']}"
    updated = client.patch(
        path, json={"mode": "monitor", "params": {"action": "deny"}}, headers=ADMIN_AUTH
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["mode"] == "monitor"
    assert updated.json()["plugin"]["params"] == {"action": "deny"}

    assert client.delete(path, headers=ADMIN_AUTH).status_code == 204
    assert client.get(path, headers=ADMIN_AUTH).status_code == 404


async def test_force_saves_past_a_gateway_that_lacks_the_plugin(
    client, plugin, committed: AsyncSession, api_scope: str
) -> None:
    # A second, connected gateway without the plugin would NACK the version that uses it.
    await report_plugins(committed, api_scope, f"{PREFIX}other", {}, connected=True)
    await report_plugins(
        committed,
        api_scope,
        f"{PREFIX}stale",
        {("llm-middleware", "pii_mask"): (NAME_PARAMS, None)},
        connected=False,
    )
    refused = create(client, plugin="pii_mask", params={})
    assert refused.status_code == 422, refused.text
    assert "gateways lack" in refused.json()["error"]["message"]
    forced = create(client, plugin="pii_mask", params={}, force=True)
    assert forced.status_code == 201, forced.text
    saved = await committed.scalar(
        select(AuditLog.id).where(
            AuditLog.action == "guardrail.force_save", AuditLog.resource_id == forced.json()["id"]
        )
    )
    assert saved is not None


# --------------------------------------------------------------------------- roles


async def test_scope_roles(client, plugin, committed: AsyncSession) -> None:
    org = create_org(client)
    team = await create_team(client, committed, org["id"])
    team_admin, team_admin_token = await user_with_token(committed)
    await make_member(committed, team, team_admin, role=TeamRole.ADMIN)
    member, member_token = await user_with_token(committed)
    await make_member(committed, team, member)
    colleague, _ = await user_with_token(committed)
    await make_member(committed, team, colleague)
    admin_key = await make_key(committed, team, team_admin)
    member_key = await make_key(committed, team, member)
    colleague_key = await make_key(committed, team, colleague)
    await committed.commit()
    team_admin_auth = auth(team_admin_token)
    member_auth = auth(member_token)

    guardrail = created(client)
    gid = guardrail["id"]
    # A team admin may bind a key of the team, and a service account's key needs
    # SERVICE_ACCOUNT_MANAGE instead; the team and the org are out of their reach.
    assert attach(client, gid, headers=team_admin_auth, key_id=str(admin_key.id)).status_code == 201
    team_binding = attach(client, gid, headers=team_admin_auth, team_id=str(team.id))
    assert team_binding.status_code == 403, team_binding.text
    # The org is visible only to its admins: anyone else gets the read path's 404.
    org_binding = attach(client, gid, headers=team_admin_auth, org_id=org["id"])
    assert org_binding.status_code == 404, org_binding.text
    name_binding = attach(client, gid, headers=team_admin_auth, name_id=str(uuid.uuid4()))
    assert name_binding.status_code == 403, name_binding.text

    # The installation admin may bind the org, the team and a catalog name.
    for scope in ({"org_id": org["id"]}, {"team_id": str(team.id)}, {"name_id": str(uuid.uuid4())}):
        response = attach(client, gid, **scope)
        # A name binding needs a real catalog name; a random id is a 404.
        assert response.status_code in (201, 404), response.text

    # A member reads the bindings of their own key but cannot add one.
    response = attach(client, gid, headers=member_auth, key_id=str(member_key.id))
    assert response.status_code == 403, response.text
    await committed.commit()
    theirs = listed_for_scope(
        client, headers=member_auth, zone=member_key.zone, key_id=str(member_key.id)
    )
    assert [item["name"] for item in theirs] == []
    mine = listed_for_scope(
        client, headers=team_admin_auth, zone=admin_key.zone, key_id=str(admin_key.id)
    )
    assert [item["name"] for item in mine] == [guardrail["name"]]
    # The scope listing carries the binding id, so the team admin can also detach it.
    detached = client.delete(
        f"/api/v1/guardrails/{gid}/attachments/{mine[0]['attachment_id']}",
        headers=team_admin_auth,
    )
    assert detached.status_code == 204, detached.text
    assert (
        listed_for_scope(
            client, headers=team_admin_auth, zone=admin_key.zone, key_id=str(admin_key.id)
        )
        == []
    )
    # Another member's key is not readable.
    other = client.get(
        "/api/v1/guardrail-attachments",
        params={"zone": colleague_key.zone, "key_id": str(colleague_key.id)},
        headers=member_auth,
    )
    assert other.status_code == 403, other.text


async def test_attachments_are_unique_and_zone_scoped(
    client, plugin, committed: AsyncSession
) -> None:
    org = create_org(client)
    team = await create_team(client, committed, org["id"])
    key = await make_key(committed, team, (await user_with_token(committed))[0])
    await committed.commit()
    guardrail = created(client)
    gid = guardrail["id"]

    assert attach(client, gid, org_id=org["id"]).status_code == 201
    duplicate = attach(client, gid, org_id=org["id"])
    assert duplicate.status_code == 409, duplicate.text
    assert attach(client, gid, key_id=str(key.id)).status_code == 201
    wrong_zone = attach(client, gid, zone="no-such-zone", key_id=str(key.id))
    assert wrong_zone.status_code == 404, wrong_zone.text
    unknown = attach(client, gid, name_id=str(uuid.uuid4()))
    assert unknown.status_code == 404, unknown.text

    rows = client.get(f"/api/v1/guardrails/{gid}/attachments", headers=ADMIN_AUTH).json()["items"]
    assert len(rows) == 2
    attachment = next(row for row in rows if row["org_id"] == org["id"])
    url = f"/api/v1/guardrails/{gid}/attachments/{attachment['id']}"
    assert client.delete(url, headers=ADMIN_AUTH).status_code == 204
    assert client.delete(url, headers=ADMIN_AUTH).status_code == 404


# --------------------------------------------------------------------------- cap


async def test_more_than_four_guardrails_on_one_key_is_refused(
    client, plugin, committed: AsyncSession
) -> None:
    team = await make_team(committed)
    key = await make_key(committed, team, (await user_with_token(committed))[0])
    await committed.commit()
    guardrails = [created(client) for _ in range(4)]
    for guardrail in guardrails:
        assert attach(client, guardrail["id"], key_id=str(key.id)).status_code == 201
    fifth = created(client)
    refused = attach(client, fifth["id"], key_id=str(key.id))
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "guardrail_limit"
    assert "at most 4" in refused.json()["error"]["message"]
    assert (
        await committed.scalar(
            select(func.count())
            .select_from(GuardrailAttachment)
            .where(GuardrailAttachment.key_id == key.id)
        )
        == 4
    )


async def test_the_cap_counts_teams_that_have_no_key_yet(
    client, plugin, committed: AsyncSession
) -> None:
    """Org + team bindings bound the list the team's first key will get; key creation runs
    no cap check, so a keyless team must not slip past it."""
    org = create_org(client)
    team = await create_team(client, committed, org["id"])
    await committed.commit()
    for _ in range(3):
        assert attach(client, created(client)["id"], org_id=org["id"]).status_code == 201
    assert attach(client, created(client)["id"], team_id=str(team.id)).status_code == 201
    refused = attach(client, created(client)["id"], team_id=str(team.id))
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "guardrail_limit"


async def test_attaching_in_a_new_zone_checks_its_gateways(
    client, plugin, committed: AsyncSession
) -> None:
    other = f"{PREFIX}{suffix()}"[:60]
    await ensure_zone(committed, other)
    # One gateway of `other` has the plugin, one does not.
    await report_plugins(
        committed,
        other,
        f"{PREFIX}with",
        {("llm-middleware", "pii_redact"): (PARAMS, None)},
        connected=True,
    )
    await report_plugins(committed, other, f"{PREFIX}without", {}, connected=True)
    team = await make_team(committed)
    key = await make_key(committed, team, (await user_with_token(committed))[0], zone=other)
    await committed.commit()
    gid = created(client)["id"]
    # A gateway of `other` lacks the plugin: refused unless forced, and the force audited.
    refused = attach(client, gid, zone=other, key_id=str(key.id))
    assert refused.status_code == 422, refused.text
    forced = attach(client, gid, zone=other, key_id=str(key.id), force=True)
    assert forced.status_code == 201, forced.text
    assert await committed.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == "guardrail.force_save", AuditLog.resource_id == gid)
    )


async def test_an_org_admin_binds_its_own_org_only(
    client, plugin, committed: AsyncSession, api_scope: str
) -> None:
    org = create_org(client)
    other = create_org(client)
    admin, token = await user_with_token(committed)
    await make_org_admin(committed, await committed.get(Org, uuid.UUID(org["id"])), admin)
    await committed.commit()
    guardrail = created(client)

    bound = attach(client, guardrail["id"], headers=auth(token), org_id=org["id"])
    assert bound.status_code == 201, bound.text
    listed = listed_for_scope(client, headers=auth(token), zone=api_scope, org_id=org["id"])
    assert [item["name"] for item in listed] == [guardrail["name"]]
    removed = client.delete(
        f"/api/v1/guardrails/{guardrail['id']}/attachments/{listed[0]['attachment_id']}",
        headers=auth(token),
    )
    assert removed.status_code == 204, removed.text

    # Another org's bindings are not the org admin's to read or write.
    elsewhere = attach(client, guardrail["id"], headers=auth(token), org_id=other["id"])
    assert elsewhere.status_code == 404, elsewhere.text
    outsider = (await user_with_token(committed))[1]
    await committed.commit()
    hidden = client.get(
        "/api/v1/guardrail-attachments",
        params={"zone": api_scope, "org_id": org["id"]},
        headers=auth(outsider),
    )
    assert hidden.status_code == 404, hidden.text
    assert (
        attach(client, guardrail["id"], headers=auth(outsider), org_id=org["id"]).status_code == 404
    )


# --------------------------------------------------------------------------- cascade and reads


async def test_delete_cascades_attachments_with_audit(
    client, plugin, committed: AsyncSession
) -> None:
    org = create_org(client)
    team = await create_team(client, committed, org["id"])
    guardrail = created(client)
    gid = guardrail["id"]
    assert attach(client, gid, org_id=org["id"]).status_code == 201
    assert attach(client, gid, team_id=str(team.id)).status_code == 201
    assert client.delete(f"/api/v1/guardrails/{gid}", headers=ADMIN_AUTH).status_code == 204

    assert (
        await committed.scalar(
            select(func.count())
            .select_from(GuardrailAttachment)
            .where(GuardrailAttachment.guardrail_id == uuid.UUID(gid))
        )
        == 0
    )
    actions = await committed.execute(select(AuditLog.action).where(AuditLog.resource_id == gid))
    recorded = list(actions.scalars())
    assert recorded.count("guardrail.detach") == 2
    assert "guardrail.delete" in recorded


async def test_own_keys_show_their_guardrails(client, plugin, committed: AsyncSession) -> None:
    team = await make_team(committed)
    member, token = await user_with_token(committed)
    await make_member(committed, team, member)
    key = await make_key(committed, team, member)
    await committed.commit()
    guardrail = created(client)
    assert attach(client, guardrail["id"], key_id=str(key.id)).status_code == 201

    response = client.get("/api/v1/users/me/keys", headers=auth(token))
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == str(key.id))
    assert row["guardrails"] == [guardrail["name"]]


def test_attachment_scopes_require_exactly_one(client, plugin) -> None:
    guardrail = created(client)
    response = client.post(
        f"/api/v1/guardrails/{guardrail['id']}/attachments",
        json={"org_id": str(uuid.uuid4()), "team_id": str(uuid.uuid4())},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 422, response.text
