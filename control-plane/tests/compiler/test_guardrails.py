"""Guardrails in the compiled snapshot: order, dedupe, zone filtering and capabilities."""

from __future__ import annotations

from sqlalchemy import delete

from lumewarp_control_plane._proto.lumewarp.config.v1 import snapshot_pb2 as pb
from lumewarp_control_plane.compiler import compile_zone
from lumewarp_control_plane.compiler.delta import diff
from lumewarp_control_plane.compiler.guardrails import MAX_PER_REQUEST, cap_violation
from lumewarp_control_plane.models import (
    Guardrail,
    GuardrailAttachment,
    GuardrailMode,
    GuardrailOnError,
)
from tests import factories
from tests.compiler.helpers import SCOPE, add_hierarchy, add_key, apply_delta, seed_scope


async def _guardrail(session, name: str, **kw) -> Guardrail:
    kw.setdefault("params", {"action": "redact"})
    row = Guardrail(name=name, plugin="pii_redact", **kw)
    session.add(row)
    await session.flush()
    return row


async def _snapshot(factory) -> pb.Snapshot:
    async with factory() as session:
        return (await compile_zone(session, SCOPE, require_local_membership=True)).snapshot


async def test_key_and_name_lists_are_ordered_and_deduplicated(factory) -> None:
    await seed_scope(factory)
    await seed_scope(factory, "other")
    async with factory() as session, session.begin():
        team, user = await add_hierarchy(session)
        key = await add_key(session, team, user)
        upstream = await factories.make_upstream(session, "vllm", zone=SCOPE)
        model = await factories.make_model(session, "model-a", upstream, zone=SCOPE)
        alias = await factories.make_alias(session, "alias-a", model)
        router = await factories.make_router(session, "router-a", [model], strategy="weighted")
        org_b = await _guardrail(session, "b-org")
        org_a = await _guardrail(session, "a-org")
        team_g = await _guardrail(session, "c-team")
        key_g = await _guardrail(session, "d-key")
        model_g = await _guardrail(session, "e-model")
        alias_g = await _guardrail(session, "f-alias")
        router_g = await _guardrail(session, "g-router")
        await _guardrail(session, "z-unused")
        elsewhere = await _guardrail(session, "y-other-zone")
        session.add_all(
            [
                GuardrailAttachment(guardrail_id=org_b.id, zone=SCOPE, org_id=team.org_id),
                GuardrailAttachment(guardrail_id=org_a.id, zone=SCOPE, org_id=team.org_id),
                GuardrailAttachment(guardrail_id=team_g.id, zone=SCOPE, team_id=team.id),
                GuardrailAttachment(guardrail_id=key_g.id, zone=SCOPE, key_id=key.id),
                # The same definition at two scopes appears once, at the higher scope.
                GuardrailAttachment(guardrail_id=org_a.id, zone=SCOPE, key_id=key.id),
                GuardrailAttachment(guardrail_id=model_g.id, zone=SCOPE, name_id=model.id),
                GuardrailAttachment(guardrail_id=alias_g.id, zone=SCOPE, name_id=alias.id),
                GuardrailAttachment(guardrail_id=router_g.id, zone=SCOPE, name_id=router.id),
                GuardrailAttachment(guardrail_id=elsewhere.id, zone="other", org_id=team.org_id),
            ]
        )

    snapshot = await _snapshot(factory)
    # Only the definitions referenced in this zone, in id order (the delta key).
    assert sorted(row.name for row in snapshot.guardrails) == [
        "a-org",
        "b-org",
        "c-team",
        "d-key",
        "e-model",
        "f-alias",
        "g-router",
    ]
    assert [row.id for row in snapshot.guardrails] == sorted(row.id for row in snapshot.guardrails)
    key_row = next(row for row in snapshot.api_keys if row.key_id == str(key.id))
    assert list(key_row.policy.guardrail_ids) == [
        str(org_a.id),
        str(org_b.id),
        str(team_g.id),
        str(key_g.id),
    ]
    # A name carries its own bindings only; an alias does not inherit its target's.
    model_row = next(row for row in snapshot.models if row.name == "model-a")
    assert list(model_row.guardrail_ids) == [str(model_g.id)]
    alias_row = next(row for row in snapshot.aliases if row.name == "alias-a")
    assert list(alias_row.guardrail_ids) == [str(alias_g.id)]
    router_row = next(row for row in snapshot.routers if row.name == "router-a")
    assert list(router_row.guardrail_ids) == [str(router_g.id)]
    assert "guardrail" in snapshot.required_capabilities
    assert "llm_middleware:pii_redact" in snapshot.required_capabilities


