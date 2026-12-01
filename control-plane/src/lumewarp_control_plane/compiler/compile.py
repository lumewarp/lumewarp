"""compile_zone: source state -> one resolved Snapshot (not yet versioned)."""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from lumewarp_control_plane._proto.lumewarp.config.v1 import snapshot_pb2 as pb
from lumewarp_control_plane.compiler import guardrails as guardrail_resolution
from lumewarp_control_plane.compiler.plugins import BUILTIN_PLUGINS, params_json
from lumewarp_control_plane.compiler.validate import (
    DEFAULT_BODY_RESERVED_KEYS,
    RESERVED_ALIASES,
    SnapshotInvalid,
    accepted_reasoning_levels,
    body_object_problem,
    capabilities_used,
    metrics_url_problem,
    reasoning_problem,
    router_reasoning_problem,
    upstream_url_problem,
    validate_snapshot,
)
from lumewarp_control_plane.models import (
    A2aAgent,
    Alias,
    ApiKey,
    CatalogName,
    GatewaySession,
    GuardrailMode,
    GuardrailOnError,
    InstallationAdmin,
    KeyLifecycle,
    KeyOwnerKind,
    McpDefinition,
    McpDefinitionKind,
    McpDefinitionState,
    McpReviewMode,
    McpServer,
    MemberPolicy,
    Model,
    ModelAccess,
    ModelDeployment,
    ModelGroupMember,
    Org,
    OrgAdmin,
    PluginKind,
    PolicyGrant,
    PolicyGroupGrant,
    Router,
    RouterFallback,
    RouterMember,
    RouterSplit,
    RouterSplitMember,
    ScopeType,
    ServiceAccount,
    StickyBy,
    StreamUsageMode,
    Team,
    TeamMember,
    Upstream,
    UpstreamKind,
    UsageTotal,
    User,
    Zone,
    ZoneLimit,
    ZoneMemberDefaults,
)
from lumewarp_control_plane.quota import (
    key_effective,
    org_effective,
    owner_effective,
    policy_of,
    team_effective,
)
from lumewarp_control_plane.settings import get_settings
from lumewarp_control_plane.windows import month_window

log = logging.getLogger(__name__)

UPSTREAM_KIND = {
    UpstreamKind.OPENAI: pb.UPSTREAM_KIND_OPENAI,
    UpstreamKind.VLLM: pb.UPSTREAM_KIND_VLLM,
    UpstreamKind.OPENAI_COMPATIBLE: pb.UPSTREAM_KIND_OPENAI_COMPATIBLE,
}
STREAM_USAGE_MODE = {
    StreamUsageMode.INCLUDE_USAGE: pb.STREAM_USAGE_MODE_INCLUDE_USAGE,
    StreamUsageMode.PASSTHROUGH: pb.STREAM_USAGE_MODE_PASSTHROUGH,
}
STICKY_BY = {
    StickyBy.NONE: pb.STICKY_BY_NONE,
    StickyBy.HEADER: pb.STICKY_BY_HEADER,
    StickyBy.TEAM: pb.STICKY_BY_TEAM,
    StickyBy.KEY: pb.STICKY_BY_KEY,
}
REVIEW_MODE = {
    McpReviewMode.TOFU: pb.MCP_REVIEW_MODE_TOFU,
    McpReviewMode.MANUAL: pb.MCP_REVIEW_MODE_MANUAL,
    McpReviewMode.OFF: pb.MCP_REVIEW_MODE_OFF,
}
GUARDRAIL_MODE = {
    GuardrailMode.ENFORCE: pb.GUARDRAIL_MODE_ENFORCE,
    GuardrailMode.MONITOR: pb.GUARDRAIL_MODE_MONITOR,
}
GUARDRAIL_ON_ERROR = {
    GuardrailOnError.FAIL_CLOSED: pb.GUARDRAIL_ON_ERROR_FAIL_CLOSED,
    GuardrailOnError.FAIL_OPEN: pb.GUARDRAIL_ON_ERROR_FAIL_OPEN,
}
DEFINITION_KIND = {
    McpDefinitionKind.TOOL: pb.MCP_DEFINITION_KIND_TOOL,
    McpDefinitionKind.PROMPT: pb.MCP_DEFINITION_KIND_PROMPT,
}
DEFINITION_STATE = {
    McpDefinitionState.APPROVED: pb.MCP_DEFINITION_STATE_APPROVED,
    McpDefinitionState.PENDING: pb.MCP_DEFINITION_STATE_PENDING,
    McpDefinitionState.REJECTED: pb.MCP_DEFINITION_STATE_REJECTED,
}


class CompileError(Exception):
    """Source state cannot be compiled into a valid snapshot (e.g. over the snapshot
    size/key limits). Nothing is published; the outbox row is marked failed with this
    message, which must not contain secrets.
    """


@dataclass(frozen=True)
class CompiledSnapshot:
    """Result of `compile_zone`, not yet published.

    `snapshot.version` and `created_at_unix_ms` are 0 here; publishing assigns them.
    `warnings` lists source entities left out of the snapshot (e.g. an empty router).
    """

    snapshot: pb.Snapshot
    source_revision: int
    key_count: int
    warnings: tuple[str, ...] = field(default=())


# Effective name set: None = every name (universal), else exactly these names.
ModelSet = frozenset[str] | None


def narrow(parent: ModelSet, mode: ModelAccess, allowed: Sequence[str]) -> ModelSet:
    """One level of allowlist inheritance. INHERIT and ALL keep the parent's set (only
    ALL on the root, an org, is the universal set); LIST intersects. An empty LIST is deny-all.
    """
    if mode is not ModelAccess.LIST:
        return parent
    own = frozenset(m for m in allowed if m)
    return own if parent is None else parent & own


def rate_limit_scope(prefix: str, scope_id: uuid.UUID | str, limits) -> pb.RateLimitScope | None:
    """One limiter scope for a level whose *own* zone limits are set; NULL adds none."""
    rpm = getattr(limits, "rpm_limit", None)
    tpm = getattr(limits, "tpm_limit", None)
    if rpm is None and tpm is None:
        return None
    return pb.RateLimitScope(
        id=f"{prefix}:{scope_id}",
        limit=pb.RateLimit(
            requests_per_minute=rpm or 0,
            tokens_per_minute=tpm or 0,
        ),
    )


