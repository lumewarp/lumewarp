"""Routing: upstreams and the catalog (models, aliases, routers, /catalog).

Router validation mirrors the gateway (snapshot.rs::validate / validate_split and
router.rs::RoutingTable::compile) so a write the API accepts never makes the gateway NACK.
Every catalog write holds the hierarchy lock, so the name and reference checks are exact.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request, Response, status
from pydantic import SecretStr
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane import audit, catalog, sealing, upstream_client
from lumewarp_control_plane.api import gateway_warnings
from lumewarp_control_plane.api.common import (
    LimitDep,
    SessionDep,
    SettingsDep,
    conflict,
    default_zone,
    enqueue_recompile,
    lock_hierarchy,
    mutation,
    uuid_page,
    validation_error,
)
from lumewarp_control_plane.api.policy import ensure_unique_ids
from lumewarp_control_plane.api.schemas import (
    AliasCreate,
    AliasOut,
    AliasUpdate,
    CatalogEntryOut,
    ChatCheckIn,
    ChatCheckOut,
    CircuitBreakerIn,
    HealthCheckIn,
    HealthState,
    ModelCreate,
    ModelDeploymentIn,
    ModelDeploymentOut,
    ModelOut,
    ModelTestIn,
    ModelTestOut,
    ModelUpdate,
    Page,
    ProbeOut,
    ProbeResultOut,
    RetryPolicyIn,
    RetryPolicyOut,
    RouterCreate,
    RouterMemberIn,
    RouterMemberOut,
    RouterOut,
    RouterUpdate,
    TrafficSplitIn,
    TrafficSplitOut,
    UpstreamAuthIn,
    UpstreamCreate,
    UpstreamModelInfoOut,
    UpstreamModelsOut,
    UpstreamOut,
    UpstreamTestIn,
    UpstreamTestOut,
    UpstreamUpdate,
    ZoneId,
    validate_model_settings,
)
from lumewarp_control_plane.authz import Action, Authz
from lumewarp_control_plane.compiler.plugins import (
    PluginRegistry,
    PluginRejected,
    audit_forced,
    audit_target_forced,
    load_plugins,
    member_settings,
    params_problem,
    router_problem,
    validate_plugin_params,
)
from lumewarp_control_plane.compiler.validate import (
    accepted_reasoning_levels,
    router_reasoning_problem,
)
from lumewarp_control_plane.errors import ApiError, not_found
from lumewarp_control_plane.grpc import (
    ProbeConfigPending,
    ProbeGatewayGone,
    ProbeTimeout,
    ProbeUnavailable,
    SessionRegistry,
    registry_for,
)
from lumewarp_control_plane.model_types import catalog_types
from lumewarp_control_plane.models import (
    Alias,
    CatalogKind,
    CatalogName,
    GatewaySession,
    Model,
    ModelDeployment,
    ModelType,
    PluginKind,
    Router,
    RouterFallback,
    RouterMember,
    RouterSplit,
    RouterSplitMember,
    StickyBy,
    Upstream,
    UpstreamKind,
    Zone,
)
from lumewarp_control_plane.settings import Settings

router = APIRouter(tags=["routing"])


def _non_null(body: object, *fields: str) -> None:
    supplied = body.model_fields_set  # type: ignore[attr-defined]
    for name in fields:
        if name in supplied and getattr(body, name) is None:
            raise validation_error(name, "cannot be null")


async def _claim(session: AsyncSession, name: str, kind: CatalogKind) -> CatalogName:
    try:
        return await catalog.claim_name(session, name, kind)
    except catalog.NameProblem as exc:
        raise validation_error("name", str(exc)) from exc


async def _rename(session: AsyncSession, name_id: uuid.UUID, new_name: str) -> str:
    try:
        return await catalog.rename(session, name_id, new_name)
    except catalog.NameProblem as exc:
        raise validation_error("name", str(exc)) from exc


async def _delete_catalog_item(
    session: AsyncSession, authz: Any, row: Model | Alias | Router
) -> None:
    """409 while referenced; otherwise delete the row, its name and its (audited) grants."""
    used_by = await catalog.referrers(session, row.id)
    if used_by:
        raise conflict(f"{row.name!r} is referenced by: {', '.join(used_by)}")
    await catalog.audit_grant_removal(session, [(row.id, row.name)], principal=authz.principal)
    await session.delete(row)
    await session.flush()
    await catalog.delete_name(session, row.id)


async def _existing_models(session: AsyncSession, ids: list[uuid.UUID], field_name: str) -> None:
    """Members and fallbacks are models: an alias, a router or an unknown id is a 422."""
    if not ids:
        return
    found = set((await session.scalars(select(Model.name_id).where(Model.name_id.in_(ids)))).all())
    missing = [str(item) for item in ids if item not in found]
    if missing:
        raise validation_error(field_name, f"not models: {', '.join(missing)}")


def _apply_health(row: Upstream, health: HealthCheckIn | None) -> None:
    row.health_check_interval_ms = health.interval_ms if health else None
    row.health_check_timeout_ms = health.timeout_ms if health else None
    row.health_check_unhealthy_threshold = health.unhealthy_threshold if health else None
    row.health_check_healthy_threshold = health.healthy_threshold if health else None


def _sealed_api_key(settings: Settings, api_key: SecretStr) -> bytes:
    try:
        return sealing.seal(settings, api_key.get_secret_value())
    except sealing.SealingUnavailable as exc:
        raise validation_error(
            "api_key", "LUMEWARP_ENCRYPTION_KEY is not configured on the control plane"
        ) from exc


def _upstream_auth_columns(auth: UpstreamAuthIn | None) -> dict[str, Any]:
    """The stored auth columns of a create, or of a PATCH that replaces the auth."""
    if auth is None:
        return {"auth_plugin": None, "auth_params": None, "auth_timeout_ms": 0}
    return {
        "auth_plugin": auth.plugin,
        "auth_params": auth.params,
        "auth_timeout_ms": auth.timeout_ms,
    }


async def _validate_upstream_auth(
    session: AsyncSession, auth: UpstreamAuthIn, *, zone: str, force: bool
) -> list[str]:
    """422 unless the zone's gateways can serve the plugin; returns what `force` saved past."""
    try:
        return await validate_plugin_params(
            session,
            PluginKind.UPSTREAM_AUTH,
            auth.plugin,
            auth.params,
            force=force,
            zone=zone,
        )
    except PluginRejected as exc:
        raise validation_error(f"auth.{exc.field}", exc.message) from exc


def _audit_upstream_forced(
    session: AsyncSession, authz: Any, row: Upstream, missing: list[str]
) -> None:
    """`upstream.force_save` when `force` saved past gateways lacking the plugin."""
    if row.auth_plugin is None:
        return
    audit_target_forced(
        session,
        kind="upstream",
        resource_id=row.id,
        name=row.name,
        plugin=row.auth_plugin,
        missing=missing,
        principal=authz.principal,
    )


def _one_upstream_credential(row: Upstream) -> None:
    """A WASM plugin and a static bearer are mutually exclusive, stored state included."""
    if row.auth_plugin is not None and (
        row.api_key_ref is not None or row.api_key_ciphertext is not None
    ):
        raise validation_error(
            "auth", "a WASM auth plugin and an API key are mutually exclusive; clear the other"
        )


async def _reports(session: AsyncSession, zone: str, column) -> list[dict]:
    """The latest health reports of the connected gateways of one zone (one column)."""
    return list(
        (
            await session.scalars(
                select(column).where(
                    GatewaySession.zone == zone,
                    GatewaySession.connected.is_(True),
                )
            )
        ).all()
    )


async def _reports_by_zone(session: AsyncSession, column) -> dict[str, list[dict]]:
    """The latest health reports per zone; a zone with no connected gateway is absent."""
    rows = await session.execute(
        select(GatewaySession.zone, column).where(GatewaySession.connected.is_(True))
    )
    out: dict[str, list[dict]] = {}
    for zone, reports in rows:
        out.setdefault(zone, []).append(reports)
    return out


def _health(reports: list[dict], name: str) -> str:
    """Unhealthy if any connected gateway says so; unknown before any has reported."""
    seen = [r[name] for r in reports if isinstance(r.get(name), bool)]
    return "unhealthy" if False in seen else "healthy" if seen else "unknown"


@dataclass(frozen=True)
class _Availability:
    """The zones a model is deployed in, for the per-zone availability of routers/aliases."""

    zones: tuple[str, ...]
    deployed: dict[uuid.UUID, set[str]]

    def unavailable(self, available: set[str]) -> list[str]:
        return [zone for zone in self.zones if zone not in available]


async def _availability(session: AsyncSession) -> _Availability:
    zones = tuple(
        await session.scalars(select(Zone.id).where(Zone.archived_at.is_(None)).order_by(Zone.id))
    )
    deployed: dict[uuid.UUID, set[str]] = {}
    for name_id, zone in await session.execute(
        select(ModelDeployment.name_id, ModelDeployment.zone)
    ):
        deployed.setdefault(name_id, set()).add(zone)
    return _Availability(zones=zones, deployed=deployed)


def _router_available_zones(
    strategy: str,
    members: Sequence[RouterMemberOut],
    splits: Sequence[TrafficSplitOut],
    availability: _Availability,
) -> set[str]:
    """The zones whose snapshot holds the router: every pool keeps a member there.

    Mirrors compiler/compile.py: a member without a deployment in the zone is dropped, a
    split with no models left drops the router, and under `weighted` a pool whose
    remaining members all weigh 0 is refused.
    """
    pools = [split.members for split in splits] if splits else ([list(members)] if members else [])
    available: set[str] = set()
    for zone in availability.zones:
        if not pools:
            continue
        weights: list[int] = []
        for pool in pools:
            kept = [m.weight for m in pool if zone in availability.deployed.get(m.model_id, ())]
            if not kept:
                break
            weights.append(sum(kept))
        else:
            if strategy == "weighted" and not all(weights):
                continue
            available.add(zone)
    return available


