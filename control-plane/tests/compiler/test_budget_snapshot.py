"""The gateway's local budget guard: `EffectivePolicy.budget_scopes` and the snapshot's
`budget_as_of_unix_ms` (P0-1, control-plane side).

The remaining amount is `max(budget - spent, 0)` of the current UTC month, one entry for
each level that sets a hard budget (org, team, then the key's owner), with the same scope
id as the rate limiter so all keys of one owner share one accumulator. The as-of value is
the compile's `now`, taken before the spend read, so a gateway charges only usage that
completes later. `budget_guard` is deliberately not a required capability: the fields are
additive, and requiring it would make every gateway built before the guard NACK every
version of a zone that has a budget.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from lumewarp_control_plane._proto.lumewarp.config.v1 import snapshot_pb2 as pb
from lumewarp_control_plane.compiler import compile_zone, diff, publish_pending
from lumewarp_control_plane.models import (
    ConfigVersion,
    ScopeType,
    UsageTotal,
    member_scope_id,
)
from tests import factories
from tests.compiler.helpers import (
    OCT,
    SCOPE,
    add_key,
    apply_delta,
    load_version,
    seed_scope,
    touch,
)

WINDOW = datetime(2026, 10, 1, tzinfo=UTC)
NOV1 = datetime(2026, 11, 1, tzinfo=UTC)


async def compile_(factory, zone: str = SCOPE, **kw):
    async with factory() as s:
        kw.setdefault("require_local_membership", True)
        return await compile_zone(s, zone, now=kw.pop("now", OCT), **kw)


def key_of(compiled, key) -> pb.ApiKey:
    return next(k for k in compiled.snapshot.api_keys if k.key_id == str(key.id))


def scopes(compiled, key) -> list[tuple[str, int, int]]:
    return [
        (s.id, s.remaining_nano_usd, s.window_end_unix_ms)
        for s in key_of(compiled, key).policy.budget_scopes
    ]


async def _set_spend(
    factory, level: ScopeType, entity_id, cost: int, zone: str = factories.DEFAULT_ZONE
) -> None:
    """Upsert one UTC month's spend (the ingest path writes these rows)."""
    async with factory() as s, s.begin():
        row = await s.get(UsageTotal, (zone, level, entity_id, WINDOW))
        if row is None:
            s.add(
                UsageTotal(
                    zone=zone,
                    scope_type=level,
                    scope_id=entity_id,
                    window_start=WINDOW,
                    cost_nano_usd=cost,
                )
            )
        else:
            row.cost_nano_usd = cost


# --------------------------------------------------------------------------- scopes


async def test_budget_scope_per_level(factory) -> None:
    await seed_scope(factory)
    async with factory() as s, s.begin():
        org = await factories.make_org(s, budget_nano_usd=1_000)
        team = await factories.make_team(s, org=org, budget_nano_usd=500)
        alice = await factories.make_user(s)
        await factories.make_member(s, team, alice, budget_nano_usd=100)
        bob = await factories.make_user(s)
        await factories.make_member(s, team, bob)
        sa = await factories.make_service_account(s, team, budget_nano_usd=200)
        k_alice = await add_key(s, team, alice, name="alice")
        k_alice2 = await add_key(s, team, alice, name="alice2")
        k_bob = await add_key(s, team, bob, name="bob")
        k_sa = await add_key(s, team, sa, name="sa")
    # The org's spend is derived from its teams: one team row feeds both levels.
    await _set_spend(factory, ScopeType.TEAM, team.id, 400)
    await _set_spend(factory, ScopeType.MEMBER, member_scope_id(team.id, alice.id), 30)
    await _set_spend(factory, ScopeType.SERVICE_ACCOUNT, sa.id, 250)  # over its budget

    compiled = await compile_(factory)
    end = int(NOV1.timestamp() * 1000)
    org_scope = (f"org:{org.id}", 600, end)
    team_scope = (f"team:{team.id}", 100, end)
    alice_scope = (f"member:{member_scope_id(team.id, alice.id)}", 70, end)
    sa_scope = (f"sa:{sa.id}", 0, end)  # clamped at zero

    assert scopes(compiled, k_alice) == [org_scope, team_scope, alice_scope]
    # Keys of one member share the member's accumulator (the same scope id).
    assert scopes(compiled, k_alice2) == scopes(compiled, k_alice)
    assert scopes(compiled, k_bob) == [org_scope, team_scope]
    assert scopes(compiled, k_sa) == [org_scope, team_scope, sa_scope]
    assert "key:" not in str([scopes(compiled, k) for k in (k_alice, k_bob, k_sa)])
    assert compiled.snapshot.budget_as_of_unix_ms == int(OCT.timestamp() * 1000)
    # The diagnostic window on an exceeded key is unchanged by the guard.
    sa_key = key_of(compiled, k_sa)
    assert sa_key.status == pb.KEY_STATUS_BUDGET_EXCEEDED
    assert sa_key.policy.budget_window_end_unix_ms == end