def budget_scope(
    prefix: str, scope_id: uuid.UUID, limits, used: int, window_end_unix_ms: int
) -> pb.BudgetScope | None:
    """One local budget guard for a level whose *own* zone budget is set; NULL adds none.

    `prefix` and `scope_id` reuse the rate-limit scope id, so every key of one owner
    shares one accumulator and the gateway keeps it across snapshot swaps. `used` is the
    spend recorded for the level when this compile read it; the remainder never goes
    below zero (an exhausted budget is exactly zero).
    """
    budget = getattr(limits, "budget_nano_usd", None)
    if budget is None:
        return None
    return pb.BudgetScope(
        id=f"{prefix}:{scope_id}",
        remaining_nano_usd=max(budget - used, 0),
        window_end_unix_ms=window_end_unix_ms,
    )


def _owner_scope_limits(
    owner, member_defaults, team_eff, *, service_account: bool
) -> tuple[int | None, int | None]:
    """The owner level's limiter values, clamped by the team, one bucket per set value.

    A member exception wins over the team's `member_*_default`; a service account has no
    default. A dimension that is NULL at both the owner and the default stays NULL, so the
    owner level adds no extra bucket and the team's shared scope keeps enforcing it (a
    per-owner bucket for an inherited value would multiply the team's limit per owner).
    """
    if owner is not None:
        raw = (owner.rpm_limit, owner.tpm_limit)
    else:
        raw = (None, None)
    if not service_account:
        eff_defaults = (
            getattr(member_defaults, "rpm_limit", None),
            getattr(member_defaults, "tpm_limit", None),
        )
        raw = tuple(
            value if value is not None else default
            for value, default in zip(raw, eff_defaults, strict=True)
        )
    parents = (team_eff.rpm_limit, team_eff.tpm_limit)
    return tuple(
        None if value is None else (value if parent is None else min(value, parent))
        for value, parent in zip(raw, parents, strict=True)
    )


def _params_json(params: dict) -> str:
    """Wire form of a params object: empty means {}."""
    return params_json(params) if params else ""


def _wire_auth(
    plugin: str,
    params: dict,
    secret_ref: str | None,
    sealed: bytes | None,
    timeout_ms: int = 0,
):
    """`UpstreamAuth`: the plugin and its settings, plus the static_bearer credential source.

    The plugin is always present (the gateway rejects an auth without one): "none" for no
    auth. `params_json` is empty for a built-in, which takes none. `timeout_ms` bounds one
    WASM call (0 = the gateway's 60 s default) and is ignored for a built-in.
    """
    return pb.UpstreamAuth(
        plugin=pb.PluginRef(plugin=plugin, params_json=_params_json(params), timeout_ms=timeout_ms),
        secret_ref=secret_ref or "",
        secret_ciphertext=sealed or b"",
    )


def _wire_members(rows: Sequence[RouterMember | RouterSplitMember], names) -> list[pb.RouterMember]:
    return [
        pb.RouterMember(
            model=names[m.model_id], weight=m.weight, params_json=_params_json(m.params)
        )
        for m in rows
    ]


EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ONE_MS = timedelta(milliseconds=1)


_REASONING_MODES = {
    "passthrough": pb.REASONING_EFFORT_MODE_PASSTHROUGH,
    "strip": pb.REASONING_EFFORT_MODE_STRIP,
    "mapped": pb.REASONING_EFFORT_MODE_MAPPED,
}


def _model_body_rules(out: pb.Model, d: Model, warnings: list[str]) -> None:
    """Output bound, default body and reasoning. A stored setting the gateway would
    reject (the API refuses it) is left out with a warning instead of failing the compile.
    """
    if d.max_output_tokens:
        out.max_output_tokens = d.max_output_tokens
    if d.default_body:
        if problem := body_object_problem(
            d.default_body, "default_body", DEFAULT_BODY_RESERVED_KEYS
        ):
            warnings.append(f"model {d.name!r}: {problem}, left out")
        else:
            out.default_body_json = params_json(d.default_body)
    fragments = d.reasoning_fragments if d.reasoning_mode == "mapped" else None
    if d.reasoning_mode == "passthrough" and not d.reasoning_default_level:
        return
    if problem := reasoning_problem(d.reasoning_mode, fragments, d.reasoning_default_level):
        warnings.append(f"model {d.name!r}: reasoning {problem}, left out")
        return
    out.reasoning_effort.CopyFrom(
        pb.ReasoningEffort(
            mode=_REASONING_MODES[d.reasoning_mode],
            fragments_json={k: params_json(v) for k, v in (fragments or {}).items()},
            default_level=d.reasoning_default_level or "",
        )
    )


def _ms(ts: datetime) -> int:
    """Exact Unix milliseconds (floored), without float rounding."""
    return (ts - EPOCH) // ONE_MS


def expiry_ms(expires_at: datetime | None) -> int:
    """Wire expiry. 0 is the "never expires" sentinel, so only NULL maps to it; any
    expiry at or before the epoch (including sub-millisecond ones that floor to 0) becomes
    1 ms, which every gateway treats as long expired. Never negative (a gateway NACKs that).
    """
    if expires_at is None:
        return 0
    return max(_ms(expires_at), 1)