async def _target_available_zones(
    session: AsyncSession,
    rows: Sequence[Alias],
    availability: _Availability,
) -> dict[uuid.UUID, set[str]]:
    """For each alias target id, the zones whose snapshot holds the target."""
    model_ids = {a.target_name_id for a in rows if a.target_kind == CatalogKind.MODEL.value}
    router_ids = {a.target_name_id for a in rows if a.target_kind == CatalogKind.ROUTER.value}
    out: dict[uuid.UUID, set[str]] = {
        model_id: set(availability.deployed.get(model_id, ())) for model_id in model_ids
    }
    if not router_ids:
        return out
    routers = (
        await session.scalars(
            select(Router).where(Router.name_id.in_(router_ids)).order_by(Router.name_id)
        )
    ).all()
    members: dict[uuid.UUID, list[RouterMemberOut]] = {r.id: [] for r in routers}
    splits: dict[uuid.UUID, list[TrafficSplitOut]] = {r.id: [] for r in routers}
    if routers:
        for member in await session.scalars(
            select(RouterMember)
            .where(RouterMember.router_id.in_(list(members)))
            .order_by(RouterMember.router_id, RouterMember.position)
        ):
            members[member.router_id].append(RouterMemberOut.model_validate(member))
        split_rows = (
            await session.scalars(
                select(RouterSplit)
                .where(RouterSplit.router_id.in_(list(members)))
                .order_by(RouterSplit.router_id, RouterSplit.position)
            )
        ).all()
        split_members: dict[uuid.UUID, list[RouterMemberOut]] = {s.id: [] for s in split_rows}
        if split_rows:
            for member in await session.scalars(
                select(RouterSplitMember)
                .where(RouterSplitMember.split_id.in_(list(split_members)))
                .order_by(RouterSplitMember.split_id, RouterSplitMember.position)
            ):
                split_members[member.split_id].append(RouterMemberOut.model_validate(member))
        for split in split_rows:
            splits[split.router_id].append(
                TrafficSplitOut(
                    name=split.name, weight=split.weight, members=split_members[split.id]
                )
            )
    for router in routers:
        out[router.id] = _router_available_zones(
            router.strategy, members[router.id], splits[router.id], availability
        )
    return out


_PROBE_CLEARED = {"probe_at": None, "probe_ok": None, "probe_ok_at": None}


def _upstream_probed(row: Upstream) -> tuple:
    """What an upstream's Test now depends on; a change makes its result stale."""
    return (
        row.base_url,
        row.health_url,
        row.api_key_ref,
        row.api_key_ciphertext,
        row.auth_plugin,
        row.auth_params,
        row.auth_timeout_ms,
    )


def _upstream_probe_conditions(row: Upstream) -> list:
    """Restate the probed settings so a row changed while the probe ran is left alone."""
    return [
        Upstream.id == row.id,
        Upstream.base_url == row.base_url,
        Upstream.health_url.is_not_distinct_from(row.health_url),
        Upstream.api_key_ref.is_not_distinct_from(row.api_key_ref),
        Upstream.api_key_ciphertext.is_not_distinct_from(row.api_key_ciphertext),
        Upstream.auth_plugin.is_not_distinct_from(row.auth_plugin),
        Upstream.auth_params.is_not_distinct_from(row.auth_params),
        Upstream.auth_timeout_ms == row.auth_timeout_ms,
    ]


# How long a gateway probe may take: the upstream's own timeout, capped at 15 s.
MAX_PROBE_SECONDS = 15.0
# The control plane waits this much longer than the gateway may take, so an upstream
# timeout comes back as a probe result (and can be recorded) instead of racing into 504.
PROBE_GRACE_SECONDS = 2.0
_MODEL_PROBE_SUFFIX = {
    "llm": "/chat/completions",
    "embedding": "/embeddings",
    "transcription": "/audio/transcriptions",
    "decision": "/decisions",
    "passthrough": "/tokenize",
}


def _probe_timeout_seconds(row: Upstream) -> float:
    """How long to wait for the gateway: min(upstream timeout, 15 s) plus 2 s."""
    configured = row.timeout_ms / 1000 if row.timeout_ms else MAX_PROBE_SECONDS
    return min(configured, MAX_PROBE_SECONDS) + PROBE_GRACE_SECONDS


def _model_probe_url(upstream: Upstream, model_type: str) -> str:
    if model_type == ModelType.PASSTHROUGH:
        # vLLM serves these beside, not under, its OpenAI API (`/v1`).
        return f"{upstream_client.root_url(upstream.base_url)}{_MODEL_PROBE_SUFFIX[model_type]}"
    return f"{upstream.base_url.rstrip('/')}{_MODEL_PROBE_SUFFIX[model_type]}"


async def _gateway_probe(
    request: Request,
    session: AsyncSession,
    upstream: Upstream,
    *,
    model: str,
    url: str,
    list_models: bool = False,
) -> tuple[ProbeOut, bytes]:
    """Ask a connected gateway of the upstream's zone to run the probe; map its fixed
    classes onto `ProbeOut` and return the `list_models` body (empty otherwise)."""
    # The registry of the gRPC server that this process's lifespan started (app.state.runtime), so
    # the probe goes to a gateway whose stream this process holds.
    runtime = getattr(request.app.state, "runtime", None)
    server = getattr(runtime, "grpc_server", None)
    registry: SessionRegistry | None = registry_for(server) if server is not None else None
    if registry is None:
        raise ApiError(
            409,
            "no_gateway_for_probe",
            "no gateway is connected to this control-plane process to run the probe"
            f" for zone {upstream.zone!r}",
        )
    # The wait can take seconds: end the read transaction so it holds no pooled connection
    # (loaded rows stay usable, expire_on_commit is off).
    await session.commit()
    try:
        gateway_id, result = await registry.probe(
            upstream.zone,
            upstream.name,
            model,
            plugin=upstream.auth_plugin,
            list_models=list_models,
            timeout_seconds=_probe_timeout_seconds(upstream),
        )
    except ProbeUnavailable as exc:
        raise ApiError(409, "no_gateway_for_probe", str(exc)) from None
    except ProbeConfigPending as exc:
        raise ApiError(409, "gateway_config_pending", str(exc)) from None
    except ProbeTimeout as exc:
        raise ApiError(504, "probe_timeout", str(exc)) from None
    except ProbeGatewayGone as exc:
        raise ApiError(502, "probe_gateway_gone", str(exc)) from None
    probe = ProbeOut(
        url=url,
        ok=result.ok,
        status=result.status or None,
        latency_ms=result.latency_ms,
        # `upstream_status` already carries its status; the other classes are fixed text.
        error=(
            None
            if result.ok or result.error_class in ("", "upstream_status")
            else result.error_class
        ),
        gateway_id=gateway_id,
    )
    return probe, bytes(result.models_body)


# Gateway probe classes that describe the gateway's snapshot, not the upstream: the
# gateway has not applied the saved version yet (or refused it). Such a result is
# returned to the caller but never stored as the row's Test now result.
_SNAPSHOT_CLASSES = frozenset({"not_found", "not_found_model", "config"})


def _recordable(probe: ProbeOut) -> bool:
    """A gateway-run snapshot class is shown but never stored; direct probes record as
    before."""
    return not (probe.gateway_id is not None and probe.error in _SNAPSHOT_CLASSES)


def _saved_credential(row: Upstream) -> str:
    """How a saved upstream authenticates, from the row alone: the gateway holds and
    resolves the credential, so the control plane never reads its environment or unseals."""
    if row.auth_plugin is not None:
        return "plugin"
    if row.api_key_ciphertext is not None:
        return "stored"
    if row.api_key_ref:
        return "env"
    return "none"


def _probe_failure(url: str, probe: ProbeOut) -> str:
    """An `upstream_unavailable` message naming the URL and HTTP status or fixed class,
    never a response body."""
    if probe.error is None:
        return f"GET {url} returned HTTP {probe.status}"
    if probe.error in _SNAPSHOT_CLASSES:
        return (
            f"GET {url}: the gateway has not applied this upstream's saved configuration or"
            f" cannot use its credential ({probe.error})"
        )
    return f"GET {url}: {probe.error}"


def _deployment_probed(deployment: ModelDeployment, model: Model) -> tuple:
    """What a deployment's Test now depends on; a change makes its result stale."""
    return (
        deployment.upstream_id,
        deployment.upstream_model,
        model.model_type,
        model.default_body,
    )


async def _record_probe(session: AsyncSession, entity, conditions: list, ok: bool) -> None:
    """Keep a Test now result on the saved row it probed. The conditions restate the
    probed settings, so a row changed while the probe ran is left alone; updated_at
    stays, as no setting changed.
    """
    values: dict[str, Any] = {
        "probe_at": func.now(),
        "probe_ok": ok,
        "updated_at": entity.updated_at,
    }
    if ok:
        values["probe_ok_at"] = func.now()
    await session.execute(update(entity).where(*conditions).values(**values))
    await session.commit()


async def _upstreams_out(session: AsyncSession, rows: Sequence[Upstream]) -> list[UpstreamOut]:
    """UpstreamOut with `health` from its own zone's connected gateways."""
    reports = await _reports_by_zone(session, GatewaySession.upstream_health)
    warnings = await gateway_warnings.by_zone(session, {row.zone for row in rows})
    out = []
    for row in rows:
        item = UpstreamOut.model_validate(row)
        if row.health_check_interval_ms is not None:
            item.health = _health(reports.get(row.zone, []), row.name)
        item.credential_missing_gateways = gateway_warnings.credential_missing(
            warnings, row.zone, "upstream", row.name
        )
        item.credential_env_visible = gateway_warnings.env_visible(
            warnings, row.zone, row.api_key_ref
        )
        out.append(item)
    return out