async def test_no_budget_emits_no_scopes(factory) -> None:
    await seed_scope(factory)
    async with factory() as s, s.begin():
        team = await factories.make_team(s)
        user = await factories.make_user(s)
        await factories.make_member(s, team, user)
        key = await add_key(s, team, user)
    compiled = await compile_(factory)
    assert scopes(compiled, key) == []
    assert compiled.snapshot.budget_as_of_unix_ms == 0


async def test_zone_budgets_are_resolved_independently(factory) -> None:
    await seed_scope(factory)
    await seed_scope(factory, "other")
    async with factory() as s, s.begin():
        # The budget exists only in the default zone; the team is global.
        team = await factories.make_team(s, budget_nano_usd=100)
        user = await factories.make_user(s)
        await factories.make_member(s, team, user)
        here = await add_key(s, team, user, name="here")
        there = await add_key(s, team, user, name="there", zone="other")
    await _set_spend(factory, ScopeType.TEAM, team.id, 30)

    default = await compile_(factory)
    assert scopes(default, here) == [(f"team:{team.id}", 70, int(NOV1.timestamp() * 1000))]
    assert default.snapshot.budget_as_of_unix_ms == int(OCT.timestamp() * 1000)

    other = await compile_(factory, zone="other")
    assert scopes(other, there) == []
    assert other.snapshot.budget_as_of_unix_ms == 0


async def test_budget_guard_is_not_a_required_capability(factory) -> None:
    await seed_scope(factory)
    async with factory() as s, s.begin():
        team = await factories.make_team(s, budget_nano_usd=5)
        user = await factories.make_user(s)
        await factories.make_member(s, team, user)
        await add_key(s, team, user)
    compiled = await compile_(factory)
    assert any(k.policy.budget_scopes for k in compiled.snapshot.api_keys)
    # Additive fields: an earlier gateway ignores them and keeps the control plane's
    # BUDGET_EXCEEDED status. Requiring the capability would NACK every version instead.
    assert "budget_guard" not in compiled.snapshot.required_capabilities


# --------------------------------------------------------------------------- deltas


async def test_budget_change_delta_roundtrip(factory) -> None:
    await seed_scope(factory)
    async with factory() as s, s.begin():
        team = await factories.make_team(s, budget_nano_usd=1_000)
        alice = await factories.make_user(s)
        await factories.make_member(s, team, alice, budget_nano_usd=100)
        bob = await factories.make_user(s)
        await factories.make_member(s, team, bob, budget_nano_usd=100)
        k_a1 = await add_key(s, team, alice, name="a1")
        k_a2 = await add_key(s, team, alice, name="a2")
        k_b = await add_key(s, team, bob, name="b")

    async def publish(now):
        return await publish_pending(factory, SCOPE, now=now, require_local_membership=True)

    await touch(factory)
    assert await publish(OCT) == 1
    v1 = await load_version(factory, 1)
    assert v1.budget_as_of_unix_ms == int(OCT.timestamp() * 1000)

    # One owner's spend changes only that owner's keys.
    await _set_spend(factory, ScopeType.MEMBER, member_scope_id(team.id, alice.id), 40)
    await touch(factory)
    assert await publish(OCT + timedelta(minutes=1)) == 2
    v2 = await load_version(factory, 2)
    assert v2.budget_as_of_unix_ms == int((OCT + timedelta(minutes=1)).timestamp() * 1000)
    d12 = diff(v1, v2)
    assert {k.key_id for k in d12.upsert_api_keys} == {str(k_a1.id), str(k_a2.id)}
    assert apply_delta(v1, d12) == v2

    # A team-level spend change touches every key in the team: a budget flip is a
    # whole-team upsert, like any other team-wide effective-policy change.
    await _set_spend(factory, ScopeType.TEAM, team.id, 40)
    await touch(factory)
    assert await publish(OCT + timedelta(minutes=2)) == 3
    v3 = await load_version(factory, 3)
    assert v3.budget_as_of_unix_ms == int((OCT + timedelta(minutes=2)).timestamp() * 1000)
    d23 = diff(v2, v3)
    assert {k.key_id for k in d23.upsert_api_keys} == {str(k_a1.id), str(k_a2.id), str(k_b.id)}
    assert apply_delta(v2, d23) == v3
    # An unchanged snapshot is not republished just because the spend read moved on.
    await touch(factory)
    assert await publish(OCT + timedelta(hours=1)) is None
    async with factory() as s:
        assert await s.scalar(select(func.count()).select_from(ConfigVersion)) == 3