async def test_policy_fields_map_to_the_wire(factory) -> None:
    await seed_scope(factory)
    async with factory() as session, session.begin():
        team, user = await add_hierarchy(session)
        key = await add_key(session, team, user)
        guardrail = await _guardrail(
            session,
            "fields",
            mode=GuardrailMode.MONITOR,
            on_error=GuardrailOnError.FAIL_OPEN,
            max_body_bytes=1024,
            timeout_ms=250,
            params={"action": "deny"},
        )
        session.add(GuardrailAttachment(guardrail_id=guardrail.id, zone=SCOPE, key_id=key.id))

    snapshot = await _snapshot(factory)
    wire = snapshot.guardrails[0]
    assert wire.id == str(guardrail.id)
    assert wire.mode == pb.GUARDRAIL_MODE_MONITOR
    assert wire.on_error == pb.GUARDRAIL_ON_ERROR_FAIL_OPEN
    assert wire.max_body_bytes == 1024
    assert wire.plugin.plugin == "pii_redact"
    assert wire.plugin.params_json == '{"action":"deny"}'
    assert wire.plugin.timeout_ms == 250


async def test_cap_counts_the_longest_key_list_plus_the_longest_name_list(factory) -> None:
    await seed_scope(factory)
    async with factory() as session, session.begin():
        team, user = await add_hierarchy(session)
        key = await add_key(session, team, user)
        upstream = await factories.make_upstream(session, "vllm", zone=SCOPE)
        model = await factories.make_model(session, "model-cap", upstream, zone=SCOPE)
        guardrails = [await _guardrail(session, f"cap-{index}") for index in range(MAX_PER_REQUEST)]
        for guardrail in guardrails:
            session.add(GuardrailAttachment(guardrail_id=guardrail.id, zone=SCOPE, key_id=key.id))
        await session.flush()
        assert await cap_violation(session, SCOPE) is None

        fifth = await _guardrail(session, "cap-fifth")
        session.add(GuardrailAttachment(guardrail_id=fifth.id, zone=SCOPE, key_id=key.id))
        await session.flush()
        problem = await cap_violation(session, SCOPE)
        assert problem is not None
        assert "at most 4" in problem

        await session.execute(
            delete(GuardrailAttachment).where(GuardrailAttachment.guardrail_id == fifth.id)
        )
        await session.flush()
        assert await cap_violation(session, SCOPE) is None

        # One name binding plus the full key list is one too many.
        session.add(GuardrailAttachment(guardrail_id=fifth.id, zone=SCOPE, name_id=model.id))
        await session.flush()
        assert await cap_violation(session, SCOPE) is not None

    # The compiler never drops a binding, even one written past the cap by another path.
    snapshot = await _snapshot(factory)
    key_row = next(row for row in snapshot.api_keys if row.key_id == str(key.id))
    assert len(key_row.policy.guardrail_ids) == MAX_PER_REQUEST
    model_row = next(row for row in snapshot.models if row.name == "model-cap")
    assert len(model_row.guardrail_ids) == 1


async def test_another_zones_binding_does_not_reach_the_snapshot(factory) -> None:
    await seed_scope(factory)
    await seed_scope(factory, "other")
    async with factory() as session, session.begin():
        team, user = await add_hierarchy(session)
        key = await add_key(session, team, user)
        guardrail = await _guardrail(session, "archived-zone")
        session.add(
            GuardrailAttachment(guardrail_id=guardrail.id, zone="other", org_id=team.org_id)
        )

    snapshot = await _snapshot(factory)
    assert list(snapshot.guardrails) == []
    assert "guardrail" not in snapshot.required_capabilities
    key_row = next(row for row in snapshot.api_keys if row.key_id == str(key.id))
    assert list(key_row.policy.guardrail_ids) == []


def test_delta_carries_guardrail_changes() -> None:
    old = pb.Snapshot(version=1, zone="default")
    old.guardrails.add(id="a", name="one", mode=pb.GUARDRAIL_MODE_ENFORCE)
    old.guardrails.add(id="b", name="two", mode=pb.GUARDRAIL_MODE_ENFORCE)
    new = pb.Snapshot(version=2, zone="default")
    new.guardrails.add(id="a", name="renamed", mode=pb.GUARDRAIL_MODE_MONITOR)
    new.guardrails.add(id="c", name="three", mode=pb.GUARDRAIL_MODE_ENFORCE)

    delta = diff(old, new)
    assert [g.id for g in delta.upsert_guardrails] == ["a", "c"]
    assert list(delta.remove_guardrails) == ["b"]
    assert apply_delta(old, delta) == new


async def test_a_definition_no_emitted_key_or_name_runs_is_left_out(factory) -> None:
    """Bound only to a team without keys: nothing runs it, so its plugin is not required."""
    await seed_scope(factory)
    async with factory() as session, session.begin():
        team, _ = await add_hierarchy(session)
        idle = await _guardrail(session, "idle-team")
        session.add(GuardrailAttachment(guardrail_id=idle.id, zone=SCOPE, team_id=team.id))
    snapshot = await _snapshot(factory)
    assert list(snapshot.guardrails) == []
    assert "guardrail" not in snapshot.required_capabilities
    assert not any(c.startswith("llm_middleware:") for c in snapshot.required_capabilities)