async def _deployments_for(
    session: AsyncSession, model_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[ModelDeployment, str]]]:
    """Each model's deployments with their upstream's name, ordered by zone."""
    out: dict[uuid.UUID, list[tuple[ModelDeployment, str]]] = {i: [] for i in model_ids}
    if not model_ids:
        return out
    rows = await session.execute(
        select(ModelDeployment, Upstream.name)
        .join(Upstream, Upstream.id == ModelDeployment.upstream_id)
        .where(ModelDeployment.name_id.in_(model_ids))
        .order_by(ModelDeployment.name_id, ModelDeployment.zone)
    )
    for deployment, upstream_name in rows:
        out[deployment.name_id].append((deployment, upstream_name))
    return out


def _deployment_out(
    deployment: ModelDeployment, upstream_name: str, reports: list[dict], model_name: str
) -> ModelDeploymentOut:
    chat_check = (
        None
        if deployment.chat_check_interval_ms is None
        else ChatCheckOut(
            interval_ms=deployment.chat_check_interval_ms,
            timeout_ms=deployment.chat_check_timeout_ms,
            unhealthy_threshold=deployment.chat_check_unhealthy_threshold,
            healthy_threshold=deployment.chat_check_healthy_threshold,
        )
    )
    health: HealthState = "not_probed"
    if deployment.chat_check_interval_ms is not None:
        health = _health(reports, model_name)
    return ModelDeploymentOut(
        zone=deployment.zone,
        upstream_id=deployment.upstream_id,
        upstream_name=upstream_name,
        upstream_model=deployment.upstream_model,
        chat_check=chat_check,
        health=health,
        probe=(
            None
            if deployment.probe_at is None or deployment.probe_ok is None
            else ProbeResultOut(
                at=deployment.probe_at,
                ok=deployment.probe_ok,
                ok_at=deployment.probe_ok_at,
            )
        ),
        created_at=deployment.created_at,
        updated_at=deployment.updated_at,
    )


async def _models_out(session: AsyncSession, rows: Sequence[Model]) -> list[ModelOut]:
    """ModelOut with its deployments (health from each zone's connected gateways)."""
    deployments = await _deployments_for(session, [row.id for row in rows])
    reports = await _reports_by_zone(session, GatewaySession.model_health)
    out = []
    for row in rows:
        item = ModelOut.model_validate(row)
        item.deployments = [
            _deployment_out(deployment, upstream_name, reports.get(deployment.zone, []), row.name)
            for deployment, upstream_name in deployments[row.id]
        ]
        out.append(item)
    return out


def _apply_chat_check(row: ModelDeployment, chat_check: ChatCheckIn | None) -> None:
    """The deployment's periodic type-specific probe; None removes it."""
    row.chat_check_interval_ms = chat_check.interval_ms if chat_check else None
    row.chat_check_timeout_ms = chat_check.timeout_ms if chat_check else None
    row.chat_check_unhealthy_threshold = chat_check.unhealthy_threshold if chat_check else None
    row.chat_check_healthy_threshold = chat_check.healthy_threshold if chat_check else None


def _apply_model_settings(row: Model, body: ModelCreate | ModelUpdate, *, create: bool) -> None:
    """Limits, default body and reasoning; on PATCH only the fields sent."""
    sent = body.model_fields_set
    for name in ("max_input_tokens", "max_output_tokens", "default_body"):
        if create or name in sent:
            setattr(row, name, getattr(body, name))
    if create or "reasoning" in sent:
        r = body.reasoning
        row.reasoning_mode = r.mode if r else "passthrough"
        row.reasoning_fragments = r.fragments if r else None
        row.reasoning_default_level = r.default_level if r else None


def _model_changes(body: ModelUpdate) -> dict[str, Any]:
    """Audit: scalars as sent; the body settings only as "changed" (free-form JSON)."""
    changes = body.model_dump(
        exclude_unset=True, exclude={"default_body", "reasoning"}, mode="json"
    )
    for name in ("default_body", "reasoning"):
        if name in body.model_fields_set:
            changes[f"{name}_changed"] = True
    return changes


def _apply_breaker(row: Upstream, breaker: CircuitBreakerIn | None) -> None:
    row.circuit_breaker_enabled = breaker is not None
    row.circuit_failure_threshold = breaker.failure_threshold if breaker else None
    row.circuit_open_ms = breaker.open_ms if breaker else None


# --------------------------------------------------------------------------- router state


@dataclass
class RouterSpec:
    """The full desired state of a router (create body, or stored state + PATCH)."""

    name: str | None
    strategy: str
    members: list[RouterMemberIn]
    params: dict[str, Any] = field(default_factory=dict)
    retry: RetryPolicyIn | None = None
    fallback_model_ids: list[uuid.UUID] = field(default_factory=list)
    traffic_split: list[TrafficSplitIn] = field(default_factory=list)
    sticky: StickyBy = StickyBy.NONE
    sticky_header: str | None = None
    session_affinity: bool = False
    plugin_timeout_ms: int = 0
    reasoning_default_level: str | None = None


async def _accepted_levels(
    session: AsyncSession, model_ids: Iterable[uuid.UUID]
) -> list[str] | None:
    """The levels every one of these models accepts; None = any level."""
    ids = set(model_ids)
    if not ids:
        return None
    rows = (
        await session.execute(
            select(Model.reasoning_mode, Model.reasoning_fragments).where(Model.name_id.in_(ids))
        )
    ).all()
    return accepted_reasoning_levels([(mode, fragments) for mode, fragments in rows])


async def _router_model_ids(session: AsyncSession, router_id: uuid.UUID) -> list[uuid.UUID]:
    """Models a router can call: its splits' members (or its members), plus fallbacks."""
    has_split = await session.scalar(
        select(func.count()).select_from(RouterSplit).where(RouterSplit.router_id == router_id)
    )
    if has_split:
        member_ids = set(
            await session.scalars(
                select(RouterSplitMember.model_id)
                .join(RouterSplit, RouterSplit.id == RouterSplitMember.split_id)
                .where(RouterSplit.router_id == router_id)
            )
        )
    else:
        member_ids = set(
            await session.scalars(
                select(RouterMember.model_id).where(RouterMember.router_id == router_id)
            )
        )
    member_ids |= set(
        await session.scalars(
            select(RouterFallback.model_id).where(RouterFallback.router_id == router_id)
        )
    )
    return list(member_ids)


async def _check_router_level(
    session: AsyncSession,
    *,
    name: str,
    level: str | None,
    model_ids: Iterable[uuid.UUID],
    field_name: str,
) -> None:
    """422 unless `level` is a valid level every one of `model_ids` accepts."""
    if level is None:
        return
    accepted = await _accepted_levels(session, model_ids)
    if problem := router_reasoning_problem(level, accepted):
        raise validation_error(field_name, f"router {name!r}: {problem}")


async def _revalidate_referencing_routers(session: AsyncSession, model_id: uuid.UUID) -> None:
    """Refuse a model change that no longer lets a referencing router default its level."""
    router_ids = set(
        await session.scalars(
            select(RouterMember.router_id).where(RouterMember.model_id == model_id)
        )
    )
    router_ids |= set(
        await session.scalars(
            select(RouterSplit.router_id)
            .join(RouterSplitMember, RouterSplitMember.split_id == RouterSplit.id)
            .where(RouterSplitMember.model_id == model_id)
        )
    )
    router_ids |= set(
        await session.scalars(
            select(RouterFallback.router_id).where(RouterFallback.model_id == model_id)
        )
    )
    if not router_ids:
        return
    rows = (
        await session.scalars(
            select(Router)
            .where(Router.name_id.in_(router_ids), Router.reasoning_default_level.is_not(None))
            .order_by(Router.name_id)
        )
    ).all()
    for row in rows:
        await _check_router_level(
            session,
            name=row.name,
            level=row.reasoning_default_level,
            model_ids=await _router_model_ids(session, row.id),
            field_name="reasoning",
        )


async def _load_spec(session: AsyncSession, zone: str, row: Router) -> RouterSpec:
    out = await _router_out(session, zone, row)
    return RouterSpec(
        name=row.name,
        strategy=out.strategy,
        params=out.params,
        members=[RouterMemberIn(**m.model_dump()) for m in out.members],
        retry=RetryPolicyIn(**out.retry.model_dump()) if out.retry else None,
        fallback_model_ids=list(out.fallback_model_ids),
        traffic_split=[TrafficSplitIn(**s.model_dump()) for s in out.traffic_split],
        sticky=row.sticky,
        sticky_header=row.sticky_header,
        session_affinity=row.session_affinity,
        plugin_timeout_ms=row.plugin_timeout_ms,
        reasoning_default_level=row.reasoning_default_level,
    )


def _members_problem(members: list[RouterMemberIn], field_name: str) -> None:
    for member in members:
        if problem := params_problem(member.params, "member params"):
            raise validation_error(field_name, problem)


async def _validate_spec(
    session: AsyncSession, spec: RouterSpec, *, check_reasoning: bool = True
) -> None:
    """422 for anything the gateway would reject, and for members that are not models."""
    if problem := router_problem(spec.strategy, spec.params):
        raise validation_error("strategy", problem)
    member_ids = [m.model_id for m in spec.members]
    ensure_unique_ids(member_ids, "members")
    _members_problem(spec.members, "members")
    await _existing_models(session, member_ids, "members")
    for split in spec.traffic_split:
        _members_problem(split.members, "traffic_split")
        await _existing_models(session, [m.model_id for m in split.members], "traffic_split")
    if not spec.traffic_split and not spec.members:
        raise validation_error("members", "pick at least one model or define a traffic_split")
    if spec.traffic_split and spec.members:
        raise validation_error("members", "with a traffic_split, members go under each split")
    # Sticky (snapshot.rs::validate_split).
    if spec.sticky is StickyBy.HEADER and not spec.sticky_header:
        raise validation_error("sticky_header", "required when sticky is 'header'")
    if spec.sticky is not StickyBy.HEADER and spec.sticky_header:
        raise validation_error("sticky_header", "only used when sticky is 'header'")
    if spec.sticky is not StickyBy.NONE and not spec.traffic_split:
        raise validation_error("sticky", "sticky needs a traffic_split")
    # A weighted pool whose members all have weight 0 makes the gateway NACK.
    if spec.strategy == "weighted":
        for split in spec.traffic_split:
            if not sum(m.weight for m in split.members):
                raise validation_error(
                    "traffic_split",
                    f"split {split.name!r} of a weighted router needs a positive total weight",
                )
        if spec.members and not sum(m.weight for m in spec.members):
            raise validation_error("members", "a weighted router needs a positive total weight")
    ensure_unique_ids(spec.fallback_model_ids, "fallback_model_ids")
    # Fallbacks spend the router's attempt budget: with a single attempt they never run.
    if spec.fallback_model_ids and (spec.retry is None or spec.retry.max_attempts == 1):
        raise validation_error(
            "fallback_model_ids", "fallbacks need a retry policy with at least 2 attempts"
        )
    await _existing_models(session, spec.fallback_model_ids, "fallback_model_ids")
    all_ids = (
        member_ids
        + spec.fallback_model_ids
        + [m.model_id for s in spec.traffic_split for m in s.members]
    )
    kinds = set(
        (await session.scalars(select(Model.model_type).where(Model.name_id.in_(all_ids)))).all()
    )
    if len(kinds) > 1:
        raise validation_error(
            "members", "router members, split members and fallbacks must share one model_type"
        )
    if check_reasoning:
        await _check_router_level(
            session,
            name=spec.name or "",
            level=spec.reasoning_default_level,
            model_ids=all_ids,
            field_name="reasoning_default_level",
        )