async def compile_zone(
    session: AsyncSession,
    zone: str,
    *,
    now: datetime | None = None,
    max_snapshot_bytes: int | None = None,
    max_snapshot_keys: int | None = None,
    require_local_membership: bool,
) -> CompiledSnapshot:
    """Compile the current source state of `zone` into a snapshot.

    Pure over source state read in `session` (plus `now` for the budget window);
    the caller runs it in one REPEATABLE READ transaction, or holds the
    hierarchy lock, so every table is read at one consistent point and `source_revision`
    is `zones.source_revision` as seen there.

    Contract:
    - Routing is per zone: only this zone's upstreams, model deployments, MCP servers and
      A2A agents are read. A model is emitted only when it has a deployment in `zone`, and
      its upstream comes from that deployment; a router member, split member or fallback
      without one is dropped with a warning, a split left without models drops the router,
      a router left without models is dropped, and an alias whose target was dropped is
      dropped. Definitions (models, routers, aliases, grants) stay global.
    - Expands org -> team -> owner (member or service account) -> key policy into each
      key's EffectivePolicy. Model access: resolve INHERIT first (the owner takes the team's
      effective set unchanged; teams are never INHERIT), then intersect: ALL is the
      universal set, LIST is exactly `allowed_models` plus the current members of the
      level's model groups. A key is INHERIT or LIST, never ALL. `allow_all_models` is true iff the
      resulting effective set is still universal, e.g. ALL -> INHERIT (the defaults)
      allows every name. A LIST with an empty list on either level is deny-all
      (`allow_all_models=false`, `allowed_models=[]`), never "all".
      Rate limits: one RateLimitScope per level that sets a limit (`org:<id>`,
      `team:<id>`, `member:<member_scope_id>`, `sa:<id>`, `key:<id>`; at most four per
      key). A member's level takes the member-policy exception, else the team's
      `member_*_default`, even without a membership row.
      Status: SUSPENDED from lifecycle, or for a user-owned key whose owner is no longer
      a member of the key's team, an installation admin or an admin of its org (builtin
      only), or is deactivated; external owners and inherited admins without a local
      policy row inherit the team policy. Else BUDGET_EXCEEDED if the org (its
      spend derived from its teams), the team or the owner has a budget and the matching
      spend for the UTC month of `now` is >= it; else ACTIVE. Budget guard: a key whose
      org, team or owner sets a budget in this zone also carries one `BudgetScope` per
      such level (same ids as the rate-limit scopes, remaining clamped at 0, month end),
      and the snapshot carries `budget_as_of_unix_ms` = this compile's `now`, taken
      before the spend read, so a gateway charges only later-completing usage itself.
      Both stay empty/0 when the zone sets no budget. The field is additive, so it is
      not listed in `required_capabilities`: an older gateway ignores it and keeps the
      control plane's BUDGET_EXCEEDED status, whereas requiring the capability would
      make every earlier gateway NACK every version in the zone. Revoked keys are left
      out (the gateway answers 401 for them either way), so revocation is a key removal
      in deltas. Expiry is passed through as
      `expires_at_unix_ms` and enforced by the gateway.
    - MCP servers and A2A agents are emitted as source state (archived ones left out),
      with every reviewed definition state; a key's effective `mcp_grants` and
      `allowed_agents` are intersected along org -> team -> owner like its model set, and
      grants naming an archived target are dropped.
    - Guardrails are per zone: `Snapshot.guardrails` carries the definitions some
      emitted key or name of this zone runs, a key's `EffectivePolicy.guardrail_ids` is its
      org, team and key bindings in that order (each level by name, deduplicated), and an
      emitted model,
      alias or router carries its own name bindings. The write path refuses a binding that
      would take a request over four (`compiler.guardrails.cap_violation`); the compiler
      never drops one. Requiring `guardrail` and each `llm_middleware:<plugin>` makes an
      older gateway NACK only itself.
    - The catalog is emitted as it is: `Model`, `Alias` (its target's current name) and
      `Router` (members with their weights and params, or splits with theirs). The gateway
      compiles the three kinds into one name lookup. `allowed_models` holds current names,
      so a rename puts the affected keys into the next delta.
    - Source rows the gateway would reject are left out and reported in `warnings`:
      upstreams with an invalid base URL (and their models), models with an
      empty upstream_model, routers that end up without models (or with an empty traffic
      split), or are weighted with zero total weight (per split when split), aliases of
      those, and any name that is empty or reserved.
      Expiry: NULL -> 0 (never); at or before the epoch -> 1 ms (expired).
    - Routing resilience: upstream health_check / circuit_breaker / metrics_url and router retry /
      fallbacks / traffic_split / sticky are emitted when set; `required_capabilities`
      lists exactly the capabilities those fields need (validate.capabilities_used, the
      gateway's rule). A retry policy with max_attempts NULL is emitted as 0, which the
      gateway reads as its default (2). Fallbacks to models that are left out are
      dropped (warning); a split whose models are all left out leaves the router out.
    - The result is checked against every gateway invariant (`validate.validate_snapshot`,
      mirroring snapshot.rs::validate and RoutingTable::compile); a violation is a CompileError.
    - Enforces settings.max_snapshot_bytes / max_snapshot_keys (CompileError).
    - Deterministic: same source state -> byte-identical serialization (sorted entities).
    """
    settings = get_settings()
    now = now or datetime.now(UTC)
    max_bytes = max_snapshot_bytes or settings.max_snapshot_bytes
    max_keys = max_snapshot_keys or settings.max_snapshot_keys
    warnings: list[str] = []

    revision = await session.scalar(select(Zone.source_revision).where(Zone.id == zone))
    if revision is None:
        raise CompileError(f"unknown config zone {zone!r}")

    # Routing. Rename and rollback may have run in this session, hence populate_existing.
    # Only this zone's upstreams and deployments: a name may repeat in another zone.
    upstreams = (
        await session.scalars(select(Upstream).where(Upstream.zone == zone).order_by(Upstream.name))
    ).all()
    upstream_name = {u.id: u.name for u in upstreams}
    deployments = {
        d.name_id: d
        for d in await session.scalars(select(ModelDeployment).where(ModelDeployment.zone == zone))
    }
    catalog_rows = select(Model).order_by(Model.name).execution_options(populate_existing=True)
    models = (await session.scalars(catalog_rows)).all()
    catalog_rows = select(Router).order_by(Router.name).execution_options(populate_existing=True)
    routers = (await session.scalars(catalog_rows)).all()
    catalog_rows = select(Alias).order_by(Alias.name).execution_options(populate_existing=True)
    aliases = (await session.scalars(catalog_rows)).all()
    model_by_id = {d.id: d for d in models}
    # A capability counts only if every connected gateway reports it: one without it would
    # NACK the version that needs it (docs/config-protocol.md).
    reported_capabilities = [
        set(caps)
        for caps in await session.scalars(
            select(GatewaySession.capabilities).where(
                GatewaySession.zone == zone, GatewaySession.connected.is_(True)
            )
        )
    ]
    advertised = (
        reported_capabilities[0].intersection(*reported_capabilities[1:])
        if reported_capabilities
        else set()
    )
    router_members: dict[uuid.UUID, list[RouterMember]] = {}
    for rm in await session.scalars(
        select(RouterMember).order_by(RouterMember.router_id, RouterMember.position)
    ):
        router_members.setdefault(rm.router_id, []).append(rm)
    fallbacks: dict[uuid.UUID, list[uuid.UUID]] = {}
    for rf in await session.scalars(
        select(RouterFallback).order_by(RouterFallback.router_id, RouterFallback.position)
    ):
        fallbacks.setdefault(rf.router_id, []).append(rf.model_id)
    split_rows = (
        await session.scalars(
            select(RouterSplit).order_by(RouterSplit.router_id, RouterSplit.position)
        )
    ).all()
    split_members: dict[uuid.UUID, list[RouterSplitMember]] = {}
    for sm in await session.scalars(
        select(RouterSplitMember).order_by(RouterSplitMember.split_id, RouterSplitMember.position)
    ):
        split_members.setdefault(sm.split_id, []).append(sm)
    splits: dict[uuid.UUID, list[RouterSplit]] = {}
    for sr in split_rows:
        splits.setdefault(sr.router_id, []).append(sr)

    snap = pb.Snapshot(zone=zone)
    # This zone's guardrail bindings, resolved once for the whole compile: the snapshot
    # carries only the definitions it references, keys get their org -> team -> key list and
    # emitted names their own. A deleted or archived key/team simply never asks for one.
    guardrail_state = await guardrail_resolution.load(session, zone)
    for guardrail in sorted(guardrail_state.policies.values(), key=lambda g: str(g.id)):
        snap.guardrails.append(
            pb.GuardrailPolicy(
                id=str(guardrail.id),
                name=guardrail.name,
                mode=GUARDRAIL_MODE[guardrail.mode],
                plugin=pb.PluginRef(
                    plugin=guardrail.plugin,
                    params_json=_params_json(guardrail.params or {}),
                    timeout_ms=guardrail.timeout_ms,
                ),
                on_error=GUARDRAIL_ON_ERROR[guardrail.on_error],
                max_body_bytes=guardrail.max_body_bytes,
            )
        )
    # Source entities the gateway would reject are left out (with a warning) instead of
    # failing the compile, so one bad routing row never blocks revocations or budget
    # blocks for the whole fleet. The API should already refuse them (422).
    valid_upstreams: set[uuid.UUID] = set()
    for u in upstreams:
        if (problem := upstream_url_problem(u.base_url)) is not None:
            warnings.append(f"upstream {u.name!r} left out: base_url {problem}")
            continue
        if not u.name:
            warnings.append("upstream with an empty name left out")
            continue
        valid_upstreams.add(u.id)
        up = pb.Upstream(
            name=u.name,
            kind=UPSTREAM_KIND[u.kind],
            base_url=u.base_url,
            api_key_ref=u.api_key_ref or "",
            api_key_ciphertext=u.api_key_ciphertext or b"",
            timeout_ms=u.timeout_ms,
            stream_usage_mode=STREAM_USAGE_MODE[u.stream_usage_mode],
        )
        # Only a WASM plugin is emitted: a static bearer stays api_key_ref/ciphertext. An
        # upstream without one adds no field, so its bytes are unchanged.
        if u.auth_plugin is not None:
            up.auth.CopyFrom(
                pb.UpstreamAuth(
                    plugin=pb.PluginRef(
                        plugin=u.auth_plugin,
                        params_json=_params_json(u.auth_params or {}),
                        timeout_ms=u.auth_timeout_ms,
                    )
                )
            )
        if u.health_check_interval_ms is not None:
            up.health_check.CopyFrom(
                pb.HealthCheck(
                    url=u.health_url or "",
                    interval_ms=u.health_check_interval_ms,
                    timeout_ms=u.health_check_timeout_ms or 0,
                    unhealthy_threshold=u.health_check_unhealthy_threshold or 0,
                    healthy_threshold=u.health_check_healthy_threshold or 0,
                )
            )
        if u.circuit_breaker_enabled:
            up.circuit_breaker.CopyFrom(
                pb.CircuitBreaker(
                    failure_threshold=u.circuit_failure_threshold or 0,
                    open_ms=u.circuit_open_ms or 0,
                )
            )
        if u.metrics_url:
            if (problem := metrics_url_problem(u.metrics_url)) is not None:
                warnings.append(f"upstream {u.name!r}: metrics_url {problem}, left out")
            else:
                up.metrics_url = u.metrics_url
        snap.upstreams.append(up)
    valid_models = []
    undeployed: set[uuid.UUID] = set()
    for d in models:
        deployment = deployments.get(d.id)
        if deployment is None:
            # Defined, not served here: the definition is global, the deployment is not.
            undeployed.add(d.id)
            continue
        if deployment.upstream_id not in valid_upstreams:
            warnings.append(f"model {d.name!r} left out: its upstream is left out")
        elif not d.name or not deployment.upstream_model:
            warnings.append(f"model {d.name!r} left out: empty name or upstream_model")
        elif d.name in RESERVED_ALIASES:
            warnings.append(f"model {d.name!r} left out: the name is reserved")
        else:
            valid_models.append(d)
            out = pb.Model(
                name=d.name,
                upstream=upstream_name[deployment.upstream_id],
                upstream_model=deployment.upstream_model,
                type={
                    "llm": pb.MODEL_TYPE_LLM,
                    "embedding": pb.MODEL_TYPE_EMBEDDING,
                    "transcription": pb.MODEL_TYPE_TRANSCRIPTION,
                    "decision": pb.MODEL_TYPE_DECISION,
                    "passthrough": pb.MODEL_TYPE_PASSTHROUGH,
                }[d.model_type],
            )
            out.guardrail_ids.extend(guardrail_resolution.name_ids(guardrail_state, d.id))
            if (
                d.price_input_nano_usd_per_mtok is not None
                or d.price_nano_usd_per_audio_second is not None
                or d.price_nano_usd_per_request is not None
            ):
                out.price.CopyFrom(
                    pb.Price(
                        input_nano_usd_per_mtok=d.price_input_nano_usd_per_mtok or 0,
                        nano_usd_per_audio_second=d.price_nano_usd_per_audio_second or 0,
                        nano_usd_per_request=d.price_nano_usd_per_request or 0,
                        output_nano_usd_per_mtok=d.price_output_nano_usd_per_mtok or 0,
                    )
                )
            _model_body_rules(out, d, warnings)
            if deployment.chat_check_interval_ms is not None:
                out.chat_check.CopyFrom(
                    pb.ChatCheck(
                        interval_ms=deployment.chat_check_interval_ms,
                        timeout_ms=deployment.chat_check_timeout_ms or 0,
                        unhealthy_threshold=deployment.chat_check_unhealthy_threshold or 0,
                        healthy_threshold=deployment.chat_check_healthy_threshold or 0,
                    )
                )
            snap.models.append(out)
    valid_model_ids = {d.id for d in valid_models}
    model_name = {d.id: d.name for d in valid_models}
    # For a router's default level: what each emitted model accepts (None = any).
    model_reasoning = {d.id: (d.reasoning_mode, d.reasoning_fragments) for d in valid_models}

    # By name id: what aliases can point at.
    callable_names = dict(model_name)
    for r in routers:
        members_of_router = router_members.get(r.id, [])
        dropped = [
            model_by_id[m.model_id].name
            for m in members_of_router
            if m.model_id not in valid_model_ids
        ]
        members_of_router = [m for m in members_of_router if m.model_id in valid_model_ids]
        if dropped:
            warnings.append(
                f"router {r.name!r}: left-out models {dropped} removed (not available in this zone)"
            )
        if not r.name or r.name in RESERVED_ALIASES:
            warnings.append(f"router {r.name!r} left out: name is empty or reserved")
            continue
        weighted = r.strategy == "weighted"
        builtin = r.strategy in BUILTIN_PLUGINS[PluginKind.ROUTER_STRATEGY]
        router = pb.Router(
            name=r.name,
            strategy=r.strategy,
            # A strategy plugin always gets an object; a built-in takes no params.
            params_json=_params_json(r.params) if builtin else params_json(r.params),
            # 0 = the gateway's 60 s default; meaningful only for a WASM strategy.
            plugin_timeout_ms=r.plugin_timeout_ms,
            guardrail_ids=guardrail_resolution.name_ids(guardrail_state, r.id),
        )
        capability = f"strategy:{r.strategy}"
        if not builtin and capability not in advertised:
            warnings.append(
                f"router {r.name!r}: {capability} is not advertised by every connected gateway"
            )
        router_splits = splits.get(r.id, [])
        if router_splits:
            bad = None
            for sr in router_splits:
                split_rows = split_members.get(sr.id, [])
                dropped_split = [
                    model_by_id[m.model_id].name
                    for m in split_rows
                    if m.model_id not in valid_model_ids
                ]
                if dropped_split:
                    warnings.append(
                        f"router {r.name!r}: split {sr.name!r} left out models"
                        f" {dropped_split} removed (not available in this zone)"
                    )
                pool = [m for m in split_rows if m.model_id in valid_model_ids]
                if not pool:
                    bad = f"split {sr.name!r} has no models"
                elif weighted and not sum(m.weight for m in pool):
                    bad = f"split {sr.name!r} is weighted with zero total weight"
                if bad:
                    break
                router.traffic_split.append(
                    pb.TrafficSplit(
                        name=sr.name, weight=sr.weight, members=_wire_members(pool, model_name)
                    )
                )
            if bad is None and not sum(sr.weight for sr in router_splits):
                bad = "traffic split weights sum to 0"
            if bad is not None:
                warnings.append(f"router {r.name!r} left out: {bad}")
                continue
            router.sticky = STICKY_BY[r.sticky]
            if r.sticky is StickyBy.HEADER:
                router.sticky_header = r.sticky_header or ""
        else:
            if not members_of_router:
                warnings.append(f"router {r.name!r} left out: no models")
                continue
            if weighted and not sum(m.weight for m in members_of_router):
                warnings.append(f"router {r.name!r} left out: weighted with zero total weight")
                continue
            if r.sticky is not StickyBy.NONE:
                warnings.append(f"router {r.name!r}: sticky without a traffic split ignored")
            router.members.extend(_wire_members(members_of_router, model_name))
        # Session affinity is valid with or without a traffic split.
        router.session_affinity = r.session_affinity
        if r.session_affinity_header:
            router.session_affinity_header = r.session_affinity_header
        if r.retry_enabled:
            router.retry.CopyFrom(
                pb.RetryPolicy(
                    # 0 = the gateway default (2 attempts).
                    max_attempts=r.retry_max_attempts or 0,
                    retry_on_status=sorted(set(r.retry_on_status)),
                    total_timeout_ms=r.retry_total_timeout_ms,
                )
            )
        for fallback in fallbacks.get(r.id, []):
            if fallback in model_name:
                router.fallbacks.append(model_name[fallback])
            else:
                warnings.append(
                    f"router {r.name!r}: fallback {model_by_id[fallback].name!r} is left out,"
                    " dropped (not available in this zone)"
                )
        # A stored level the gateway would reject, or that a served model no longer accepts,
        # is left out with a warning instead of failing the compile (the API refuses both).
        if r.reasoning_default_level:
            pool = (
                [m.model_id for sr in router_splits for m in split_members.get(sr.id, [])]
                if router_splits
                else [m.model_id for m in members_of_router]
            ) + [fallback for fallback in fallbacks.get(r.id, []) if fallback in model_name]
            accepted = accepted_reasoning_levels(
                model_reasoning[model_id] for model_id in pool if model_id in model_reasoning
            )
            if problem := router_reasoning_problem(r.reasoning_default_level, accepted):
                warnings.append(f"router {r.name!r}: {problem}, left out")
            else:
                router.reasoning_default_level = r.reasoning_default_level
        callable_names[r.id] = r.name
        snap.routers.append(router)

    for a in aliases:
        target = callable_names.get(a.target_name_id)
        if not a.name or a.name in RESERVED_ALIASES:
            warnings.append(f"alias {a.name!r} left out: name is empty or reserved")
        elif target is None:
            reason = (
                "is not available in this zone" if a.target_name_id in undeployed else "is left out"
            )
            warnings.append(f"alias {a.name!r} left out: {a.target_name!r} {reason}")
        else:
            snap.aliases.append(
                pb.Alias(
                    name=a.name,
                    target=target,
                    guardrail_ids=guardrail_resolution.name_ids(guardrail_state, a.id),
                )
            )

    # MCP servers and A2A agents. Archived rows (`deleted_at`) stay for history and are left
    # out, exactly like an archived team. Every definition state is emitted (L2): a known
    # name must stop being "first sight" on a new pod, or a pending/rejected definition
    # would be served there. States are never rolled back (catalog_state excludes the
    # definition table), so a rejected definition cannot come back.
    mcp_servers = (
        await session.scalars(
            select(McpServer)
            .where(McpServer.zone == zone, McpServer.deleted_at.is_(None))
            .order_by(McpServer.name)
        )
    ).all()
    definitions: dict[uuid.UUID, list[McpDefinition]] = {}
    if mcp_servers:
        for definition in await session.scalars(
            select(McpDefinition)
            .where(McpDefinition.server_id.in_([s.id for s in mcp_servers]))
            .order_by(
                McpDefinition.server_id, McpDefinition.kind, McpDefinition.name, McpDefinition.hash
            )
        ):
            definitions.setdefault(definition.server_id, []).append(definition)
    for server in mcp_servers:
        out = pb.McpServer(
            id=str(server.id),
            name=server.name,
            url=server.url,
            auth=_wire_auth(
                server.auth_plugin,
                server.auth_params,
                server.secret_ref,
                server.secret_ciphertext,
                server.auth_timeout_ms,
            ),
            timeout_ms=server.timeout_ms,
            review_mode=REVIEW_MODE[server.review_mode],
        )
        out.definitions.extend(
            pb.McpDefinition(
                kind=DEFINITION_KIND[definition.kind],
                name=definition.name,
                hash=definition.hash,
                state=DEFINITION_STATE[definition.state],
            )
            for definition in definitions.get(server.id, [])
        )
        snap.mcp_servers.append(out)
    agents = (
        await session.scalars(
            select(A2aAgent)
            .where(A2aAgent.zone == zone, A2aAgent.deleted_at.is_(None))
            .order_by(A2aAgent.name)
        )
    ).all()
    for agent in agents:
        out = pb.A2aAgent(
            id=str(agent.id),
            name=agent.name,
            url=agent.url,
            card_url=agent.card_url,
            auth=_wire_auth(
                agent.auth_plugin,
                agent.auth_params,
                agent.secret_ref,
                agent.secret_ciphertext,
                agent.auth_timeout_ms,
            ),
            timeout_ms=agent.timeout_ms,
            card_json=agent.card_json,
        )
        if agent.middleware_plugin:
            out.middleware.CopyFrom(
                pb.PluginRef(
                    plugin=agent.middleware_plugin,
                    params_json=_params_json(agent.middleware_params),
                    timeout_ms=agent.middleware_timeout_ms,
                )
            )
        snap.a2a_agents.append(out)
    mcp_server_names = {server.name for server in mcp_servers}
    agent_names = {agent.name for agent in agents}

    # Python's order, not the database collation: same source state, same bytes.
    snap.models.sort(key=lambda m: m.name)
    snap.aliases.sort(key=lambda a: a.name)
    snap.routers.sort(key=lambda r: r.name)
    snap.mcp_servers.sort(key=lambda s: s.name)
    snap.a2a_agents.sort(key=lambda a: a.name)

    # Orgs, teams, key owners and keys: four levels of quotas. Archived teams keep their
    # rows for history but contribute nothing to the snapshot; they still count toward the
    # org's derived spend.
    orgs = {o.id: o for o in await session.scalars(select(Org))}
    all_teams = {t.id: t for t in await session.scalars(select(Team))}
    teams = {team_id: t for team_id, t in all_teams.items() if t.deleted_at is None}
    # A key's own model list (LIST only): its direct names plus its groups' current
    # members, read for every key in two queries instead of three correlated subqueries per
    # key (the key query below defers those columns).
    key_granted: dict[uuid.UUID, set[str]] = {}
    for key_id, name in await session.execute(
        select(PolicyGrant.key_id, CatalogName.name)
        .join(CatalogName, CatalogName.id == PolicyGrant.name_id)
        .where(PolicyGrant.key_id.is_not(None))
    ):
        key_granted.setdefault(key_id, set()).add(name)
    for key_id, name in await session.execute(
        select(PolicyGroupGrant.key_id, CatalogName.name)
        .join(ModelGroupMember, ModelGroupMember.group_id == PolicyGroupGrant.group_id)
        .join(CatalogName, CatalogName.id == ModelGroupMember.name_id)
        .where(PolicyGroupGrant.key_id.is_not(None))
    ):
        key_granted.setdefault(key_id, set()).add(name)

    members = {(m.team_id, m.user_id): m for m in await session.scalars(select(TeamMember))}
    # Inherited administrators may own keys in the teams they administer (keys/owners.py).
    installation_admins = set(await session.scalars(select(InstallationAdmin.user_id)))
    org_admins = set((await session.execute(select(OrgAdmin.org_id, OrgAdmin.user_id))).all())
    member_policies = {
        (m.team_id, m.user_id): m for m in await session.scalars(select(MemberPolicy))
    }
    service_accounts = {a.id: a for a in await session.scalars(select(ServiceAccount))}
    active_users = set(await session.scalars(select(User.id).where(User.is_active.is_(True))))
    keys = (
        await session.scalars(
            select(ApiKey)
            .options(
                defer(ApiKey.allowed_models),
                defer(ApiKey.allowed_groups),
                defer(ApiKey.granted_models),
            )
            .where(ApiKey.zone == zone, ApiKey.lifecycle != KeyLifecycle.REVOKED)
            .order_by(ApiKey.id)
        )
    ).all()
    if len(keys) > max_keys:
        raise CompileError(f"{len(keys)} keys exceed the limit of {max_keys}")

    # Per-zone limits, budgets and member defaults. One read each for this zone.
    zone_limit_rows = list(await session.scalars(select(ZoneLimit).where(ZoneLimit.zone == zone)))
    org_limits = {row.org_id: row for row in zone_limit_rows if row.org_id is not None}
    team_limits = {
        row.team_id: row
        for row in zone_limit_rows
        if row.team_id is not None
        and row.org_id is None
        and row.user_id is None
        and row.service_account_id is None
    }
    member_limits = {
        (row.team_id, row.user_id): row for row in zone_limit_rows if row.user_id is not None
    }
    account_limits = {
        row.service_account_id: row for row in zone_limit_rows if row.service_account_id is not None
    }
    member_defaults_by_team = {
        row.team_id: row
        for row in await session.scalars(
            select(ZoneMemberDefaults).where(ZoneMemberDefaults.zone == zone)
        )
    }
    # A zone without any hard budget emits no budget scope for any key; skip the per-key
    # work entirely (the common case, and the request-path bench's 10k-key fixture).
    has_zone_budget = any(row.budget_nano_usd is not None for row in zone_limit_rows)
    window_start, window_end = month_window(now)
    window_end_ms = _ms(window_end)
    spent = {
        (row.scope_type, row.scope_id): row.cost_nano_usd
        for row in await session.execute(
            select(UsageTotal.scope_type, UsageTotal.scope_id, UsageTotal.cost_nano_usd).where(
                UsageTotal.zone == zone, UsageTotal.window_start == window_start
            )
        )
    }
    # Org spend is derived: the sum of every team of the org (archived included), so the
    # org level needs no total row and can never drift from its teams. It is this zone's
    # spend only.
    org_spent = {org_id: 0 for org_id in orgs}
    for team in all_teams.values():
        if team.org_id in org_spent:
            org_spent[team.org_id] += spent.get((ScopeType.TEAM, team.id), 0)

    def over_budget(level: ScopeType, scope_id: uuid.UUID, limits) -> bool:
        budget = getattr(limits, "budget_nano_usd", None)
        if budget is None:
            return False
        used = (
            org_spent.get(scope_id, 0)
            if level is ScopeType.ORG
            else spent.get((level, scope_id), 0)
        )
        return used >= budget

    for t in sorted(teams.values(), key=lambda t: str(t.id)):
        snap.teams.append(pb.Team(id=str(t.id), name=t.name))

    budget_scopes_emitted = False

    team_effective_policies = {
        team_id: team_effective(
            org_effective(orgs[team.org_id], org_limits.get(team.org_id)),
            team,
            team_limits.get(team_id),
        )
        for team_id, team in teams.items()
        if team.org_id in orgs
    }

    for k in sorted(keys, key=lambda k: str(k.id)):
        team = teams.get(k.team_id)
        if team is None:
            # An archived team's keys are revoked by the archive transaction; a row left
            # behind must never reach the gateway.
            continue
        org = orgs[team.org_id]
        team_eff = team_effective_policies[team.id]
        defaults = member_defaults_by_team.get(team.id)
        owner_gone = False
        if k.owner_kind is KeyOwnerKind.USER:
            member = members.get((k.team_id, k.user_id))
            owner_policy = member_policies.get((k.team_id, k.user_id))
            # keys/reconciler.py suspends keys whose external membership was revoked.
            owner_gone = k.user_id not in active_users or (
                require_local_membership
                and member is None
                and k.user_id not in installation_admins
                and (team.org_id, k.user_id) not in org_admins
            )
            service_account = False
        else:
            owner_policy = service_accounts[k.service_account_id]
            if owner_policy.deactivated_at is not None:
                # A deactivated service account's keys leave the snapshot; reactivating
                # the account brings the non-revoked ones back on the next compile.
                continue
            service_account = True
        owner_eff = owner_effective(
            team_eff,
            defaults,
            policy_of(owner_policy) if owner_policy is not None else None,
            service_account=service_account,
        )
        # The key level narrows the owner's models (owner ∩ key under LIST).
        key_eff = key_effective(owner_eff, k, key_granted.get(k.id, ()))
        key_policy = pb.EffectivePolicy(
            allow_all_models=key_eff.models is None,
            allowed_models=sorted(key_eff.models or ()),
            # The request-path guardrails, in execution order: org, team, key, each level by
            # name, deduplicated. The called name's own list is appended by the gateway.
            guardrail_ids=guardrail_resolution.key_ids(
                guardrail_state, org_id=org.id, team_id=team.id, key_id=k.id
            ),
            # MCP and A2A mirror the model set: universal (`None`) means every server with
            # every approved tool / every agent. Grants naming a server or agent the
            # snapshot left out (an archived target) are dropped, so the gateway never
            # receives a reference it cannot resolve.
            allow_all_mcp=owner_eff.mcp is None,
            mcp_grants=[
                pb.McpGrant(
                    server=server,
                    all_tools=tools is None,
                    tools=[] if tools is None else sorted(tools),
                )
                for server, tools in sorted((owner_eff.mcp or {}).items())
                if server in mcp_server_names
            ],
            allow_all_agents=owner_eff.agents is None,
            allowed_agents=sorted(name for name in (owner_eff.agents or ()) if name in agent_names),
        )
        scopes: list[pb.RateLimitScope] = []
        if (rl := rate_limit_scope("org", org.id, org_limits.get(org.id))) is not None:
            scopes.append(rl)
        if (rl := rate_limit_scope("team", team.id, team_limits.get(team.id))) is not None:
            scopes.append(rl)
        if k.owner_kind is KeyOwnerKind.USER:
            # The member level's values are the exception, else the team's defaults,
            # even without a membership row (external authz backend). Emit the clamped
            # effective value so the scope matches /users/me.
            limits = _owner_scope_limits(
                member_limits.get((k.team_id, k.user_id)),
                defaults,
                team_eff,
                service_account=False,
            )
            if any(value is not None for value in limits):
                scopes.append(
                    pb.RateLimitScope(
                        id=f"member:{k.owner_scope[1]}",
                        limit=pb.RateLimit(
                            requests_per_minute=limits[0] or 0,
                            tokens_per_minute=limits[1] or 0,
                        ),
                    )
                )
        else:
            limits = _owner_scope_limits(
                account_limits.get(k.service_account_id),
                defaults,
                team_eff,
                service_account=True,
            )
            # A service account with no limit of its own adds no scope: the team's
            # scope already enforces the same effective value.
            if any(value is not None for value in limits):
                scopes.append(
                    pb.RateLimitScope(
                        id=f"sa:{k.owner_scope[1]}",
                        limit=pb.RateLimit(
                            requests_per_minute=limits[0] or 0,
                            tokens_per_minute=limits[1] or 0,
                        ),
                    )
                )
        if (rl := rate_limit_scope("key", str(k.id), k)) is not None:
            scopes.append(rl)
        key_policy.rate_limit_scopes.extend(scopes)

        # One local guard per level that sets a budget. Only a stored owner level can set
        # one (the member defaults carry limits, never a budget).
        budget_scopes: list[pb.BudgetScope] = []
        if has_zone_budget:
            if (
                scope := budget_scope(
                    "org", org.id, org_limits.get(org.id), org_spent.get(org.id, 0), window_end_ms
                )
            ) is not None:
                budget_scopes.append(scope)
            if (
                scope := budget_scope(
                    "team",
                    team.id,
                    team_limits.get(team.id),
                    spent.get((ScopeType.TEAM, team.id), 0),
                    window_end_ms,
                )
            ) is not None:
                budget_scopes.append(scope)
            if owner_policy is not None:
                level, owner_id = k.owner_scope
                owner_limits = (
                    account_limits.get(k.service_account_id)
                    if k.owner_kind is KeyOwnerKind.SERVICE_ACCOUNT
                    else member_limits.get((k.team_id, k.user_id))
                )
                if (
                    scope := budget_scope(
                        "member" if level is ScopeType.MEMBER else "sa",
                        owner_id,
                        owner_limits,
                        spent.get((level, owner_id), 0),
                        window_end_ms,
                    )
                ) is not None:
                    budget_scopes.append(scope)
        key_policy.budget_scopes.extend(budget_scopes)
        if budget_scopes:
            budget_scopes_emitted = True

        if k.lifecycle is KeyLifecycle.SUSPENDED or owner_gone:
            status = pb.KEY_STATUS_SUSPENDED
        elif (
            over_budget(ScopeType.ORG, org.id, org_limits.get(org.id))
            or over_budget(ScopeType.TEAM, team.id, team_limits.get(team.id))
            or (
                owner_policy is not None
                and over_budget(
                    *k.owner_scope,
                    account_limits.get(k.service_account_id)
                    if k.owner_kind is KeyOwnerKind.SERVICE_ACCOUNT
                    else member_limits.get((k.team_id, k.user_id)),
                )
            )
        ):
            status = pb.KEY_STATUS_BUDGET_EXCEEDED
            key_policy.budget_window_end_unix_ms = window_end_ms
        else:
            status = pb.KEY_STATUS_ACTIVE

        api_key = pb.ApiKey(
            key_id=str(k.id),
            key_hash=k.key_hash,
            team_id=str(k.team_id),
            status=status,
            expires_at_unix_ms=expiry_ms(k.expires_at),
            policy=key_policy,
        )
        # The previous hash carries its own expiry so a gateway booting from its persisted
        # snapshot keeps enforcing it while the control plane is down. Once it is past,
        # this compile omits it and the delta removes it from every gateway.
        if k.previous_key_hash and k.previous_key_expires_at is not None:
            previous_expires = expiry_ms(k.previous_key_expires_at)
            if k.expires_at is not None:
                previous_expires = min(previous_expires, expiry_ms(k.expires_at))
            if previous_expires > _ms(now):
                api_key.previous_key_hash = k.previous_key_hash
                api_key.previous_key_expires_at_unix_ms = previous_expires
        snap.api_keys.append(api_key)

    # 0 is the sentinel for "this snapshot carries no budget scopes": without them the
    # gateway charges nothing locally, exactly as before the field existed.
    if budget_scopes_emitted:
        snap.budget_as_of_unix_ms = _ms(now)

    # Keep only the definitions some emitted key or name runs: one bound only to an
    # archived team, a revoked key or a name not deployed here must not require its
    # plugin from this zone's gateways.
    referenced = {gid for k in snap.api_keys for gid in k.policy.guardrail_ids}
    for entities in (snap.models, snap.aliases, snap.routers):
        referenced.update(gid for entity in entities for gid in entity.guardrail_ids)
    kept = [g for g in snap.guardrails if g.id in referenced]
    if len(kept) != len(snap.guardrails):
        del snap.guardrails[:]
        snap.guardrails.extend(kept)

    snap.required_capabilities.extend(capabilities_used(snap))

    # Defensive: everything above should already guarantee this. A snapshot the gateway
    # would NACK is never published.
    try:
        validate_snapshot(snap, max_bytes=max_bytes, max_keys=max_keys)
    except SnapshotInvalid as exc:
        raise CompileError(str(exc)) from exc
    for w in warnings:
        log.warning("compile %s: %s", zone, w)
    return CompiledSnapshot(
        snapshot=snap,
        source_revision=revision,
        key_count=len(snap.api_keys),
        warnings=tuple(warnings),
    )
