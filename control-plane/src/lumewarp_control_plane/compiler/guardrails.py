"""Guardrail resolution for one zone, shared by the compiler and the write path.

A guardrail is global, but an attachment names one zone: a gateway only ever enforces its
own zone's bindings. The effective list of a request is

    org -> team -> key (the key's `EffectivePolicy.guardrail_ids`)
    followed by the called name's own list (`Model`/`Alias`/`Router.guardrail_ids`),

each level in guardrail-name order and deduplicated across levels. `cap_violation` is the
write-time bound (at most `MAX_PER_REQUEST` for every request in the zone); the compiler
never drops a binding.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane.models import (
    ApiKey,
    Guardrail,
    GuardrailAttachment,
    KeyLifecycle,
    Team,
)

# How many guardrails one request may run; the control plane refuses a binding that would
# take any request in the zone over this (the gateway is not asked to truncate).
MAX_PER_REQUEST = 4


@dataclass
class ZoneGuardrails:
    """One zone's attachments, resolved to the definitions they name.

    Every level is keyed by its scope id and already ordered by guardrail name, so a
    compiled list is deterministic for one source state.
    """

    policies: dict[uuid.UUID, Guardrail] = field(default_factory=dict)
    by_org: dict[uuid.UUID, tuple[Guardrail, ...]] = field(default_factory=dict)
    by_team: dict[uuid.UUID, tuple[Guardrail, ...]] = field(default_factory=dict)
    by_key: dict[uuid.UUID, tuple[Guardrail, ...]] = field(default_factory=dict)
    by_name: dict[uuid.UUID, tuple[Guardrail, ...]] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not self.policies


def _ordered(rows: list[Guardrail]) -> tuple[Guardrail, ...]:
    return tuple(sorted(rows, key=lambda g: (g.name, str(g.id))))


async def load(session: AsyncSession, zone: str) -> ZoneGuardrails:
    """Every attachment of `zone`, grouped by scope level, with its definition."""
    attachments = (
        await session.scalars(
            select(GuardrailAttachment)
            .where(GuardrailAttachment.zone == zone)
            .order_by(GuardrailAttachment.guardrail_id)
        )
    ).all()
    wanted = {row.guardrail_id for row in attachments}
    if not wanted:
        return ZoneGuardrails()
    definitions = {
        row.id: row
        for row in await session.scalars(select(Guardrail).where(Guardrail.id.in_(wanted)))
    }
    state = ZoneGuardrails(policies=definitions)
    levels: dict[str, dict[uuid.UUID, list[Guardrail]]] = {
        "org": {},
        "team": {},
        "key": {},
        "name": {},
    }
    for row in attachments:
        guardrail = definitions.get(row.guardrail_id)
        if guardrail is None:  # pragma: no cover - the FK keeps the definition
            continue
        for level, scope_id in (
            ("org", row.org_id),
            ("team", row.team_id),
            ("key", row.key_id),
            ("name", row.name_id),
        ):
            if scope_id is not None:
                levels[level].setdefault(scope_id, []).append(guardrail)
    for level, rows in levels.items():
        setattr(state, f"by_{level}", {key: _ordered(value) for key, value in rows.items()})
    return state


def _dedupe(rows: list[Guardrail]) -> list[str]:
    seen: set[uuid.UUID] = set()
    ids: list[str] = []
    for guardrail in rows:
        if guardrail.id in seen:
            continue
        seen.add(guardrail.id)
        ids.append(str(guardrail.id))
    return ids


def key_ids(
    state: ZoneGuardrails, *, org_id: uuid.UUID, team_id: uuid.UUID, key_id: uuid.UUID
) -> list[str]:
    """A key's list: org, then team, then key, each level by name, deduplicated."""
    return _dedupe(
        [
            *state.by_org.get(org_id, ()),
            *state.by_team.get(team_id, ()),
            *state.by_key.get(key_id, ()),
        ]
    )


def name_ids(state: ZoneGuardrails, name_id: uuid.UUID) -> list[str]:
    """A callable name's own list, in name order."""
    return _dedupe(list(state.by_name.get(name_id, ())))


async def _max_key_list(session: AsyncSession, zone: str) -> int:
    """The longest org + team + key list any key of `zone` runs or would run.

    Counted per live team, keys or not: a team with org and team bindings but no key yet
    still bounds the list its first key will get, and key creation runs no cap check.
    """
    by_org: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    by_team: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    by_key: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    rows = await session.execute(
        select(
            GuardrailAttachment.guardrail_id,
            GuardrailAttachment.org_id,
            GuardrailAttachment.team_id,
            GuardrailAttachment.key_id,
        ).where(GuardrailAttachment.zone == zone, GuardrailAttachment.name_id.is_(None))
    )
    for guardrail_id, org_id, team_id, key_id in rows:
        if org_id is not None:
            by_org[org_id].add(guardrail_id)
        elif team_id is not None:
            by_team[team_id].add(guardrail_id)
        elif key_id is not None:
            by_key[key_id].add(guardrail_id)
    if not (by_org or by_team or by_key):
        return 0
    keys_of_team: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    if by_key:
        key_rows = await session.execute(
            select(ApiKey.id, ApiKey.team_id).where(
                ApiKey.id.in_(list(by_key)),
                ApiKey.zone == zone,
                ApiKey.lifecycle != KeyLifecycle.REVOKED,
            )
        )
        for key_id, team_id in key_rows:
            keys_of_team[team_id].append(key_id)
    teams = await session.execute(select(Team.id, Team.org_id).where(Team.deleted_at.is_(None)))
    longest = 0
    for team_id, org_id in teams:
        base = by_org.get(org_id, set()) | by_team.get(team_id, set())
        longest = max(
            longest,
            len(base),
            *(len(base | by_key[key_id]) for key_id in keys_of_team.get(team_id, ())),
        )
    return longest


async def _max_name_list(session: AsyncSession, zone: str) -> int:
    """The longest list one attached name of `zone` carries."""
    per_name = (
        select(func.count(func.distinct(GuardrailAttachment.guardrail_id)).label("total"))
        .where(
            GuardrailAttachment.zone == zone,
            GuardrailAttachment.name_id.is_not(None),
        )
        .group_by(GuardrailAttachment.name_id)
        .subquery()
    )
    return int(await session.scalar(select(func.coalesce(func.max(per_name.c.total), 0))) or 0)


async def cap_violation(session: AsyncSession, zone: str) -> str | None:
    """Why the zone's attachments are over the per-request cap, or None.

    The bound is conservative: the longest key list plus the longest name list, because one
    request carries both. The caller runs it inside the writing transaction, after the
    insert, so a refused binding rolls back with it.
    """
    key_max = await _max_key_list(session, zone)
    name_max = await _max_name_list(session, zone)
    if key_max + name_max <= MAX_PER_REQUEST:
        return None
    return (
        f"at most {MAX_PER_REQUEST} guardrails may run on one request in zone {zone!r};"
        f" this binding would make some request run {key_max + name_max}"
        " (the longest key list plus the longest name list)"
    )