async def _validate_strategy(
    session: AsyncSession, settings: Any, spec: RouterSpec, *, force: bool
) -> list[str]:
    """One registry, read once. Returns the connected gateways `force` saved past."""
    try:
        return await validate_plugin_params(
            session,
            PluginKind.ROUTER_STRATEGY,
            spec.strategy,
            spec.params,
            members=member_settings(spec.members, spec.traffic_split),
            force=force,
            zone=default_zone(settings),
        )
    except PluginRejected as exc:
        raise validation_error(exc.field, exc.message) from exc


def _audit_forced(
    session: AsyncSession, authz: Any, row: Router, strategy: str, missing: list[str]
) -> None:
    audit_forced(
        session,
        router_id=row.id,
        name=row.name,
        strategy=strategy,
        missing=missing,
        principal=authz.principal,
    )


async def _write_children(
    session: AsyncSession, row: Router, spec: RouterSpec, fields: set[str]
) -> None:
    """Replace the child rows named in `fields` with `spec`'s lists."""
    if "members" in fields:
        await session.execute(delete(RouterMember).where(RouterMember.router_id == row.id))
        for position, member in enumerate(spec.members):
            session.add(
                RouterMember(
                    router_id=row.id,
                    model_id=member.model_id,
                    weight=member.weight,
                    params=member.params,
                    position=position,
                )
            )
    if "fallback_model_ids" in fields:
        await session.execute(delete(RouterFallback).where(RouterFallback.router_id == row.id))
        for position, model_id in enumerate(spec.fallback_model_ids):
            session.add(RouterFallback(router_id=row.id, model_id=model_id, position=position))
    if "traffic_split" in fields:
        await session.execute(delete(RouterSplit).where(RouterSplit.router_id == row.id))
        await session.flush()
        for position, split in enumerate(spec.traffic_split):
            split_row = RouterSplit(
                router_id=row.id, name=split.name, weight=split.weight, position=position
            )
            session.add(split_row)
            await session.flush()
            for member_position, member in enumerate(split.members):
                session.add(
                    RouterSplitMember(
                        split_id=split_row.id,
                        model_id=member.model_id,
                        weight=member.weight,
                        params=member.params,
                        position=member_position,
                    )
                )


def _apply_scalars(row: Router, spec: RouterSpec) -> None:
    row.strategy = spec.strategy
    row.params = spec.params
    row.retry_enabled = spec.retry is not None
    row.retry_max_attempts = spec.retry.max_attempts if spec.retry else None
    row.retry_on_status = list(spec.retry.retry_on_status) if spec.retry else []
    row.retry_total_timeout_ms = spec.retry.total_timeout_ms if spec.retry else 0
    row.sticky = spec.sticky
    row.sticky_header = spec.sticky_header
    row.session_affinity = spec.session_affinity
    row.plugin_timeout_ms = spec.plugin_timeout_ms
    row.reasoning_default_level = spec.reasoning_default_level


def _router_out_problems(
    registry: PluginRegistry,
    row: Router,
    members: list[RouterMemberOut],
    splits: list[TrafficSplitOut],
) -> list[str]:
    return registry.router_problems(row.strategy, row.params, member_settings(members, splits))


