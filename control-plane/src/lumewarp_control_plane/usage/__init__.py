"""Usage ingestion and monthly budget evaluation.

A report is validated before any writes, then inserted idempotently with its aggregate
updates, budget transitions, audit rows and outbox work in one caller-owned transaction.
Every newly inserted event -- LLM, MCP or A2A -- also adds to the hourly `usage_rollup` in
the same transaction; a deduped replay adds nothing there either. Only LLM events reach
`usage_totals` and the budgets: an MCP or A2A request is recorded, never limited or priced,
because those protocols have no budgets (models.TrafficKind).

Late events: a day outside the maintained partition window gets a partition on demand
(`usage.partitions.ensure_partition_for`) as long as it is inside retention. An event older
than `LUMEWARP_USAGE_RETENTION_DAYS` is dropped and counted, never stored or rolled up.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from weakref import WeakKeyDictionary

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane import audit, outbox
from lumewarp_control_plane._proto.lumewarp.usage.v1 import usage_pb2
from lumewarp_control_plane.db import SessionFactory
from lumewarp_control_plane.ids import valid_gateway_id
from lumewarp_control_plane.metrics import DISCARD, Metrics
from lumewarp_control_plane.models import (
    ActorType,
    ApiKey,
    RequestOutcome,
    ScopeType,
    TrafficKind,
    UsageEvent,
    UsageState,
    UsageTotal,
    ZoneLimit,
    member_scope_id,
)
from lumewarp_control_plane.settings import Settings, get_settings
from lumewarp_control_plane.usage.catalog import resolve_catalog_ids
from lumewarp_control_plane.usage.org_budget import enforce_org_budgets
from lumewarp_control_plane.usage.partitions import (
    ENDPOINT_MODEL_TYPES,
    PARTITION_DAYS_AFTER,
    PARTITION_DAYS_BEFORE,
    ensure_partition_for,
    partition_days,
)
from lumewarp_control_plane.usage.rollup import aggregate_events, upsert_rollup
from lumewarp_control_plane.windows import month_window

log = logging.getLogger(__name__)
_MAX_BIGINT = 2**63 - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# asyncpg caps one statement at 32767 bind parameters; 40 columns per event row.
_INSERT_CHUNK_EVENTS = 800
# Fields taken from the wire; the key owner is added from api_keys after validation.
_EVENT_FIELDS = (
    "request_id",
    "gateway_id",
    "ts",
    "started_at",
    "key_id",
    "team_id",
    "requested",
    "model",
    "alias",
    "router",
    "upstream",
    "upstream_model",
    "fallback",
    "attempts",
    "kind",
    "target",
    "method",
    "tool",
    "endpoint",
    "status",
    "stream",
    "prompt_tokens",
    "completion_tokens",
    "audio_ms",
    "error_code",
    "ttft_ms",
    "guardrail_action",
    "guardrail_name",
    "cost_nano_usd",
    "cost_known",
    "duration_ms",
    "config_version",
    "usage_state",
    "outcome",
    "zone",
)
_USAGE_FIELDS = (*_EVENT_FIELDS, "owner_kind", "owner_id")
# Per-event skip messages that are not field validation errors, and their metric reason.
_REUSED_IN_BATCH = "request_id reused with different event data"
_CONFLICTS_STORED = "request_id conflicts with a different stored event"
_KEY_MISMATCH = "usage key unknown or not in the event's team"
# usage.proto: an unspecified kind is LLM, so events from an older gateway stay LLM requests.
_KIND = {
    usage_pb2.TRAFFIC_KIND_UNSPECIFIED: TrafficKind.LLM,
    usage_pb2.TRAFFIC_KIND_LLM: TrafficKind.LLM,
    usage_pb2.TRAFFIC_KIND_MCP: TrafficKind.MCP,
    usage_pb2.TRAFFIC_KIND_A2A: TrafficKind.A2A,
}
# usage.proto's guardrail decisions; a rejected request never carries one.
_GUARDRAIL_ACTIONS = frozenset(
    {"denied", "rewritten", "monitor_denied", "error_open", "error_closed"}
)
# `lumewarp_cp_usage_events_skipped_total{reason}`: a bounded set. Every other message comes
# from `_prepare_event` (malformed fields) and maps to "invalid_event".
SKIP_REASONS = ("invalid_event", "request_id_conflict", "key_mismatch")
_SKIP_REASON = {
    _REUSED_IN_BATCH: "request_id_conflict",
    _CONFLICTS_STORED: "request_id_conflict",
    _KEY_MISMATCH: "key_mismatch",
}

# Partition days this process has seen in the catalog, per database engine. Days inside
# the maintained window (today -7..today +7 UTC) are guaranteed by startup and the daily
# pass and need no entry; a day created on demand is not cached either, because its
# transaction may still roll back. Only catalog-confirmed days are remembered.
_known_partition_days: WeakKeyDictionary[object, set[date]] = WeakKeyDictionary()


# An event stamped further ahead than this (relative to the control plane's clock) is invalid.
_MAX_FUTURE_SKEW = timedelta(days=1)


class InvalidUsageBatch(ValueError):
    """A malformed or inconsistent report; no part of the batch may be committed."""


@dataclass(frozen=True)
class _PreparedEvent:
    request_id: uuid.UUID
    values: dict[str, object]


def _uuid(value: str, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise InvalidUsageBatch(f"invalid {field}") from exc


def _timestamp(ms: int, field: str, *, optional: bool = False) -> datetime | None:
    if optional and ms == 0:
        return None
    if not isinstance(ms, int) or ms <= 0:
        raise InvalidUsageBatch(f"invalid {field}")
    try:
        return _EPOCH + timedelta(milliseconds=ms)
    except OverflowError as exc:
        raise InvalidUsageBatch(f"invalid {field}") from exc


def _bounded_int(value: int, field: str, *, maximum: int = _MAX_BIGINT) -> int:
    if not isinstance(value, int) or value < 0 or value > maximum:
        raise InvalidUsageBatch(f"invalid {field}")
    return value


def _prepare_event(gateway_id: str, zone: str, event: usage_pb2.UsageEvent) -> _PreparedEvent:
    if not event.request_id:
        raise InvalidUsageBatch("request_id is required")
    request_id = _uuid(event.request_id, "request_id")
    key_id = _uuid(event.key_id, "key_id")
    team_id = _uuid(event.team_id, "team_id")
    try:
        kind = _KIND[event.kind]
    except KeyError as exc:
        raise InvalidUsageBatch("invalid kind") from exc
    # A rejected request may never reach routing: authentication runs before the body is
    # read (no requested name) and policy rejections happen before a model is chosen. The
    # provenance fields are retained verbatim; ids are resolved in bulk after validation.
    rejected = event.outcome == usage_pb2.REQUEST_OUTCOME_REJECTED
    # usage.proto: an MCP or A2A event has no model, alias, router, upstream, tokens or cost.
    llm = kind is TrafficKind.LLM
    # `requested` is client input on rejected requests; Postgres text cannot hold NUL. An LLM
    # event names both unless it was rejected before a model was chosen; a non-LLM event names
    # neither.
    if len(event.requested) > 400 or "\x00" in event.requested:
        raise InvalidUsageBatch("invalid requested")
    if llm and not (event.requested or rejected):
        raise InvalidUsageBatch("invalid requested")
    if len(event.model) > 400 or "\x00" in event.model:
        raise InvalidUsageBatch("invalid model")
    if llm and not (event.model or rejected):
        raise InvalidUsageBatch("invalid model")
    if not llm and (event.requested or event.model):
        raise InvalidUsageBatch("an MCP or A2A event names no requested or model")
    for field, maximum in (
        ("alias", 400),
        ("router", 400),
        ("upstream", 200),
        ("upstream_model", 400),
    ):
        value = getattr(event, field)
        if len(value) > maximum or "\x00" in value or (value and not llm):
            raise InvalidUsageBatch(f"invalid {field}")
    for field, maximum in (("target", 200), ("method", 128), ("tool", 400)):
        value = getattr(event, field)
        if len(value) > maximum or "\x00" in value or (value and llm):
            raise InvalidUsageBatch(f"invalid {field}")
    if not event.endpoint or len(event.endpoint) > 64:
        raise InvalidUsageBatch("invalid endpoint")
    if event.status > 599:
        raise InvalidUsageBatch("invalid status")
    if event.duration_ms > 2**31 - 1:
        raise InvalidUsageBatch("invalid duration_ms")
    if event.config_version > _MAX_BIGINT:
        raise InvalidUsageBatch("invalid config_version")

    state_map = {
        usage_pb2.USAGE_STATE_REPORTED: UsageState.REPORTED,
        usage_pb2.USAGE_STATE_MISSING: UsageState.MISSING,
        usage_pb2.USAGE_STATE_PARTIAL: UsageState.PARTIAL,
        usage_pb2.USAGE_STATE_INVALID: UsageState.INVALID,
    }
    outcome_map = {
        usage_pb2.REQUEST_OUTCOME_COMPLETED: RequestOutcome.COMPLETED,
        usage_pb2.REQUEST_OUTCOME_CLIENT_CANCELLED: RequestOutcome.CLIENT_CANCELLED,
        usage_pb2.REQUEST_OUTCOME_UPSTREAM_ERROR: RequestOutcome.UPSTREAM_ERROR,
        usage_pb2.REQUEST_OUTCOME_REJECTED: RequestOutcome.REJECTED,
    }
    try:
        usage_state = state_map[event.usage_state]
        outcome = outcome_map[event.outcome]
    except KeyError as exc:
        raise InvalidUsageBatch("usage_state and outcome must be specified") from exc

    prompt_tokens = _bounded_int(event.prompt_tokens, "prompt_tokens")
    completion_tokens = _bounded_int(event.completion_tokens, "completion_tokens")
    cost = _bounded_int(event.cost_nano_usd, "cost_nano_usd")
    audio_ms = _bounded_int(event.audio_ms, "audio_ms")
    error_code = event.error_code
    if len(error_code) > 64 or "\x00" in error_code:
        raise InvalidUsageBatch("invalid error_code")
    guardrail_action = event.guardrail_action
    if guardrail_action and guardrail_action not in _GUARDRAIL_ACTIONS:
        raise InvalidUsageBatch("invalid guardrail_action")
    guardrail_name = event.guardrail_name
    if len(guardrail_name) > 200 or "\x00" in guardrail_name:
        raise InvalidUsageBatch("invalid guardrail_name")
    if guardrail_name and not guardrail_action:
        raise InvalidUsageBatch("guardrail_name requires guardrail_action")
    if not llm and (guardrail_action or guardrail_name):
        raise InvalidUsageBatch("an MCP or A2A event carries no guardrail outcome")
    ttft_ms = _bounded_int(event.ttft_ms, "ttft_ms", maximum=2**31 - 1)
    if not llm and (prompt_tokens or completion_tokens or audio_ms or cost or event.cost_known):
        raise InvalidUsageBatch("an MCP or A2A event carries no tokens or cost")
    # A passthrough endpoint's cost can be known without reported usage: a
    # per-request price, or a free endpoint (tokenize/detokenize).
    if (
        event.cost_known
        and usage_state is not UsageState.REPORTED
        and ENDPOINT_MODEL_TYPES.get(event.endpoint) != "passthrough"
    ):
        raise InvalidUsageBatch("known cost requires reported usage")
    if not event.cost_known and cost != 0:
        raise InvalidUsageBatch("unknown cost must be zero")

    ts = _timestamp(event.timestamp_unix_ms, "timestamp_unix_ms")
    # A bad gateway clock must not create far-future partitions; replays of the past are fine.
    if ts is not None and ts > datetime.now(UTC) + _MAX_FUTURE_SKEW:
        raise InvalidUsageBatch("invalid timestamp_unix_ms")

    values: dict[str, object] = {
        "request_id": request_id,
        "gateway_id": gateway_id,
        "zone": zone,
        "ts": ts,
        "started_at": _timestamp(event.started_at_unix_ms, "started_at_unix_ms", optional=True),
        "key_id": key_id,
        "team_id": team_id,
        "requested": event.requested,
        "model": "" if rejected else event.model,
        "alias": event.alias,
        "router": event.router,
        "upstream": event.upstream,
        "upstream_model": event.upstream_model,
        "fallback": event.fallback,
        "attempts": event.attempts,
        "kind": kind,
        "target": event.target,
        "method": event.method,
        "tool": event.tool,
        "endpoint": event.endpoint,
        "status": event.status,
        "stream": event.stream,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "audio_ms": audio_ms,
        "error_code": error_code or None,
        "ttft_ms": ttft_ms or None,
        "guardrail_action": guardrail_action or None,
        "guardrail_name": guardrail_name or None,
        "cost_nano_usd": cost,
        "cost_known": event.cost_known,
        "duration_ms": event.duration_ms,
        "config_version": event.config_version,
        "usage_state": usage_state,
        "outcome": outcome,
    }
    if not llm:
        # No names to resolve, but every row of a bulk insert carries the same keys.
        values |= {"model_id": None, "alias_id": None, "router_id": None}
    return _PreparedEvent(request_id=request_id, values=values)


def _same_event(existing: UsageEvent, values: dict[str, object]) -> bool:
    """Whether a replay of one request id carries the same values as the stored row."""
    return all(getattr(existing, field) == values[field] for field in _USAGE_FIELDS)


def _add_totals(
    totals: dict[tuple[str, ScopeType, uuid.UUID, datetime], list[int]],
    values: dict[str, object],
    key: ApiKey,
) -> None:
    start, _ = month_window(values["ts"])  # type: ignore[arg-type]
    amounts = (
        int(values["cost_nano_usd"]),
        int(values["prompt_tokens"]),
        int(values["completion_tokens"]),
        1,
        int(not bool(values["cost_known"])),
        int(values["audio_ms"]),
    )
    zone = str(values["zone"])
    for kind, scope_id in ((ScopeType.TEAM, key.team_id), key.owner_scope):
        bucket = totals.setdefault((zone, kind, scope_id, start), [0, 0, 0, 0, 0, 0])
        for i, amount in enumerate(amounts):
            bucket[i] += amount
            if bucket[i] > _MAX_BIGINT:
                raise InvalidUsageBatch("aggregate value exceeds database range")


async def _validate_key_hierarchy(
    session: AsyncSession, zone: str, prepared: Sequence[_PreparedEvent]
) -> tuple[set[uuid.UUID], dict[uuid.UUID, ApiKey]]:
    """Return the request ids whose key is unknown, in another team or in another zone.

    Valid events get the key's owner added to their values. The zone comes from the
    authenticated gateway token, never from the event.
    """
    key_ids = {item.values["key_id"] for item in prepared}
    if not key_ids:
        return set(), {}
    keys = (await session.execute(select(ApiKey).where(ApiKey.id.in_(key_ids)))).scalars().all()
    by_id = {key.id: key for key in keys}
    mismatched: set[uuid.UUID] = set()
    for item in prepared:
        values = item.values
        key = by_id.get(values["key_id"])  # type: ignore[arg-type]
        if key is None or key.team_id != values["team_id"] or key.zone != zone:
            mismatched.add(item.request_id)
            continue
        values["owner_kind"] = key.owner_kind
        values["owner_id"] = key.owner_id
    return mismatched, by_id


async def _upsert_totals(
    session: AsyncSession,
    aggregates: dict[tuple[str, ScopeType, uuid.UUID, datetime], list[int]],
) -> tuple[list[UsageTotal], dict[tuple[str, ScopeType, uuid.UUID, datetime], int]]:
    # Create and lock aggregate rows in one stable total order. The previous spend is kept
    # under the same row lock so budget threshold crossings remain correct after a policy
    # budget is raised within a month.
    keys = sorted(aggregates, key=lambda k: (k[3], k[0], k[1].value, k[2].hex))
    rows: list[UsageTotal] = []
    previous_costs: dict[tuple[str, ScopeType, uuid.UUID, datetime], int] = {}
    now = datetime.now(UTC)
    for zone, scope_type, scope_id, window_start in keys:
        key = (zone, scope_type, scope_id, window_start)
        ensure = pg_insert(UsageTotal).values(
            zone=zone,
            scope_type=scope_type,
            scope_id=scope_id,
            window_start=window_start,
        )
        await session.execute(
            ensure.on_conflict_do_nothing(
                index_elements=[
                    UsageTotal.zone,
                    UsageTotal.scope_type,
                    UsageTotal.scope_id,
                    UsageTotal.window_start,
                ]
            )
        )
        total = (
            await session.execute(
                select(UsageTotal)
                .where(
                    UsageTotal.zone == zone,
                    UsageTotal.scope_type == scope_type,
                    UsageTotal.scope_id == scope_id,
                    UsageTotal.window_start == window_start,
                )
                .with_for_update()
            )
        ).scalar_one()
        previous_costs[key] = total.cost_nano_usd
        cost, prompt, completion, requests, unknown, audio = aggregates[key]
        for field, increment in (
            ("cost_nano_usd", cost),
            ("prompt_tokens", prompt),
            ("completion_tokens", completion),
            ("request_count", requests),
            ("unknown_cost_count", unknown),
            ("audio_ms", audio),
        ):
            updated = getattr(total, field) + increment
            if updated > _MAX_BIGINT:
                raise InvalidUsageBatch("aggregate value exceeds database range")
            setattr(total, field, updated)
        total.updated_at = now
        rows.append(total)
    await session.flush()
    return rows, previous_costs


async def _budget_policy(
    session: AsyncSession,
    zone: str,
    keys: dict[uuid.UUID, ApiKey],
    aggregates: dict[tuple[str, ScopeType, uuid.UUID, datetime], list[int]],
):
    """(hard, team_id) per aggregated level in `zone`.

    A member removed while their events were in flight has no budget left to evaluate; the
    team's still applies. Budgets are the zone's `zone_limits` rows only.
    """
    policies: dict[tuple[ScopeType, uuid.UUID], tuple[int | None, uuid.UUID]] = {}
    for row in await session.scalars(select(ZoneLimit).where(ZoneLimit.zone == zone)):
        if row.org_id is not None:
            policies[(ScopeType.ORG, row.org_id)] = (row.budget_nano_usd, row.org_id)
        elif row.user_id is not None:
            policies[(ScopeType.MEMBER, member_scope_id(row.team_id, row.user_id))] = (
                row.budget_nano_usd,
                row.team_id,
            )
        elif row.service_account_id is not None:
            policies[(ScopeType.SERVICE_ACCOUNT, row.service_account_id)] = (
                row.budget_nano_usd,
                row.team_id,
            )
        elif row.team_id is not None:
            policies[(ScopeType.TEAM, row.team_id)] = (row.budget_nano_usd, row.team_id)
    for key in keys.values():
        policies.setdefault((ScopeType.TEAM, key.team_id), (None, key.team_id))
        level, scope_id = key.owner_scope
        policies.setdefault((level, scope_id), (None, key.team_id))
    # Make missing rows a consistency failure rather than silently dropping an aggregate.
    for scope_zone, kind, scope_id, _ in aggregates:
        if scope_zone != zone or (kind, scope_id) not in policies:
            raise RuntimeError(
                f"budget scope disappeared during usage ingestion: {scope_zone}:{kind}:{scope_id}"
            )
    return policies


async def _evaluate_budgets(
    session: AsyncSession,
    gateway_id: str,
    zone: str,
    aggregate_rows: Sequence[UsageTotal],
    aggregates: dict[tuple[str, ScopeType, uuid.UUID, datetime], list[int]],
    previous_costs: dict[tuple[str, ScopeType, uuid.UUID, datetime], int],
    policies: dict[tuple[ScopeType, uuid.UUID], tuple[int | None, uuid.UUID]],
) -> bool:
    now = datetime.now(UTC)
    current_window = month_window(now)[0]
    hard_current_month_exceeded = False
    for total in aggregate_rows:
        hard, team_id = policies[(total.scope_type, total.scope_id)]
        window_start = total.window_start
        previous_cost = previous_costs[(total.zone, total.scope_type, total.scope_id, window_start)]
        hard_crossed = (
            hard is not None and total.cost_nano_usd >= hard and total.exceeded_at is None
        )
        # A zero budget is exceeded before any spend, so it can never be "crossed" by cost;
        # it counts once, when the window is first marked exceeded.
        hard_threshold_crossed = (
            hard is not None and previous_cost < hard <= total.cost_nano_usd
        ) or (hard == 0 and hard_crossed)
        if window_start == current_window and hard_threshold_crossed:
            hard_current_month_exceeded = True
        if not hard_crossed:
            continue
        total.exceeded_at = now
        audit.record(
            session,
            actor_type=ActorType.SYSTEM,
            actor_id=f"usage:{gateway_id}" if gateway_id else "usage",
            action="budget.hard_exceeded",
            resource_type=total.scope_type.value,
            resource_id=total.scope_id,
            team_id=team_id if total.scope_type is not ScopeType.ORG else None,
            details={
                "zone": zone,
                "window_start": window_start.isoformat(),
                "spent_nano_usd": total.cost_nano_usd,
                "budget_nano_usd": hard,
            },
        )
    return hard_current_month_exceeded


def _partition_cache_key(session: AsyncSession) -> object:
    """The per-database key of the partition-day cache."""
    bind = session.bind
    if bind is None:
        return session
    return getattr(bind, "engine", bind)


async def _ensure_event_partitions(
    session: AsyncSession,
    prepared: Sequence[_PreparedEvent],
    retention_days: int,
    metrics: Metrics,
) -> set[uuid.UUID]:
    """Ensure a partition for every event day; return the request ids to drop.

    The hot path handles the maintained window with no catalog query. A day outside it is
    checked once per ingest call, and days this process already saw in the catalog come
    from an in-process set. Events older than `retention_days` are dropped and counted by
    `ensure_partition_for` without touching a partition.
    """
    now = datetime.now(UTC)
    today = now.date()
    cutoff = today - timedelta(days=retention_days) if retention_days > 0 else None
    first = today - timedelta(days=PARTITION_DAYS_BEFORE)
    last = today + timedelta(days=PARTITION_DAYS_AFTER)
    by_day: dict[date, list[_PreparedEvent]] = {}
    for item in prepared:
        by_day.setdefault(item.values["ts"].date(), []).append(item)  # type: ignore[union-attr]
    known = _known_partition_days.setdefault(_partition_cache_key(session), set())
    dropped: set[uuid.UUID] = set()
    missing: set[date] = set()
    for day, items in sorted(by_day.items()):
        if cutoff is not None and day < cutoff:
            # One call refuses the whole day (no DDL) and counts one event; the rest are
            # added to the same counter.
            kept = await ensure_partition_for(
                session,
                items[0].values["ts"],  # type: ignore[arg-type]
                retention_days=retention_days,
                now=now,
                metrics=metrics,
            )
            assert kept is False
            if len(items) > 1:
                metrics.usage_partition_late_events.inc(len(items) - 1)
            dropped.update(item.request_id for item in items)
        elif first <= day <= last or day in known:
            continue
        else:
            missing.add(day)
    if missing:
        existing = set(await partition_days(session))
        known.update(missing & existing)
        for day in sorted(missing - existing):
            try:
                kept = await ensure_partition_for(
                    session,
                    by_day[day][0].values["ts"],  # type: ignore[arg-type]
                    retention_days=retention_days,
                    now=now,
                )
            except Exception:
                metrics.usage_partition_errors.labels("late_event").inc()
                raise
            if not kept:  # pragma: no cover - the cutoff was checked above
                dropped.update(item.request_id for item in by_day[day])
                metrics.usage_partition_late_events.inc(len(by_day[day]))
    return dropped


async def _persist_events(
    session: AsyncSession,
    gateway_id: str,
    zone: str,
    by_id: dict[uuid.UUID, _PreparedEvent],
    keys: dict[uuid.UUID, ApiKey],
    accepted: int,
    rejected: Counter[str],
) -> int:
    # Insert in request_id order so overlapping batches take event row locks in one order.
    ordered = [by_id[request_id] for request_id in sorted(by_id)]
    inserted_ids: set[uuid.UUID] = set()
    for start in range(0, len(ordered), _INSERT_CHUNK_EVENTS):
        chunk = ordered[start : start + _INSERT_CHUNK_EVENTS]
        insert_stmt = pg_insert(UsageEvent).values([item.values for item in chunk])
        inserted_ids.update(
            (
                await session.execute(
                    insert_stmt.on_conflict_do_nothing(
                        index_elements=[UsageEvent.request_id, UsageEvent.ts]
                    ).returning(UsageEvent.request_id)
                )
            ).scalars()
        )
    # Every newly inserted event, whatever its traffic kind, adds to the hourly rollup in
    # this transaction; the RETURNING set is exactly what the detail insert stored.
    if inserted_ids:
        await upsert_rollup(
            session,
            aggregate_events(by_id[request_id].values for request_id in inserted_ids),
        )

    duplicates = set(by_id) - inserted_ids
    if duplicates:
        existing_rows = (
            (await session.execute(select(UsageEvent).where(UsageEvent.request_id.in_(duplicates))))
            .scalars()
            .all()
        )
        existing_by_id = {row.request_id: row for row in existing_rows}
        for request_id in duplicates:
            existing = existing_by_id.get(request_id)
            prepared = by_id[request_id]
            if existing is None or not _same_event(existing, prepared.values):
                # Nothing was inserted for it (ON CONFLICT DO NOTHING); the stored row wins.
                rejected[_CONFLICTS_STORED] += 1
                accepted -= 1

    aggregates: dict[tuple[str, ScopeType, uuid.UUID, datetime], list[int]] = {}
    for request_id in inserted_ids:
        values = by_id[request_id].values
        if values["kind"] is not TrafficKind.LLM:
            # Recorded, never aggregated: MCP and A2A requests have no budget or limit.
            continue
        _add_totals(aggregates, values, keys[values["key_id"]])  # type: ignore[index]
    if not aggregates:
        return accepted

    total_rows, previous_costs = await _upsert_totals(session, aggregates)
    policies = await _budget_policy(session, zone, keys, aggregates)
    hard_flipped = await _evaluate_budgets(
        session, gateway_id, zone, total_rows, aggregates, previous_costs, policies
    )
    # Orgs derive their spend from their teams, so only the orgs of the teams in this
    # batch are checked; a window that already crossed is skipped by the insert itself.
    team_ids = {values["team_id"] for values in (by_id[rid].values for rid in inserted_ids)}
    windows = {window for _, kind, _, window in aggregates if kind is ScopeType.TEAM}
    org_flipped = False
    for window in sorted(windows):
        org_flipped |= await enforce_org_budgets(
            session,
            gateway_id,
            zone,
            team_ids,
            window,  # type: ignore[arg-type]
        )
    if hard_flipped or org_flipped:
        await outbox.enqueue_recompile(session, "usage budget exceeded", zone)
    return accepted


async def ingest(
    session: AsyncSession,
    gateway_id: str,
    events: Sequence[usage_pb2.UsageEvent],
    *,
    zone: str | None = None,
    max_batch_events: int | None = None,
    retention_days: int | None = None,
    metrics: Metrics = DISCARD,
    skipped: Counter[str] | None = None,
) -> int:
    """Record a batch in the caller's transaction and return its accepted count.

    Validation is per event: an invalid event (bad fields, unknown or hierarchy-mismatched
    key, a request id reused for different content within the batch or against a stored
    event) is skipped and logged, and never costs the rest of the batch. A duplicate request
    id with an identical payload is accepted without re-counting. Only batch-level problems
    (an invalid reporting gateway id, batch size) reject the whole batch. `gateway_id` is
    the id Welcome assigned to the reporting stream, empty for events served before any
    handshake; they are attributed to no gateway row. Event timestamps, not receipt time,
    select the UTC month. `zone` is the authenticated zone token's zone; a key of another
    zone is rejected (`key_mismatch`) like a hierarchy mismatch.

    An event older than `retention_days` (default: `LUMEWARP_USAGE_RETENTION_DAYS`) is
    dropped and counted on `lumewarp_cp_usage_partitions_late_events_dropped_total`; event
    days outside the maintained partition window get a partition on demand. Every newly
    inserted event adds to `usage_rollup` in this transaction.

    If `skipped` is given, skipped events are added to it by bounded reason (`SKIP_REASONS`)
    for the caller to export once the transaction has committed.
    """
    zone = zone or get_settings().zone
    if retention_days is None:
        retention_days = get_settings().usage_retention_days
    if not isinstance(gateway_id, str) or (gateway_id and not valid_gateway_id(gateway_id)):
        raise InvalidUsageBatch("invalid gateway id: empty or 1..100 of [A-Za-z0-9._-]")
    maximum = (
        get_settings().max_usage_batch_events if max_batch_events is None else max_batch_events
    )
    if len(events) > maximum:
        raise InvalidUsageBatch("usage batch exceeds configured maximum")

    rejected: Counter[str] = Counter()
    by_id: dict[uuid.UUID, _PreparedEvent] = {}
    duplicates: Counter[uuid.UUID] = Counter()
    for event in events:
        try:
            prepared = _prepare_event(gateway_id, zone, event)
        except InvalidUsageBatch as exc:
            rejected[str(exc)] += 1
            continue
        previous = by_id.get(prepared.request_id)
        if previous is None:
            by_id[prepared.request_id] = prepared
        elif any(previous.values[k] != prepared.values[k] for k in _EVENT_FIELDS):
            # The first occurrence is kept; the conflicting copy is dropped.
            rejected[_REUSED_IN_BATCH] += 1
        else:
            duplicates[prepared.request_id] += 1

    mismatched, keys = await _validate_key_hierarchy(session, zone, list(by_id.values()))
    for request_id in mismatched:
        # Identical in-batch copies of a rejected event are rejected with it.
        rejected[_KEY_MISMATCH] += 1 + duplicates[request_id]
        del by_id[request_id]

    accepted = len(events) - rejected.total()
    try:
        if not by_id:
            return 0
        # The savepoint keeps a failed persist from leaving partial usage writes if the
        # caller catches the exception and continues its outer transaction.
        async with session.begin_nested():
            late = await _ensure_event_partitions(
                session, list(by_id.values()), retention_days, metrics
            )
            for request_id in late:
                # Identical in-batch copies of a dropped event are dropped with it.
                accepted -= 1 + duplicates[request_id]
                del by_id[request_id]
            if not by_id:
                return accepted
            await resolve_catalog_ids(
                session,
                [item.values for item in by_id.values() if item.values["kind"] is TrafficKind.LLM],
            )
            return await _persist_events(
                session,
                gateway_id,
                zone,
                by_id,
                keys,
                accepted,
                rejected,
            )
    finally:
        if skipped is not None:
            for message, n in rejected.items():
                skipped[_SKIP_REASON.get(message, "invalid_event")] += n
        if rejected:
            log.warning(
                "usage report from gateway %s: skipped %d of %d events: %s",
                gateway_id or "(unassigned)",
                rejected.total(),
                len(events),
                dict(rejected),
            )


async def _rollover_once(settings: Settings, session_factory: SessionFactory) -> None:
    async with session_factory() as session, session.begin():
        await outbox.enqueue_recompile(session, "monthly budget rollover")
        audit.record(
            session,
            actor_type=ActorType.SYSTEM,
            actor_id="budget-rollover",
            action="budget.monthly_rollover",
            resource_type="zone",
            resource_id="all",
            details={"window_start": month_window(datetime.now(UTC))[0].isoformat()},
        )


async def rollover_scheduler(settings: Settings, session_factory: SessionFactory) -> None:
    """Recompile at startup and each UTC month boundary, retrying transient DB failures."""
    while True:
        try:
            await _rollover_once(settings, session_factory)
            break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("monthly budget rollover failed; retrying")
            await asyncio.sleep(1)

    while True:
        boundary = month_window(datetime.now(UTC))[1]
        delay = max(0.0, (boundary - datetime.now(UTC)).total_seconds())
        await asyncio.sleep(delay)
        while True:
            try:
                await _rollover_once(settings, session_factory)
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("monthly budget rollover failed; retrying")
                await asyncio.sleep(1)
