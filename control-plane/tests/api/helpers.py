"""Committed-row builders and HTTP helpers for the API tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane._proto.lumewarp.config.v1 import config_service_pb2 as cpb
from lumewarp_control_plane.auth import sessions
from lumewarp_control_plane.ids import uuid7
from lumewarp_control_plane.models import (
    ApiKey,
    InstallationAdmin,
    InstallationRole,
    PersonalAccessToken,
    RequestOutcome,
    ScopeType,
    TrafficKind,
    UsageEvent,
    UsageState,
    UsageTotal,
    User,
    Zone,
)
from lumewarp_control_plane.security import SecretKind, generate_secret
from lumewarp_control_plane.usage import rollup as usage_rollup
from tests.factories import make_user


@event.listens_for(UsageEvent, "after_insert")
def _write_rollup_for_stored_event(mapper, connection, target: UsageEvent) -> None:
    """Keep `usage_rollup` in step with a row a test stores directly.

    `/usage` reads the rollup, so a helper-built event must land there too, in the same
    transaction as the detail row (a rollback takes both away). `usage.ingest` writes its
    own rollup from the bulk insert, which never emits mapper events.
    """
    connection.execute(
        usage_rollup.upsert_statement(
            [usage_rollup.rollup_row(usage_rollup.values_from_event(target))]
        )
    )


def app_zone(client) -> str:
    """The zone the test app was configured with (the default for a record without one)."""
    return client.app.state.settings.zone


def create_model(
    client,
    upstream_id,
    *,
    name: str | None = None,
    model_type: str = "llm",
    upstream_model: str = "real-name",
    zone: str | None = None,
    deploy: bool = True,
    **body,
) -> dict:
    """Create a model through the API and deploy it on `upstream_id` in one zone.

    `chat_check` in `body` belongs to the deployment, so it goes there; everything else is
    the model definition. Returns the model as `GET /models/{id}` renders it.
    """
    chat_check = body.pop("chat_check", None)
    payload = {"name": name or f"model-{suffix()}", "model_type": model_type, **body}
    response = client.post("/api/v1/models", json=payload, headers=ADMIN_AUTH)
    assert response.status_code == 201, response.text
    model = response.json()
    if deploy:
        deployment = {"upstream_id": upstream_id, "upstream_model": upstream_model}
        if chat_check is not None:
            deployment["chat_check"] = chat_check
        response = client.put(
            f"/api/v1/models/{model['id']}/deployments/{zone or app_zone(client)}",
            json=deployment,
            headers=ADMIN_AUTH,
        )
        assert response.status_code == 200, response.text
        response = client.get(f"/api/v1/models/{model['id']}", headers=ADMIN_AUTH)
        assert response.status_code == 200, response.text
        model = response.json()
    return model


def deployment_of(model: dict, zone: str | None = None) -> dict:
    """The model's one deployment (or the one in `zone`)."""
    deployments = model["deployments"]
    if zone is None:
        assert len(deployments) == 1, deployments
        return deployments[0]
    return next(item for item in deployments if item["zone"] == zone)