async def _routers_out(
    session: AsyncSession,
    zone: str,
    rows: list[Router],
    availability: _Availability | None = None,
) -> list[RouterOut]:
    ids = [row.id for row in rows]
    registry = await load_plugins(session, zone)
    if availability is None:
        availability = await _availability(session)
    members: dict[uuid.UUID, list[RouterMemberOut]] = {i: [] for i in ids}
    fallbacks: dict[uuid.UUID, list[uuid.UUID]] = {i: [] for i in ids}
    splits: dict[uuid.UUID, list[TrafficSplitOut]] = {i: [] for i in ids}
    if rows:
        for member in await session.scalars(
            select(RouterMember)
            .where(RouterMember.router_id.in_(ids))
            .order_by(RouterMember.router_id, RouterMember.position)
        ):
            members[member.router_id].append(RouterMemberOut.model_validate(member))
        for edge in await session.scalars(
            select(RouterFallback)
            .where(RouterFallback.router_id.in_(ids))
            .order_by(RouterFallback.router_id, RouterFallback.position)
        ):
            fallbacks[edge.router_id].append(edge.model_id)
        split_rows = (
            await session.scalars(
                select(RouterSplit)
                .where(RouterSplit.router_id.in_(ids))
                .order_by(RouterSplit.router_id, RouterSplit.position)
            )
        ).all()
        split_members: dict[uuid.UUID, list[RouterMemberOut]] = {s.id: [] for s in split_rows}
        if split_rows:
            for member in await session.scalars(
                select(RouterSplitMember)
                .where(RouterSplitMember.split_id.in_(split_members))
                .order_by(RouterSplitMember.split_id, RouterSplitMember.position)
            ):
                split_members[member.split_id].append(RouterMemberOut.model_validate(member))
        for s in split_rows:
            splits[s.router_id].append(
                TrafficSplitOut(name=s.name, weight=s.weight, members=split_members[s.id])
            )
    problems = {
        row.id: _router_out_problems(registry, row, members[row.id], splits[row.id]) for row in rows
    }
    referencing = {
        model_id
        for row in rows
        for model_id in (
            [m.model_id for m in members[row.id]]
            + [m.model_id for s in splits[row.id] for m in s.members]
            + fallbacks[row.id]
        )
    }
    reasoning: dict[uuid.UUID, tuple[str, dict | None]] = {
        model_id: (mode, fragments)
        for model_id, mode, fragments in (
            await session.execute(
                select(Model.name_id, Model.reasoning_mode, Model.reasoning_fragments).where(
                    Model.name_id.in_(referencing)
                )
            )
        ).all()
    }
    accepted: dict[uuid.UUID, list[str] | None] = {}
    for row in rows:
        pool = (
            [m.model_id for s in splits[row.id] for m in s.members]
            if splits[row.id]
            else [m.model_id for m in members[row.id]]
        )
        accepted[row.id] = accepted_reasoning_levels(
            reasoning[model_id] for model_id in pool + fallbacks[row.id] if model_id in reasoning
        )
    types = await catalog_types(session)
    return [
        RouterOut(
            model_type=types.get(row.id),
            id=row.id,
            name=row.name,
            strategy=row.strategy,
            params=row.params,
            members=members[row.id],
            retry=RetryPolicyOut(
                max_attempts=row.retry_max_attempts,
                retry_on_status=list(row.retry_on_status),
                total_timeout_ms=row.retry_total_timeout_ms,
            )
            if row.retry_enabled
            else None,
            fallback_model_ids=fallbacks[row.id],
            traffic_split=splits[row.id],
            sticky=row.sticky,
            sticky_header=row.sticky_header,
            session_affinity=row.session_affinity,
            plugin_timeout_ms=row.plugin_timeout_ms,
            reasoning_default_level=row.reasoning_default_level,
            accepted_reasoning_levels=accepted[row.id],
            unavailable_in=availability.unavailable(
                _router_available_zones(row.strategy, members[row.id], splits[row.id], availability)
            ),
            config_invalid=bool(problems[row.id]),
            config_problems=problems[row.id],
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
        for row in rows
    ]


async def _router_out(session: AsyncSession, zone: str, row: Router) -> RouterOut:
    return (await _routers_out(session, zone, [row]))[0]


# --------------------------------------------------------------------------- upstreams


async def _existing_zone(session: AsyncSession, name: str) -> Zone:
    """422 unless the zone exists and is live; a write into another scope is refused."""
    row = await session.get(Zone, name)
    if row is None or row.archived_at is not None:
        raise validation_error("zone", f"unknown zone {name!r}")
    return row


async def _ensure_upstream_name_free(
    session: AsyncSession, zone: str, name: str, *, exclude: uuid.UUID | None = None
) -> None:
    stmt = select(Upstream.id).where(Upstream.zone == zone, Upstream.name == name)
    if exclude is not None:
        stmt = stmt.where(Upstream.id != exclude)
    if await session.scalar(stmt) is not None:
        raise conflict(f"upstream name {name!r} is already in use in zone {zone!r}")


@router.get("/upstreams", response_model=Page[UpstreamOut], operation_id="listUpstreams")
async def list_upstreams(
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
    limit: LimitDep = 50,
    cursor: str | None = None,
) -> Page[UpstreamOut]:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    stmt = select(Upstream).order_by(Upstream.id)
    rows, next_cursor = await uuid_page(session, stmt, Upstream.id, limit, cursor)
    return Page[UpstreamOut](items=await _upstreams_out(session, rows), next_cursor=next_cursor)


@router.post(
    "/upstreams",
    response_model=UpstreamOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createUpstream",
)
async def create_upstream(
    body: UpstreamCreate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> UpstreamOut:
    """Create an upstream, an OpenAI-compatible endpoint. Requires an installation admin. The API
    key is stored encrypted or as an environment reference and is never returned. `auth`
    names a WASM upstream-auth plugin instead, and cannot be combined with an API key.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        zone = body.zone or default_zone(settings)
        await _existing_zone(session, zone)
        await _ensure_upstream_name_free(session, zone, body.name)
        forced: list[str] = []
        if body.auth is not None:
            forced = await _validate_upstream_auth(session, body.auth, zone=zone, force=body.force)
        row = Upstream(
            name=body.name,
            zone=zone,
            kind=body.kind,
            base_url=body.base_url,
            api_key_ref=body.api_key_ref,
            api_key_ciphertext=(
                _sealed_api_key(settings, body.api_key) if body.api_key is not None else None
            ),
            **_upstream_auth_columns(body.auth),
            timeout_ms=body.timeout_ms,
            stream_usage_mode=body.stream_usage_mode,
            metrics_url=body.metrics_url,
            health_url=body.health_url,
        )
        _apply_health(row, body.health_check)
        _apply_breaker(row, body.circuit_breaker)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="upstream.create",
            resource_type="upstream",
            resource_id=row.id,
            principal=authz.principal,
            details={
                "name": row.name,
                "zone": row.zone,
                "base_url": row.base_url,
                "credential_stored": row.api_key_ciphertext is not None,
                "auth_plugin": row.auth_plugin,
            },
        )
        _audit_upstream_forced(session, authz, row, forced)
        await enqueue_recompile(session, settings, "api.upstream.create", zone=row.zone)
    return (await _upstreams_out(session, [row]))[0]


@router.get("/upstreams/{upstream_id}", response_model=UpstreamOut, operation_id="getUpstream")
async def get_upstream(
    upstream_id: uuid.UUID, authz: Authz, session: SessionDep, settings: SettingsDep
) -> UpstreamOut:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    row = await session.get(Upstream, upstream_id)
    if row is None:
        raise not_found("upstream not found")
    return (await _upstreams_out(session, [row]))[0]


@router.get(
    "/upstreams/{upstream_id}/models",
    response_model=UpstreamModelsOut,
    operation_id="listUpstreamModels",
)
async def list_upstream_models(
    upstream_id: uuid.UUID,
    request: Request,
    authz: Authz,
    session: SessionDep,
) -> UpstreamModelsOut:
    """The upstream's own `GET <base_url>/models`, fetched now by a gateway of the
    upstream's zone with that gateway's snapshot credential (a WASM auth plugin, stored key,
    env reference or none). Requires a connected gateway advertising `upstream_probe` and
    `upstream_models` (plus `auth:<plugin>` for a plugin upstream); none, or no gateway
    connected to this control-plane process, is 409 `no_gateway_for_probe`; none that has
    applied the saved configuration within 5 s is 409 `gateway_config_pending`; no answer in
    time is 504 `probe_timeout`; a stream that ends first is 502 `probe_gateway_gone`. A
    failed probe, a result saying the gateway has not applied this upstream's saved
    configuration or cannot use its credential, or a body that is not an OpenAI model list
    is 502 `upstream_unavailable`.
    """
    # Uses the upstream's credential, so it needs the right to change the upstream.
    await authz.require(Action.ROUTING_MANAGE)
    row = await session.get(Upstream, upstream_id)
    if row is None:
        raise not_found("upstream not found")
    url = upstream_client.default_health_url(row.base_url, None)
    probe, body = await _gateway_probe(request, session, row, model="", url=url, list_models=True)
    if not probe.ok:
        raise ApiError(502, "upstream_unavailable", _probe_failure(url, probe))
    try:
        models = upstream_client.parse_models(body)
    except upstream_client.UpstreamCallFailed as exc:
        raise ApiError(502, "upstream_unavailable", f"GET {url} {exc}") from None
    return UpstreamModelsOut(models=[UpstreamModelInfoOut(**vars(m)) for m in models])


@router.post("/upstreams/test", response_model=UpstreamTestOut, operation_id="testUpstream")
async def test_upstream(
    body: UpstreamTestIn, authz: Authz, session: SessionDep, settings: SettingsDep
) -> UpstreamTestOut:
    """Probe an upstream once now from the control plane, as the form stands (saved or
    not): its health URL (configured or `<base_url>/models`). Works directly only in the
    control plane's own zone: the zone is the saved upstream's when `upstream_id` is given
    (a contradicting `zone` is 422), else `zone` (default the default zone). Any other zone
    is 422 `validation_error`, because only that zone's gateway can reach its upstreams:
    save the upstream and use its saved Test now, which runs on a gateway of that zone. A
    WASM auth plugin cannot be probed here (422). A key typed in the form is used once and
    never stored.
    """
    await authz.require(Action.ROUTING_MANAGE)
    saved = await session.get(Upstream, body.upstream_id) if body.upstream_id else None
    if body.upstream_id is not None and saved is None:
        raise not_found("upstream not found")
    if saved is not None and body.zone is not None and body.zone != saved.zone:
        raise validation_error(
            "zone",
            f"saved upstream {saved.name!r} belongs to zone {saved.zone!r}, not {body.zone!r}",
        )
    zone = saved.zone if saved is not None else (body.zone or settings.zone)
    if zone != settings.zone:
        field_name = "upstream_id" if saved is not None else "zone"
        raise validation_error(
            field_name,
            f"the control plane probes directly only its own zone {settings.zone!r}; save the"
            f" upstream and use its saved Test now, which runs on a gateway of zone {zone!r}",
        )
    if body.auth is not None:
        raise validation_error(
            "auth",
            "a WASM auth plugin cannot be probed from the control plane; save the upstream"
            " first and use its saved Test now",
        )
    if saved is not None and saved.auth_plugin is not None:
        raise validation_error(
            "upstream_id",
            "the saved upstream uses a WASM auth plugin; test it from the saved upstream",
        )
    token: str | None = None
    credential = "none"
    if body.api_key is not None:
        token, credential = body.api_key.get_secret_value(), "entered"
    elif body.api_key_ref is not None:
        token = os.environ.get(body.api_key_ref) or None
        credential = "env" if token else "env_unset"
    elif saved is not None:
        token = None
        if saved.api_key_ciphertext is not None:
            try:
                token = upstream_client.bearer(settings, saved)
            except upstream_client.UpstreamCallFailed as exc:
                raise ApiError(502, "upstream_unavailable", str(exc)) from None
            credential = "stored"
    probe = await upstream_client.test_upstream(body.base_url, body.health_url, token)
    if body.upstream_id is not None and body.api_key is None:
        await _record_probe(
            session,
            Upstream,
            [
                Upstream.id == body.upstream_id,
                Upstream.base_url == body.base_url,
                Upstream.health_url.is_not_distinct_from(body.health_url),
                Upstream.api_key_ref.is_not_distinct_from(body.api_key_ref),
            ],
            probe.ok,
        )
    return UpstreamTestOut(credential=credential, probe=ProbeOut(**vars(probe)))


@router.post(
    "/upstreams/{upstream_id}/test",
    response_model=UpstreamTestOut,
    operation_id="testSavedUpstream",
)
async def test_saved_upstream(
    upstream_id: uuid.UUID,
    request: Request,
    authz: Authz,
    session: SessionDep,
) -> UpstreamTestOut:
    """Probe a saved upstream now through a gateway of its zone with the configuration in
    the database, using the snapshot that gateway currently serves. Requires a connected
    gateway advertising `upstream_probe` (plus `auth:<plugin>` when the upstream has a WASM
    auth plugin): none, or no gateway connected to this control-plane process, is 409
    `no_gateway_for_probe`; none that has applied the saved configuration within 5 s is 409
    `gateway_config_pending`; no answer in time is 504 `probe_timeout`; a stream ending first
    is 502 `probe_gateway_gone`. `probe.url` is the URL the gateway probes: its health check
    URL when a periodic health check has one, else `<base_url>/models`. The credential is
    reported from the saved row (`plugin`, `stored`, `env` or `none`); the gateway resolves
    it. A snapshot-class answer (`not_found`, `not_found_model`, `config`) is shown but not
    stored.
    """
    await authz.require(Action.ROUTING_MANAGE)
    row = await session.get(Upstream, upstream_id)
    if row is None:
        raise not_found("upstream not found")
    credential = _saved_credential(row)
    probe, _ = await _gateway_probe(
        request, session, row, model="", url=upstream_client.health_url(row)
    )
    if _recordable(probe):
        await _record_probe(session, Upstream, _upstream_probe_conditions(row), probe.ok)
    return UpstreamTestOut(credential=credential, probe=probe)


@router.patch("/upstreams/{upstream_id}", response_model=UpstreamOut, operation_id="updateUpstream")
async def update_upstream(
    upstream_id: uuid.UUID,
    body: UpstreamUpdate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> UpstreamOut:
    """Requires an installation admin. Changing the address or the credential clears the stored
    health results of the upstream's models. Changing `kind` to `openai` answers 400
    `upstream_kind_incompatible` while a passthrough model is deployed on it.
    """
    await authz.require(Action.ROUTING_MANAGE)
    _non_null(body, "name", "kind", "base_url", "timeout_ms", "stream_usage_mode")
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Upstream, upstream_id)
        if row is None:
            raise not_found("upstream not found")
        probed = _upstream_probed(row)
        if "kind" in body.model_fields_set and body.kind == UpstreamKind.OPENAI:
            passthrough = await session.scalar(
                select(ModelDeployment.name_id)
                .join(Model, Model.name_id == ModelDeployment.name_id)
                .where(
                    ModelDeployment.upstream_id == row.id,
                    Model.model_type == ModelType.PASSTHROUGH,
                )
                .limit(1)
            )
            if passthrough is not None:
                raise ApiError(
                    400,
                    "upstream_kind_incompatible",
                    "an openai upstream cannot serve a passthrough model",
                )
        if "name" in body.model_fields_set:
            await _ensure_upstream_name_free(session, row.zone, body.name, exclude=row.id)
        for name in ("name", "kind", "base_url", "timeout_ms", "stream_usage_mode"):
            if name in body.model_fields_set:
                setattr(row, name, getattr(body, name))
        if "api_key_ref" in body.model_fields_set:
            row.api_key_ref = body.api_key_ref
            if body.api_key_ref is not None:
                row.api_key_ciphertext = None
        if "api_key" in body.model_fields_set:
            row.api_key_ciphertext = (
                _sealed_api_key(settings, body.api_key) if body.api_key is not None else None
            )
            if body.api_key is not None:
                row.api_key_ref = None
        forced: list[str] = []
        if "auth" in body.model_fields_set:
            if body.auth is not None:
                forced = await _validate_upstream_auth(
                    session, body.auth, zone=row.zone, force=body.force
                )
            for name, value in _upstream_auth_columns(body.auth).items():
                setattr(row, name, value)
        _one_upstream_credential(row)
        if "health_url" in body.model_fields_set:
            row.health_url = body.health_url
        if "metrics_url" in body.model_fields_set:
            row.metrics_url = body.metrics_url
        if "health_check" in body.model_fields_set:
            _apply_health(row, body.health_check)
        if "circuit_breaker" in body.model_fields_set:
            _apply_breaker(row, body.circuit_breaker)
        if _upstream_probed(row) != probed:
            for name, value in _PROBE_CLEARED.items():
                setattr(row, name, value)
            # Its deployments' results went through the old address or key.
            await session.execute(
                update(ModelDeployment)
                .where(ModelDeployment.upstream_id == row.id)
                .values(**_PROBE_CLEARED, updated_at=ModelDeployment.updated_at)
            )
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="upstream.update",
            resource_type="upstream",
            resource_id=row.id,
            principal=authz.principal,
            details={
                "name": row.name,
                "changes": body.model_dump(
                    exclude_unset=True, exclude={"api_key", "force"}, mode="json"
                ),
                "credential_changed": "api_key" in body.model_fields_set
                or "auth" in body.model_fields_set,
            },
        )
        _audit_upstream_forced(session, authz, row, forced)
        await enqueue_recompile(session, settings, "api.upstream.update", zone=row.zone)
    return (await _upstreams_out(session, [row]))[0]


@router.delete(
    "/upstreams/{upstream_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    operation_id="deleteUpstream",
)
async def delete_upstream(
    upstream_id: uuid.UUID,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Requires an installation admin. Answers 409 while the upstream still has models."""
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Upstream, upstream_id)
        if row is None:
            raise not_found("upstream not found")
        deployment = await session.scalar(
            select(ModelDeployment.name_id).where(ModelDeployment.upstream_id == row.id).limit(1)
        )
        if deployment is not None:
            raise conflict("upstream still has deployments")
        await session.delete(row)
        audit.record(
            session,
            action="upstream.delete",
            resource_type="upstream",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name},
        )
        await enqueue_recompile(session, settings, "api.upstream.delete", zone=row.zone)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- catalog


