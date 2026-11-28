"""Gateway config warnings in the admin API (P0-4).

`GET /gateways` mirrors each stream's `ConfigWarning` list and `Hello.visible_env`; the
upstream, MCP server and A2A agent reads name the connected gateways of their own zone that
report a missing credential for them. A warning's `name` is `<target>:<name>`, so entities
of one name in the three namespaces stay apart.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane.models import GatewaySession, Zone
from tests.api.helpers import ADMIN_AUTH, auth, suffix, user_with_token

MISSING = "credential_missing"


def _warning(name: str, reason: str = "not set") -> dict[str, str]:
    return {"kind": MISSING, "name": name, "reason": reason}


async def _gateway(
    committed: AsyncSession,
    zone: str,
    gateway_id: str,
    *,
    connected: bool = True,
    warnings: list[dict[str, str]] | None = None,
    visible_env: list[str] | None = None,
    capabilities: list[str] | None = None,
) -> None:
    now = datetime.now(UTC)
    committed.add(
        GatewaySession(
            zone=zone,
            gateway_id=gateway_id,
            session_id=uuid.uuid4(),
            connected=connected,
            config_warnings=warnings or [],
            visible_env=visible_env or [],
            capabilities=["config_warnings"] if capabilities is None else capabilities,
            connected_at=now,
            disconnected_at=None if connected else now,
            last_seen_at=now,
        )
    )
    await committed.commit()


def _upstream(client, name: str, **body) -> dict:
    response = client.post(
        "/api/v1/upstreams",
        json={"name": name, "kind": "vllm", "base_url": "http://vllm.test/v1", **body},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 201, response.text
    return response.json()


def _mcp_server(client, name: str) -> dict:
    response = client.post(
        "/api/v1/mcp-servers",
        json={"name": name, "url": "http://mcp.test/mcp"},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 201, response.text
    return response.json()


def _agent(client, name: str) -> dict:
    response = client.post(
        "/api/v1/a2a-agents",
        json={"name": name, "url": "http://agent.test/a2a"},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 201, response.text
    return response.json()


def _by_id(items: list[dict], item_id: str) -> dict:
    return next(item for item in items if item["id"] == item_id)


async def test_gateways_expose_warnings_and_visible_env(client, committed, api_scope) -> None:
    connected = f"gw-on-{suffix()}"
    offline = f"gw-off-{suffix()}"
    await _gateway(
        committed,
        api_scope,
        connected,
        warnings=[_warning("upstream:vllm-a", "LUMEWARP_VLLM_KEY is not set")],
        visible_env=["PATH", "OPENAI_API_KEY"],
    )
    await _gateway(
        committed,
        api_scope,
        offline,
        connected=False,
        warnings=[_warning("mcp:search")],
        visible_env=["PATH"],
    )

    items = client.get("/api/v1/gateways?limit=500", headers=ADMIN_AUTH).json()["items"]
    online = next(item for item in items if item["gateway_id"] == connected)
    assert online["config_warnings"] == [
        {
            "kind": MISSING,
            "name": "upstream:vllm-a",
            "reason": "LUMEWARP_VLLM_KEY is not set",
        }
    ]
    assert online["visible_env"] == ["PATH", "OPENAI_API_KEY"]
    # The last mirror of a disconnected gateway stays readable on its row.
    stale = next(item for item in items if item["gateway_id"] == offline)
    assert stale["config_warnings"] == [_warning("mcp:search")]
    assert stale["visible_env"] == ["PATH"]


async def test_upstream_credential_missing_and_env_visibility(client, committed, api_scope) -> None:
    name = f"up-{suffix()}"
    upstream = _upstream(client, name, api_key_ref="LUMEWARP_VLLM_KEY")
    blind = _upstream(client, f"{name}-blind", api_key_ref="LUMEWARP_UNSET_KEY")
    unkeyed = _upstream(client, f"{name}-plain")
    other = _upstream(client, f"{name}-other")

    await _gateway(
        committed,
        api_scope,
        "gw-a",
        warnings=[_warning(f"upstream:{name}"), _warning("upstream:someone-else")],
        visible_env=["PATH"],
    )
    await _gateway(
        committed,
        api_scope,
        "gw-b",
        warnings=[_warning(f"upstream:{name}")],
        visible_env=["LUMEWARP_VLLM_KEY"],
    )
    # Disconnected gateways count for neither field.
    await _gateway(
        committed,
        api_scope,
        "gw-c",
        connected=False,
        warnings=[_warning(f"upstream:{other['name']}")],
        visible_env=["LUMEWARP_UNSET_KEY"],
    )

    detail = client.get(f"/api/v1/upstreams/{upstream['id']}", headers=ADMIN_AUTH).json()
    assert detail["credential_missing_gateways"] == ["gw-a", "gw-b"]
    assert detail["credential_env_visible"] is True

    blind_detail = client.get(f"/api/v1/upstreams/{blind['id']}", headers=ADMIN_AUTH).json()
    assert blind_detail["credential_missing_gateways"] == []
    # Some connected gateway exists, but none lists this env name.
    assert blind_detail["credential_env_visible"] is False

    # No api_key_ref means the env note does not apply.
    plain_detail = client.get(f"/api/v1/upstreams/{unkeyed['id']}", headers=ADMIN_AUTH).json()
    assert plain_detail["credential_missing_gateways"] == []
    assert plain_detail["credential_env_visible"] is None
    # Only the disconnected gateway named this upstream.
    other_detail = client.get(f"/api/v1/upstreams/{other['id']}", headers=ADMIN_AUTH).json()
    assert other_detail["credential_missing_gateways"] == []

    listed = client.get("/api/v1/upstreams?limit=500", headers=ADMIN_AUTH).json()["items"]
    assert _by_id(listed, upstream["id"])["credential_missing_gateways"] == ["gw-a", "gw-b"]
    assert _by_id(listed, blind["id"])["credential_env_visible"] is False


async def test_mcp_and_a2a_share_a_name_without_crossing_warnings(
    client, committed, api_scope
) -> None:
    shared = f"target-{suffix()}"
    upstream = _upstream(client, shared)
    server = _mcp_server(client, shared)
    agent = _agent(client, shared)

    await _gateway(
        committed,
        api_scope,
        "gw-a",
        warnings=[
            _warning(f"upstream:{shared}"),
            _warning(f"mcp:{shared}"),
        ],
    )
    await _gateway(
        committed,
        api_scope,
        "gw-b",
        warnings=[_warning(f"a2a:{shared}")],
    )
    # A disconnected gateway's last report names both entities but does not count.
    await _gateway(
        committed,
        api_scope,
        "gw-c",
        connected=False,
        warnings=[_warning(f"mcp:{shared}"), _warning(f"a2a:{shared}")],
    )

    assert client.get(f"/api/v1/upstreams/{upstream['id']}", headers=ADMIN_AUTH).json()[
        "credential_missing_gateways"
    ] == ["gw-a"]
    server_detail = client.get(f"/api/v1/mcp-servers/{server['id']}", headers=ADMIN_AUTH).json()
    assert server_detail["credential_missing_gateways"] == ["gw-a"]
    agent_detail = client.get(f"/api/v1/a2a-agents/{agent['id']}", headers=ADMIN_AUTH).json()
    assert agent_detail["credential_missing_gateways"] == ["gw-b"]

    servers = client.get("/api/v1/mcp-servers?limit=500", headers=ADMIN_AUTH).json()["items"]
    assert _by_id(servers, server["id"])["credential_missing_gateways"] == ["gw-a"]
    agents = client.get("/api/v1/a2a-agents?limit=500", headers=ADMIN_AUTH).json()["items"]
    assert _by_id(agents, agent["id"])["credential_missing_gateways"] == ["gw-b"]


async def test_zone_separation(client, committed, api_scope) -> None:
    other_zone = f"zone-{suffix()}"
    committed.add(Zone(id=other_zone, name=other_zone))
    await committed.commit()
    name = f"up-{suffix()}"
    here = _upstream(client, name, api_key_ref="LUMEWARP_VLLM_KEY")
    there = _upstream(client, name, zone=other_zone, api_key_ref="LUMEWARP_VLLM_KEY")

    await _gateway(
        committed,
        api_scope,
        "gw-here",
        warnings=[_warning(f"upstream:{name}")],
        visible_env=["LUMEWARP_VLLM_KEY"],
    )
    await _gateway(
        committed,
        other_zone,
        "gw-there",
        warnings=[_warning(f"upstream:{name}")],
        visible_env=[],
    )

    assert client.get(f"/api/v1/upstreams/{here['id']}", headers=ADMIN_AUTH).json()[
        "credential_missing_gateways"
    ] == ["gw-here"]
    there_detail = client.get(f"/api/v1/upstreams/{there['id']}", headers=ADMIN_AUTH).json()
    assert there_detail["credential_missing_gateways"] == ["gw-there"]
    assert there_detail["credential_env_visible"] is False
    assert (
        client.get("/api/v1/gateways?limit=500", headers=ADMIN_AUTH).json()["items"][0][
            "gateway_id"
        ]
        == "gw-here"
    )
    other_items = client.get(
        f"/api/v1/gateways?zone={other_zone}&limit=500", headers=ADMIN_AUTH
    ).json()["items"]
    assert [item["gateway_id"] for item in other_items] == ["gw-there"]


async def test_read_permissions_are_unchanged(client, committed) -> None:
    _, secret = await user_with_token(committed)
    await committed.commit()
    for path in (
        "/api/v1/gateways",
        "/api/v1/upstreams",
        "/api/v1/mcp-servers",
        "/api/v1/a2a-agents",
    ):
        assert client.get(path, headers=auth(secret)).status_code == 403, path


async def test_env_visibility_is_unknown_for_a_gateway_without_the_capability(
    client, committed, api_scope
) -> None:
    upstream = _upstream(client, f"up-{suffix()}", api_key_ref="LUMEWARP_VLLM_KEY")
    # An older gateway never sends visible_env: absence of the name proves nothing.
    await _gateway(committed, api_scope, "gw-old", capabilities=[])
    detail = client.get(f"/api/v1/upstreams/{upstream['id']}", headers=ADMIN_AUTH).json()
    assert detail["credential_env_visible"] is None
    await _gateway(committed, api_scope, "gw-new", visible_env=["PATH"])
    detail = client.get(f"/api/v1/upstreams/{upstream['id']}", headers=ADMIN_AUTH).json()
    assert detail["credential_env_visible"] is False