def put_zone_limits(client, zone: str, owner: dict[str, str], **limits) -> dict:
    """`PUT /zones/{zone}/limits` as an installation admin."""
    response = client.put(
        f"/api/v1/zones/{zone}/limits",
        json={**owner, **limits},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 200, response.text
    return response.json()


def put_member_defaults(client, zone: str, team_id: str, **limits) -> dict:
    response = client.put(
        f"/api/v1/zones/{zone}/member-defaults",
        json={"team_id": team_id, **limits},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def set_playground_url(client, session, url: str = "http://gateway:4000") -> None:
    """Point the default zone's Playground at a gateway, as an administrator would."""
    zone = await session.get(Zone, client.app.state.settings.zone)
    assert zone is not None
    zone.playground_gateway_url = url
    await session.commit()


def auth(secret: str) -> dict[str, str]:
    if secret.startswith("session:"):
        token = secret.removeprefix("session:")
        return {
            "Cookie": f"{sessions.COOKIE_NAME}={token}",
            "X-Lumewarp-CSRF": sessions.csrf_token(token),
        }
    return {"Authorization": f"Bearer {secret}"}


ADMIN_AUTH = auth("session:test-admin-session")


def suffix() -> str:
    return uuid7().hex[-10:]


def create_org(client, name: str | None = None, **policy) -> dict:
    """An org through the API (installation admin)."""
    response = client.post(
        "/api/v1/orgs",
        json={"name": name or f"org-{suffix()}", **policy},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def user_with_token(
    session: AsyncSession,
    *,
    installation_admin: bool = False,
    email: str | None = None,
    active: bool = True,
) -> tuple[User, str]:
    user = await make_user(
        session,
        email=email,
        display_name="test user",
        is_active=active,
    )
    if installation_admin:
        session.add(InstallationAdmin(user_id=user.id, role=InstallationRole.ADMIN))
        token = await sessions.create_session(session, user.id, 3600)
        await session.flush()
        return user, "session:" + token
    new = generate_secret(SecretKind.PAT)
    session.add(
        PersonalAccessToken(
            user_id=user.id,
            name="test token",
            token_hash=new.hash,
            display_prefix=new.display_prefix,
        )
    )
    await session.flush()
    return user, new.secret


def usage_event(
    key: ApiKey,
    *,
    ts: datetime | None = None,
    requested: str = "mock",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    cost_nano_usd: int = 1000,
    cost_known: bool = True,
    kind: TrafficKind = TrafficKind.LLM,
    target: str = "",
    method: str = "",
    tool: str = "",
    guardrail_action: str | None = None,
    guardrail_name: str | None = None,
) -> UsageEvent:
    """A stored row. A non-LLM row names no model, tokens or cost (usage.proto)."""
    ts = ts or datetime.now(UTC)
    llm = kind is TrafficKind.LLM
    return UsageEvent(
        request_id=uuid.uuid4(),
        gateway_id="gw-test",
        ts=ts,
        key_id=key.id,
        team_id=key.team_id,
        zone=key.zone,
        owner_kind=key.owner_kind,
        owner_id=key.owner_id,
        kind=kind,
        target=target,
        method=method,
        tool=tool,
        requested=requested if llm else "",
        model="dep" if llm else "",
        endpoint=requested,
        status=200,
        stream=False,
        prompt_tokens=prompt_tokens if llm else 0,
        completion_tokens=completion_tokens if llm else 0,
        cost_nano_usd=cost_nano_usd if llm else 0,
        cost_known=cost_known if llm else False,
        duration_ms=10,
        config_version=1,
        usage_state=UsageState.REPORTED,
        outcome=RequestOutcome.COMPLETED,
        guardrail_action=guardrail_action,
        guardrail_name=guardrail_name,
    )


def usage_total(
    scope_type: ScopeType,
    scope_id: uuid.UUID,
    *,
    window_start: datetime,
    requests: int = 1,
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    cost_nano_usd: int = 1000,
    unknown_cost_count: int = 0,
    zone: str | None = None,
) -> UsageTotal:
    from tests import factories

    return UsageTotal(
        zone=zone or factories.DEFAULT_ZONE,
        scope_type=scope_type,
        scope_id=scope_id,
        window_start=window_start,
        request_count=requests,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_nano_usd=cost_nano_usd,
        unknown_cost_count=unknown_cost_count,
    )


async def report_plugins(
    session,
    scope: str,
    gateway_id: str,
    plugins: dict[tuple[str, str] | str, tuple[dict | str, dict | str]] | None = None,
    *,
    connected: bool = False,
    last_seen_at=None,
    capabilities: list[str] | None = None,
) -> None:
    """A gateway as Hello leaves it: its session row and the reports of its Hello.

    A call with an existing `gateway_id` replaces that gateway's session and reports, as
    another Hello for a gateway does. A key names a router strategy by name, or any plugin
    by `(kind, name)`; the value is (params schema, member schema), each a dict or the raw
    text a gateway sends, and the member schema is a router strategy's.
    """
    import hashlib
    import json
    from datetime import UTC, datetime

    from sqlalchemy.dialects.postgresql import insert

    from lumewarp_control_plane._proto.lumewarp.config.v1 import config_service_pb2 as cpb
    from lumewarp_control_plane.compiler.plugins import (
        BUILTIN_PLUGINS,
        CAPABILITY_PREFIX,
        normalize_hello,
        replace_gateway_plugins,
    )
    from lumewarp_control_plane.models import GatewaySession

    proto_kind = {
        "router-strategy": cpb.PLUGIN_KIND_ROUTER_STRATEGY,
        "upstream-auth": cpb.PLUGIN_KIND_UPSTREAM_AUTH,
        "a2a-middleware": cpb.PLUGIN_KIND_A2A_MIDDLEWARE,
        "llm-middleware": cpb.PLUGIN_KIND_LLM_MIDDLEWARE,
    }
    named = {
        ("router-strategy", name) if isinstance(name, str) else name: schemas
        for name, schemas in (plugins or {}).items()
    }
    now = datetime.now(UTC)
    if capabilities is None:
        capabilities = [
            f"{CAPABILITY_PREFIX[kind]}:{name}"
            for kind, builtin in BUILTIN_PLUGINS.items()
            for name in builtin
        ]
        capabilities += [f"{CAPABILITY_PREFIX[kind]}:{name}" for kind, name in named]
    values = {
        "connected": connected,
        "capabilities": capabilities,
        "last_seen_at": last_seen_at or now,
        "connected_at": now,
    }
    await session.execute(
        insert(GatewaySession)
        .values(zone=scope, gateway_id=gateway_id, **values)
        .on_conflict_do_update(index_elements=["zone", "gateway_id"], set_=values)
    )
    text = lambda schema: schema if isinstance(schema, str) else json.dumps(schema)  # noqa: E731
    reported = []
    for (kind, name), (params, member) in named.items():
        router = {"member_schema_json": text(member)} if member is not None else {}
        reported.append(
            cpb.PluginDescriptor(
                kind=proto_kind[kind],
                name=name,
                title=name.title(),
                description="Reported.",
                builtin=True,
                params_schema_json=text(params),
                router=cpb.RouterStrategyInfo(**router),
                wasm_sha256="",
                digest=hashlib.sha256(
                    text(params).encode() + text(member or "").encode()
                ).hexdigest(),
            )
        )
    normalized = normalize_hello(cpb.Hello(plugins=reported))
    await replace_gateway_plugins(session, scope, gateway_id, normalized.plugins, now)
    await session.commit()


class FakeRegistry:
    """The probe seam the API awaits; no gRPC stream in these tests."""

    def __init__(
        self,
        result: cpb.ProbeResult | None = None,
        error: Exception | None = None,
        gateway_id: str = "gw-test",
    ) -> None:
        self.result = result
        self.error = error
        self.gateway_id = gateway_id
        self.calls: list[tuple] = []

    async def probe(
        self,
        zone: str,
        upstream: str,
        model: str = "",
        *,
        plugin: str | None = None,
        list_models: bool = False,
        timeout_seconds: float = 15.0,
    ) -> tuple[str, cpb.ProbeResult]:
        self.calls.append((zone, upstream, model, plugin, list_models, timeout_seconds))
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.gateway_id, self.result


class FakeGrpcServer(SimpleNamespace):
    """What stop_background expects of a server, plus the registry the API reads."""

    async def stop(self, grace: float) -> None:
        return None


def use_registry(client, registry: FakeRegistry) -> None:
    """Attach a fake to the gRPC server slot the API reads (background is off in tests)."""
    client.app.state.runtime.grpc_server = FakeGrpcServer(session_registry=registry)


async def publish_zones(api_engine, *zones: str) -> None:
    """Compile and store a config version for each zone (every live zone when none is
    named), as the compiler loop would."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from lumewarp_control_plane.compiler.publish import publish_pending
    from lumewarp_control_plane.models import Zone
    from lumewarp_control_plane.outbox import enqueue_recompile

    async with AsyncSession(api_engine) as session, session.begin():
        if not zones:
            zones = tuple(await session.scalars(select(Zone.id).where(Zone.archived_at.is_(None))))
        for zone in zones:
            await enqueue_recompile(session, "test", zone)
    factory = async_sessionmaker(api_engine, expire_on_commit=False)
    for zone in zones:
        await publish_pending(factory, zone, require_local_membership=True)