@router.get("/catalog", response_model=Page[CatalogEntryOut], operation_id="listCatalog")
async def list_catalog(
    authz: Authz,
    session: SessionDep,
    limit: LimitDep = 50,
    cursor: str | None = None,
) -> Page[CatalogEntryOut]:
    # Names and kinds only: any authenticated caller needs them to pick a team allowlist.
    """Every callable name with its kind (`model`, `alias` or `router`) and model type, for
    pickers. Any signed-in caller may read it; it carries no upstream or price details.
    """
    await authz.require(Action.CATALOG_READ)
    stmt = select(CatalogName).order_by(CatalogName.id)
    rows, next_cursor = await uuid_page(session, stmt, CatalogName.id, limit, cursor)
    types = await catalog_types(session)
    return Page[CatalogEntryOut](
        items=[
            CatalogEntryOut.model_validate(row).model_copy(update={"model_type": types.get(row.id)})
            for row in rows
        ],
        next_cursor=next_cursor,
    )


# --------------------------------------------------------------------------- models


@router.get("/models", response_model=Page[ModelOut], operation_id="listModels")
async def list_models(
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
    limit: LimitDep = 50,
    cursor: str | None = None,
) -> Page[ModelOut]:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    stmt = select(Model).order_by(Model.name_id)
    rows, next_cursor = await uuid_page(session, stmt, Model.name_id, limit, cursor)
    return Page[ModelOut](
        items=await _models_out(session, rows),
        next_cursor=next_cursor,
    )


@router.post(
    "/models",
    response_model=ModelOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createModel",
)
async def create_model(
    body: ModelCreate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> ModelOut:
    """Create a model definition. Requires an installation admin. The name shares one
    namespace with aliases and routers. A model is served only where it has a deployment
    (`PUT /models/{id}/deployments/{zone}`); creating it does not make it callable.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        name = await _claim(session, body.name, CatalogKind.MODEL)
        row = Model(
            name_id=name.id,
            model_type=body.model_type,
            price_nano_usd_per_audio_second=body.price_nano_usd_per_audio_second,
            price_input_nano_usd_per_mtok=body.price_input_nano_usd_per_mtok,
            price_nano_usd_per_request=body.price_nano_usd_per_request,
            price_output_nano_usd_per_mtok=body.price_output_nano_usd_per_mtok,
        )
        _apply_model_settings(row, body, create=True)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="model.create",
            resource_type="model",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name, "model_type": row.model_type},
        )
        await enqueue_recompile(session, settings, "api.model.create")
    return (await _models_out(session, [row]))[0]


@router.get(
    "/models/{model_id}",
    response_model=ModelOut,
    operation_id="getModel",
)
async def get_model(
    model_id: uuid.UUID, authz: Authz, session: SessionDep, settings: SettingsDep
) -> ModelOut:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    row = await session.get(Model, model_id)
    if row is None:
        raise not_found("model not found")
    return (await _models_out(session, [row]))[0]


@router.post("/models/test", response_model=ModelTestOut, operation_id="testModel")
async def test_model(
    body: ModelTestIn, authz: Authz, session: SessionDep, settings: SettingsDep
) -> ModelTestOut:
    """Probe the model's endpoint from the control plane with the form's current type
    and settings (saved or not), using the upstream's credential and JSON defaults. Works
    directly only when the upstream is in the control plane's own zone; an upstream of
    another zone is 422 `validation_error`, because only that zone's gateway can reach it:
    save the model and use its saved Test now, which runs on a gateway of that zone. A WASM
    auth plugin on the upstream is 422.
    """
    await authz.require(Action.ROUTING_MANAGE)
    upstream = await session.get(Upstream, body.upstream_id)
    if upstream is None:
        raise validation_error("upstream_id", "unknown upstream")
    if upstream.zone != settings.zone:
        raise validation_error(
            "upstream_id",
            f"upstream {upstream.name!r} belongs to zone {upstream.zone!r}, while the control"
            f" plane probes directly only its own zone {settings.zone!r}; save the model and"
            " use its saved Test now, which runs on a gateway of that zone",
        )
    if upstream.auth_plugin is not None:
        raise validation_error(
            "upstream_id",
            "the upstream uses a WASM auth plugin; save the model first and use its saved Test now",
        )
    credential = "none"
    try:
        token = upstream_client.bearer(settings, upstream)
    except upstream_client.UpstreamCallFailed as exc:
        raise ApiError(502, "upstream_unavailable", str(exc)) from None
    if upstream.api_key_ciphertext is not None:
        credential = "stored"
    elif upstream.api_key_ref:
        credential = "env" if token else "env_unset"
    probe, reply = await upstream_client.chat_check(
        upstream.base_url, token, body.upstream_model, body.default_body, body.model_type
    )
    if body.model_id is not None and body.zone is not None:
        model = await session.get(Model, body.model_id)
        if model is not None and model.model_type == body.model_type:
            await _record_probe(
                session,
                ModelDeployment,
                [
                    ModelDeployment.name_id == body.model_id,
                    ModelDeployment.zone == body.zone,
                    ModelDeployment.upstream_id == body.upstream_id,
                    ModelDeployment.upstream_model == body.upstream_model,
                ],
                probe.ok,
            )
    return ModelTestOut(credential=credential, probe=ProbeOut(**vars(probe)), reply=reply)


async def _test_saved_deployment(
    request: Request,
    session: AsyncSession,
    row: Model,
    zone: str,
) -> ModelTestOut:
    """Probe one saved deployment through a gateway of its zone and keep the result on it."""
    deployment = await session.get(ModelDeployment, (row.id, zone))
    if deployment is None:
        raise not_found("deployment not found")
    upstream = await session.get(Upstream, deployment.upstream_id)
    if upstream is None:
        raise not_found("upstream not found")
    credential = _saved_credential(upstream)
    probe, _ = await _gateway_probe(
        request,
        session,
        upstream,
        model=row.name,
        url=_model_probe_url(upstream, row.model_type),
    )
    if _recordable(probe):
        await _record_probe(
            session,
            ModelDeployment,
            [
                ModelDeployment.name_id == row.id,
                ModelDeployment.zone == zone,
                ModelDeployment.upstream_id == deployment.upstream_id,
                ModelDeployment.upstream_model == deployment.upstream_model,
            ],
            probe.ok,
        )
    return ModelTestOut(credential=credential, probe=probe, reply=None)


@router.post(
    "/models/{model_id}/deployments/{zone}/test",
    response_model=ModelTestOut,
    operation_id="testDeployment",
)
async def test_deployment(
    model_id: uuid.UUID,
    zone: ZoneId,
    request: Request,
    authz: Authz,
    session: SessionDep,
) -> ModelTestOut:
    """Probe a saved deployment now through a gateway of its zone with the configuration in
    the database, using the snapshot that gateway currently serves. Requires a connected
    gateway advertising `upstream_probe` (plus `auth:<plugin>` when the upstream has a WASM
    auth plugin): none, or no gateway connected to this control-plane process, is 409
    `no_gateway_for_probe`; none that has applied the saved configuration within 5 s is 409
    `gateway_config_pending`; no answer in time is 504 `probe_timeout`; a stream ending first
    is 502 `probe_gateway_gone`. The credential is reported from the upstream's saved row
    (`plugin`, `stored`, `env` or `none`). A snapshot-class answer (`not_found`,
    `not_found_model`, `config`) is shown but not stored. The reply is never returned (the
    gateway sends no body for a model probe).
    """
    await authz.require(Action.ROUTING_MANAGE)
    row = await session.get(Model, model_id)
    if row is None:
        raise not_found("model not found")
    return await _test_saved_deployment(request, session, row, zone)


@router.post(
    "/models/{model_id}/test",
    response_model=ModelTestOut,
    operation_id="testSavedModel",
)
async def test_saved_model(
    model_id: uuid.UUID,
    request: Request,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> ModelTestOut:
    """Probe the model's deployment in the default zone now through a gateway of the
    default zone. The same as `POST /models/{id}/deployments/{zone}/test` for the default
    zone; a client that knows the deployment's zone uses that endpoint.
    """
    await authz.require(Action.ROUTING_MANAGE)
    row = await session.get(Model, model_id)
    if row is None:
        raise not_found("model not found")
    return await _test_saved_deployment(request, session, row, default_zone(settings))


@router.put(
    "/models/{model_id}/deployments/{zone}",
    response_model=ModelDeploymentOut,
    operation_id="putModelDeployment",
)
async def put_model_deployment(
    model_id: uuid.UUID,
    zone: ZoneId,
    body: ModelDeploymentIn,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> ModelDeploymentOut:
    """Create or replace the model's deployment in one zone: the upstream model that serves
    it there. Requires an installation admin. The upstream must belong to the same zone;
    changing it clears the deployment's stored Test now result. Only that zone recompiles.
    A passthrough model on an `openai` upstream answers 400 `upstream_kind_incompatible`.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Model, model_id)
        if row is None:
            raise not_found("model not found")
        await _existing_zone(session, zone)
        upstream = await session.get(Upstream, body.upstream_id)
        if upstream is None:
            raise validation_error("upstream_id", "unknown upstream")
        if upstream.zone != zone:
            raise validation_error(
                "upstream_id",
                f"upstream {upstream.name!r} belongs to zone {upstream.zone!r}, not {zone!r}",
            )
        if row.model_type == ModelType.PASSTHROUGH and upstream.kind == UpstreamKind.OPENAI:
            raise ApiError(
                400,
                "upstream_kind_incompatible",
                "passthrough models require a vllm or openai_compatible upstream",
            )
        deployment = await session.get(ModelDeployment, (model_id, zone))
        changed = deployment is None or _deployment_probed(deployment, row) != (
            upstream.id,
            body.upstream_model,
            row.model_type,
            row.default_body,
        )
        if deployment is None:
            deployment = ModelDeployment(name_id=model_id, zone=zone)
            session.add(deployment)
        deployment.upstream_id = upstream.id
        deployment.upstream_model = body.upstream_model
        _apply_chat_check(deployment, body.chat_check)
        if changed:
            for name, value in _PROBE_CLEARED.items():
                setattr(deployment, name, value)
        await session.flush()
        await session.refresh(deployment)
        audit.record(
            session,
            action="model.deployment_put",
            resource_type="model_deployment",
            resource_id=row.id,
            principal=authz.principal,
            details={
                "name": row.name,
                "zone": zone,
                "upstream": upstream.name,
                "upstream_model": deployment.upstream_model,
            },
        )
        await enqueue_recompile(session, settings, "api.model.deployment_put", zone=zone)
    return _deployment_out(deployment, upstream.name, [], row.name)


@router.delete(
    "/models/{model_id}/deployments/{zone}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    operation_id="deleteModelDeployment",
)
async def delete_model_deployment(
    model_id: uuid.UUID,
    zone: ZoneId,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Remove the model's deployment in one zone: it stops being callable there and that
    zone recompiles. Requires an installation admin.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Model, model_id)
        if row is None:
            raise not_found("model not found")
        deployment = await session.get(ModelDeployment, (model_id, zone))
        if deployment is None:
            raise not_found("deployment not found")
        await session.delete(deployment)
        await session.flush()
        audit.record(
            session,
            action="model.deployment_delete",
            resource_type="model_deployment",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name, "zone": zone},
        )
        await enqueue_recompile(session, settings, "api.model.deployment_delete", zone=zone)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch(
    "/models/{model_id}",
    response_model=ModelOut,
    operation_id="updateModel",
)
async def update_model(
    model_id: uuid.UUID,
    body: ModelUpdate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> ModelOut:
    """Requires an installation admin. A rename keeps every reference, since grants, aliases and
    routers refer to the model by id; `keep_old_name_as_alias` also leaves the old name
    callable. Changing `model_type` answers 409 `model_type_in_use` while a router uses the
    model, and changing it to `passthrough` answers 400 `upstream_kind_incompatible` while the
    model is deployed on an `openai` upstream.
    """
    await authz.require(Action.ROUTING_MANAGE)
    _non_null(body, "name", "model_type")
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Model, model_id)
        if row is None:
            raise not_found("model not found")
        probed = (row.model_type, row.default_body)
        if body.model_type is not None and body.model_type != row.model_type:
            for edge in (RouterMember, RouterSplitMember, RouterFallback):
                if await session.scalar(
                    select(edge.model_id).where(edge.model_id == row.id).limit(1)
                ):
                    raise ApiError(409, "model_type_in_use", "model type is in use by a router")
            if body.model_type == ModelType.PASSTHROUGH:
                openai = await session.scalar(
                    select(ModelDeployment.name_id)
                    .join(Upstream, Upstream.id == ModelDeployment.upstream_id)
                    .where(
                        ModelDeployment.name_id == row.id,
                        Upstream.kind == UpstreamKind.OPENAI,
                    )
                    .limit(1)
                )
                if openai is not None:
                    raise ApiError(
                        400,
                        "upstream_kind_incompatible",
                        "passthrough models require vllm or openai_compatible deployments",
                    )
        renaming = body.name is not None and body.name != row.name
        if body.keep_old_name_as_alias and not renaming:
            raise validation_error("keep_old_name_as_alias", "needs a new name")
        # Finish all lookups before changing type-dependent fields: a query could
        # otherwise autoflush a temporarily inconsistent state during a PATCH.
        if body.model_type is not None:
            row.model_type = body.model_type
        if "price_nano_usd_per_audio_second" in body.model_fields_set:
            row.price_nano_usd_per_audio_second = body.price_nano_usd_per_audio_second
        if "price_nano_usd_per_request" in body.model_fields_set:
            row.price_nano_usd_per_request = body.price_nano_usd_per_request
        price_in = (
            body.price_input_nano_usd_per_mtok
            if "price_input_nano_usd_per_mtok" in body.model_fields_set
            else row.price_input_nano_usd_per_mtok
        )
        price_out = (
            body.price_output_nano_usd_per_mtok
            if "price_output_nano_usd_per_mtok" in body.model_fields_set
            else row.price_output_nano_usd_per_mtok
        )
        row.price_input_nano_usd_per_mtok = price_in
        row.price_output_nano_usd_per_mtok = price_out
        _apply_model_settings(row, body, create=False)
        try:
            validate_model_settings(row)
        except ValueError as exc:
            raise validation_error("model_type", str(exc)) from None
        # A reasoning change can remove a level a referencing router defaults to.
        if "reasoning" in body.model_fields_set:
            await _revalidate_referencing_routers(session, row.id)
        if (row.model_type, row.default_body) != probed:
            # Every deployment probed through the old type or defaults.
            await session.execute(
                update(ModelDeployment)
                .where(ModelDeployment.name_id == row.id)
                .values(**_PROBE_CLEARED, updated_at=ModelDeployment.updated_at)
            )
        if renaming:
            old_name = await _rename(session, row.id, body.name)
            row.updated_at = func.now()
            audit.record(
                session,
                action="model.rename",
                resource_type="model",
                resource_id=row.id,
                principal=authz.principal,
                details={"old_name": old_name, "new_name": body.name},
            )
            if body.keep_old_name_as_alias:
                name = await _claim(session, old_name, CatalogKind.ALIAS)
                session.add(
                    Alias(
                        name_id=name.id,
                        target_name_id=row.id,
                        target_kind=CatalogKind.MODEL.value,
                    )
                )
                await session.flush()
                copied = await catalog.copy_grants(session, row.id, name.id)
                audit.record(
                    session,
                    action="alias.create",
                    resource_type="alias",
                    resource_id=name.id,
                    principal=authz.principal,
                    details={
                        "name": old_name,
                        "target": row.id,
                        "kept_from_rename": True,
                        "grants_copied": copied,
                    },
                )
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="model.update",
            resource_type="model",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name, "changes": _model_changes(body)},
        )
        await enqueue_recompile(session, settings, "api.model.update")
    return (await _models_out(session, [row]))[0]


@router.delete(
    "/models/{model_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    operation_id="deleteModel",
)
async def delete_model(
    model_id: uuid.UUID,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Requires an installation admin. Answers 409 naming the aliases and routers that still refer
    to the model. Grants of the model are removed with it.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Model, model_id)
        if row is None:
            raise not_found("model not found")
        await _delete_catalog_item(session, authz, row)
        audit.record(
            session,
            action="model.delete",
            resource_type="model",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name},
        )
        await enqueue_recompile(session, settings, "api.model.delete")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- aliases


async def _alias_target(session: AsyncSession, target: uuid.UUID) -> CatalogKind:
    kind = await session.scalar(select(CatalogName.kind).where(CatalogName.id == target))
    if kind is None:
        raise validation_error("target", "unknown model or router")
    if kind is CatalogKind.ALIAS:
        raise validation_error("target", "an alias cannot point at another alias")
    return kind


async def _alias_out(
    session: AsyncSession,
    row: Alias,
    types=None,
    availability: _Availability | None = None,
) -> AliasOut:
    item = AliasOut.model_validate(row)
    item.model_type = (await catalog_types(session) if types is None else types).get(row.id)
    availability = availability if availability is not None else await _availability(session)
    target = await _target_available_zones(session, [row], availability)
    item.unavailable_in = availability.unavailable(target.get(row.target_name_id, set()))
    return item


async def _aliases_out(session: AsyncSession, rows: Sequence[Alias], types=None) -> list[AliasOut]:
    types = await catalog_types(session) if types is None else types
    availability = await _availability(session)
    targets = await _target_available_zones(session, rows, availability)
    out = []
    for row in rows:
        item = AliasOut.model_validate(row)
        item.model_type = types.get(row.id)
        item.unavailable_in = availability.unavailable(targets.get(row.target_name_id, set()))
        out.append(item)
    return out


@router.get("/aliases", response_model=Page[AliasOut], operation_id="listAliases")
async def list_aliases(
    authz: Authz,
    session: SessionDep,
    limit: LimitDep = 50,
    cursor: str | None = None,
) -> Page[AliasOut]:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    stmt = select(Alias).order_by(Alias.name_id)
    rows, next_cursor = await uuid_page(session, stmt, Alias.name_id, limit, cursor)
    types = await catalog_types(session)
    return Page[AliasOut](items=await _aliases_out(session, rows, types), next_cursor=next_cursor)


@router.post(
    "/aliases",
    response_model=AliasOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createAlias",
)
async def create_alias(
    body: AliasCreate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> AliasOut:
    """Create an alias: another name for a model or a router. Requires an installation admin. An
    alias cannot point at another alias.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        kind = await _alias_target(session, body.target)
        name = await _claim(session, body.name, CatalogKind.ALIAS)
        row = Alias(name_id=name.id, target_name_id=body.target, target_kind=kind.value)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="alias.create",
            resource_type="alias",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name, "target": body.target},
        )
        await enqueue_recompile(session, settings, "api.alias.create")
    return await _alias_out(session, row)


@router.get("/aliases/{alias_id}", response_model=AliasOut, operation_id="getAlias")
async def get_alias(alias_id: uuid.UUID, authz: Authz, session: SessionDep) -> AliasOut:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    row = await session.get(Alias, alias_id)
    if row is None:
        raise not_found("alias not found")
    return await _alias_out(session, row)


@router.patch("/aliases/{alias_id}", response_model=AliasOut, operation_id="updateAlias")
async def update_alias(
    alias_id: uuid.UUID,
    body: AliasUpdate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> AliasOut:
    """Rename or retarget an alias. Requires an installation admin."""
    await authz.require(Action.ROUTING_MANAGE)
    _non_null(body, "name", "target")
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Alias, alias_id)
        if row is None:
            raise not_found("alias not found")
        if body.target is not None:
            kind = await _alias_target(session, body.target)
            row.target_name_id = body.target
            row.target_kind = kind.value
        if body.name is not None and body.name != row.name:
            old_name = await _rename(session, row.id, body.name)
            row.updated_at = func.now()
            audit.record(
                session,
                action="alias.rename",
                resource_type="alias",
                resource_id=row.id,
                principal=authz.principal,
                details={"old_name": old_name, "new_name": body.name},
            )
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="alias.update",
            resource_type="alias",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name, "changes": body.model_dump(exclude_unset=True, mode="json")},
        )
        await enqueue_recompile(session, settings, "api.alias.update")
    return await _alias_out(session, row)


@router.delete(
    "/aliases/{alias_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    operation_id="deleteAlias",
)
async def delete_alias(
    alias_id: uuid.UUID,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Requires an installation admin. Grants of the alias are removed with it."""
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Alias, alias_id)
        if row is None:
            raise not_found("alias not found")
        await _delete_catalog_item(session, authz, row)
        audit.record(
            session,
            action="alias.delete",
            resource_type="alias",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name},
        )
        await enqueue_recompile(session, settings, "api.alias.delete")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- routers


@router.get("/routers", response_model=Page[RouterOut], operation_id="listRouters")
async def list_routers(
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
    limit: LimitDep = 50,
    cursor: str | None = None,
) -> Page[RouterOut]:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    stmt = select(Router).order_by(Router.name_id)
    rows, next_cursor = await uuid_page(session, stmt, Router.name_id, limit, cursor)
    return Page[RouterOut](
        items=await _routers_out(session, default_zone(settings), rows), next_cursor=next_cursor
    )


@router.post(
    "/routers",
    response_model=RouterOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createRouter",
)
async def create_router(
    body: RouterCreate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> RouterOut:
    """Create a router: a strategy over member models, with retries, fallbacks and traffic splits.
    Requires an installation admin. Members, splits and fallbacks must share one model type.
    `params` and each member's `params` are validated against the schemas the strategy declares
    (`GET /plugins`).
    """
    await authz.require(Action.ROUTING_MANAGE)
    spec = RouterSpec(
        name=body.name,
        strategy=body.strategy,
        params=body.params,
        members=list(body.members),
        retry=body.retry,
        fallback_model_ids=list(body.fallback_model_ids),
        traffic_split=list(body.traffic_split),
        sticky=body.sticky,
        sticky_header=body.sticky_header,
        session_affinity=body.session_affinity,
        plugin_timeout_ms=body.plugin_timeout_ms,
        reasoning_default_level=body.reasoning_default_level,
    )
    async with mutation(session):
        await lock_hierarchy(session)
        await _validate_spec(session, spec)
        forced = await _validate_strategy(session, settings, spec, force=body.force)
        name = await _claim(session, body.name, CatalogKind.ROUTER)
        row = Router(name_id=name.id)
        _apply_scalars(row, spec)
        session.add(row)
        await session.flush()
        await _write_children(
            session, row, spec, {"members", "fallback_model_ids", "traffic_split"}
        )
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="router.create",
            resource_type="router",
            resource_id=row.id,
            principal=authz.principal,
            details={
                "name": row.name,
                "members": [str(m.model_id) for m in spec.members],
                "settings": body.model_dump(
                    mode="json",
                    exclude={
                        "name": True,
                        "force": True,
                        "params": True,
                        "members": True,
                        "traffic_split": {"__all__": {"members": {"__all__": {"params"}}}},
                    },
                    exclude_defaults=True,
                ),
            },
        )
        _audit_forced(session, authz, row, spec.strategy, forced)
        await enqueue_recompile(session, settings, "api.router.create")
    return await _router_out(session, default_zone(settings), row)


@router.get("/routers/{router_id}", response_model=RouterOut, operation_id="getRouter")
async def get_router(
    router_id: uuid.UUID, authz: Authz, session: SessionDep, settings: SettingsDep
) -> RouterOut:
    """Requires an installation admin."""
    await authz.require(Action.ROUTING_READ)
    row = await session.get(Router, router_id)
    if row is None:
        raise not_found("router not found")
    return await _router_out(session, default_zone(settings), row)


@router.patch("/routers/{router_id}", response_model=RouterOut, operation_id="updateRouter")
async def update_router(
    router_id: uuid.UUID,
    body: RouterUpdate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> RouterOut:
    """Requires an installation admin. Changing `strategy` drops the stored `params` unless the
    body sends new ones. Stored settings that no longer match their schema (`config_invalid`) do
    not block other changes.
    """
    await authz.require(Action.ROUTING_MANAGE)
    _non_null(
        body,
        "name",
        "strategy",
        "members",
        "fallback_model_ids",
        "traffic_split",
        "sticky",
        "session_affinity",
        "params",
    )
    fields = body.model_fields_set
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Router, router_id)
        if row is None:
            raise not_found("router not found")
        spec = await _load_spec(session, default_zone(settings), row)
        for name in fields - {"name", "force"}:
            setattr(spec, name, getattr(body, name))
        # Params belong to one strategy: changing it drops them unless the body sends new ones.
        if "strategy" in fields and "params" not in fields and body.strategy != row.strategy:
            spec.params = {}
        # Leaving header stickiness drops the header unless the body names one.
        if spec.sticky is not StickyBy.HEADER and "sticky_header" not in fields:
            spec.sticky_header = None
        await _validate_spec(
            session,
            spec,
            check_reasoning=bool(
                fields
                & {"reasoning_default_level", "members", "traffic_split", "fallback_model_ids"}
            ),
        )
        # Settings already stored stay as they are (`config_invalid`) until they are changed:
        # an upgraded schema must not block a rename or a retry change.
        forced = []
        if fields & {"strategy", "params", "members", "traffic_split"}:
            forced = await _validate_strategy(session, settings, spec, force=body.force)
        if body.name is not None and body.name != row.name:
            old_name = await _rename(session, row.id, body.name)
            row.updated_at = func.now()
            audit.record(
                session,
                action="router.rename",
                resource_type="router",
                resource_id=row.id,
                principal=authz.principal,
                details={"old_name": old_name, "new_name": body.name},
            )
        _apply_scalars(row, spec)
        await _write_children(session, row, spec, fields)
        await session.flush()
        await session.refresh(row)
        audit.record(
            session,
            action="router.update",
            resource_type="router",
            resource_id=row.id,
            principal=authz.principal,
            details={
                "name": row.name,
                "changes": body.model_dump(
                    exclude_unset=True,
                    mode="json",
                    exclude={
                        "force": True,
                        "params": True,
                        "members": {"__all__": {"params"}},
                        "traffic_split": {"__all__": {"members": {"__all__": {"params"}}}},
                    },
                ),
            },
        )
        _audit_forced(session, authz, row, spec.strategy, forced)
        await enqueue_recompile(session, settings, "api.router.update")
    return await _router_out(session, default_zone(settings), row)


@router.delete(
    "/routers/{router_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    operation_id="deleteRouter",
)
async def delete_router(
    router_id: uuid.UUID,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Requires an installation admin. Answers 409 naming the aliases and routers that still refer
    to it.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Router, router_id)
        if row is None:
            raise not_found("router not found")
        await _delete_catalog_item(session, authz, row)
        audit.record(
            session,
            action="router.delete",
            resource_type="router",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name},
        )
        await enqueue_recompile(session, settings, "api.router.delete")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
