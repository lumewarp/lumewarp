"""Guardrails: request-path checks and the bindings that make them apply.

A guardrail is a WASM `llm-middleware` plugin (settings, mode, failure behaviour) and a
`guardrail_attachments` row binds it to one scope in one zone: an org, a team, a key or a
catalog name. The compiler (`compiler/guardrails.py`) resolves a key's org -> team -> key
list and each emitted name's own list; a request runs both, at most four entries.

Writing a guardrail needs `ROUTING_MANAGE`; binding one needs the role of its scope: an org
binding `ORG_GUARDRAILS_SET` (the org's admins), a team binding `TEAM_QUOTA_SET` (org admin
and above — a team admin binds keys instead), a key binding `TEAM_MEMBERS_MANAGE` (or
`SERVICE_ACCOUNT_MANAGE` for a service account's key), and a catalog-name binding
`ROUTING_MANAGE`. Reading a scope's
bindings follows the same scope as reading that scope, so a member sees which guardrails
their own keys run. Every binding is checked against the per-request cap of four when it is
written: `compiler.guardrails.cap_violation` answers 409 `guardrail_limit`.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane import audit
from lumewarp_control_plane.api.common import (
    LimitDep,
    SessionDep,
    SettingsDep,
    default_zone,
    enqueue_recompile,
    ensure_key_read,
    get_team_or_404,
    lock_hierarchy,
    mutation,
    uuid_page,
    validation_error,
)
from lumewarp_control_plane.api.schemas import (
    GuardrailAttachmentCreate,
    GuardrailAttachmentOut,
    GuardrailCreate,
    GuardrailOut,
    GuardrailUpdate,
    Page,
    PluginRefOut,
)
from lumewarp_control_plane.authz import Action, Authz
from lumewarp_control_plane.compiler import guardrails as guardrail_resolution
from lumewarp_control_plane.compiler.guardrails import MAX_PER_REQUEST
from lumewarp_control_plane.compiler.plugins import PluginRejected, validate_plugin_params
from lumewarp_control_plane.errors import ApiError, not_found
from lumewarp_control_plane.models import (
    ApiKey,
    CatalogName,
    Guardrail,
    GuardrailAttachment,
    KeyOwnerKind,
    Org,
    PluginKind,
    Team,
    Zone,
)
from lumewarp_control_plane.security import Principal
from lumewarp_control_plane.settings import Settings

router = APIRouter(tags=["guardrails"])

_SCOPES = ("org_id", "team_id", "key_id", "name_id")


# --------------------------------------------------------------------------- helpers


def _guardrail_out(row: Guardrail, attachments: int) -> GuardrailOut:
    return GuardrailOut(
        id=row.id,
        name=row.name,
        mode=row.mode,
        plugin=PluginRefOut(plugin=row.plugin, params=row.params or {}, timeout_ms=row.timeout_ms),
        on_error=row.on_error,
        max_body_bytes=row.max_body_bytes,
        attachments=attachments,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _outs(session: AsyncSession, rows: list[Guardrail]) -> list[GuardrailOut]:
    counts: dict[uuid.UUID, int] = {}
    if rows:
        counts = dict(
            (
                await session.execute(
                    select(GuardrailAttachment.guardrail_id, func.count())
                    .where(GuardrailAttachment.guardrail_id.in_([row.id for row in rows]))
                    .group_by(GuardrailAttachment.guardrail_id)
                )
            ).all()
        )
    return [_guardrail_out(row, counts.get(row.id, 0)) for row in rows]


async def _guardrail_or_404(session: AsyncSession, guardrail_id: uuid.UUID) -> Guardrail:
    row = await session.get(Guardrail, guardrail_id)
    if row is None:
        raise not_found("guardrail not found")
    return row


async def _zone_or_404(session: AsyncSession, zone: str) -> str:
    row = await session.get(Zone, zone)
    if row is None or row.archived_at is not None:
        raise not_found("zone not found")
    return zone


async def _validate_plugin(
    session: AsyncSession,
    plugin: str,
    params: dict[str, Any],
    *,
    zones: set[str],
    force: bool,
) -> list[str]:
    """422 unless every zone's gateways can serve the plugin; returns forced-past gateways."""
    missing: set[str] = set()
    try:
        for zone in sorted(zones):
            missing.update(
                await validate_plugin_params(
                    session,
                    PluginKind.LLM_MIDDLEWARE,
                    plugin,
                    params,
                    force=force,
                    zone=zone,
                )
            )
    except PluginRejected as exc:
        raise validation_error(exc.field, exc.message) from exc
    return sorted(missing)


async def _plugin_zones(
    session: AsyncSession, settings: Settings, guardrail_id: uuid.UUID | None
) -> set[str]:
    """Where a definition is checked: every zone it is attached in, else the default zone."""
    zones: set[str] = set()
    if guardrail_id is not None:
        zones = set(
            await session.scalars(
                select(GuardrailAttachment.zone).where(
                    GuardrailAttachment.guardrail_id == guardrail_id
                )
            )
        )
    return zones or {default_zone(settings)}


def _audit_forced(
    session: AsyncSession,
    *,
    row: Guardrail,
    missing: list[str],
    principal: Principal,
) -> None:
    if not missing:
        return
    audit.record(
        session,
        action="guardrail.force_save",
        resource_type="guardrail",
        resource_id=row.id,
        principal=principal,
        details={"name": row.name, "plugin": row.plugin, "missing_gateways": missing},
    )


# --------------------------------------------------------------------------- definitions


@router.get("/guardrails", response_model=Page[GuardrailOut], operation_id="listGuardrails")
async def list_guardrails(
    authz: Authz,
    session: SessionDep,
    limit: LimitDep = 50,
    cursor: str | None = None,
) -> Page[GuardrailOut]:
    """Every guardrail definition. Readable by any signed-in caller, like the catalog names,
    so a team admin can pick one for a key binding; the definitions carry no secret.
    """
    await authz.require(Action.CATALOG_READ)
    stmt = select(Guardrail).order_by(Guardrail.id)
    rows, next_cursor = await uuid_page(session, stmt, Guardrail.id, limit, cursor)
    return Page[GuardrailOut](items=await _outs(session, rows), next_cursor=next_cursor)


@router.post(
    "/guardrails",
    response_model=GuardrailOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createGuardrail",
)
async def create_guardrail(
    body: GuardrailCreate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> GuardrailOut:
    """Create a guardrail: a WASM `llm-middleware` plugin plus how a deny, a rewrite and a
    failed call behave. Requires an installation admin. The name is unique among guardrails
    (409) and is its own namespace, not a callable name. `plugin` and `params` are validated
    against the schema every gateway of the zones it may serve reported; `force` saves past a
    gateway that lacks the plugin (they NACK the version that uses it).
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        if await session.scalar(select(Guardrail.id).where(Guardrail.name == body.name)):
            raise ApiError(409, "conflict", f"a guardrail named {body.name!r} already exists")
        missing = await _validate_plugin(
            session,
            body.plugin,
            body.params,
            zones=await _plugin_zones(session, settings, None),
            force=body.force,
        )
        row = Guardrail(
            name=body.name,
            mode=body.mode,
            plugin=body.plugin,
            params=body.params,
            timeout_ms=body.timeout_ms,
            on_error=body.on_error,
            max_body_bytes=body.max_body_bytes,
        )
        session.add(row)
        await session.flush()
        audit.record(
            session,
            action="guardrail.create",
            resource_type="guardrail",
            resource_id=row.id,
            principal=authz.principal,
            details={
                "name": row.name,
                "mode": row.mode.value,
                "plugin": row.plugin,
                "on_error": row.on_error.value,
                "max_body_bytes": row.max_body_bytes,
                "timeout_ms": row.timeout_ms,
            },
        )
        _audit_forced(
            session,
            row=row,
            missing=missing,
            principal=authz.principal,
        )
        await enqueue_recompile(session, settings, "api.guardrail.create")
    return (await _outs(session, [row]))[0]


@router.get("/guardrails/{guardrail_id}", response_model=GuardrailOut, operation_id="getGuardrail")
async def get_guardrail(guardrail_id: uuid.UUID, authz: Authz, session: SessionDep) -> GuardrailOut:
    """Readable by any signed-in caller."""
    await authz.require(Action.CATALOG_READ)
    row = await _guardrail_or_404(session, guardrail_id)
    return (await _outs(session, [row]))[0]


@router.patch(
    "/guardrails/{guardrail_id}", response_model=GuardrailOut, operation_id="updateGuardrail"
)
async def update_guardrail(
    guardrail_id: uuid.UUID,
    body: GuardrailUpdate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> GuardrailOut:
    """Rename, re-point or re-tune a guardrail. Requires an installation admin. A changed
    `plugin` or `params` is validated again for every zone the guardrail is attached in. Every
    binding keeps pointing at it; the next compile carries the new settings.
    """
    await authz.require(Action.ROUTING_MANAGE)
    for field in ("name", "mode", "plugin", "params", "timeout_ms", "on_error", "max_body_bytes"):
        if field in body.model_fields_set and getattr(body, field) is None:
            raise validation_error(field, "cannot be null")
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Guardrail, guardrail_id, with_for_update=True)
        if row is None:
            raise not_found("guardrail not found")
        if body.name is not None and body.name != row.name:
            clash = await session.scalar(
                select(Guardrail.id).where(Guardrail.name == body.name, Guardrail.id != row.id)
            )
            if clash is not None:
                raise ApiError(409, "conflict", f"a guardrail named {body.name!r} already exists")
            row.name = body.name
        missing: list[str] = []
        if "plugin" in body.model_fields_set or "params" in body.model_fields_set:
            plugin = body.plugin if body.plugin is not None else row.plugin
            params = body.params if body.params is not None else row.params
            missing = await _validate_plugin(
                session,
                plugin,
                params,
                zones=await _plugin_zones(session, settings, row.id),
                force=body.force,
            )
            row.plugin = plugin
            row.params = params
        if body.mode is not None:
            row.mode = body.mode
        if body.timeout_ms is not None:
            row.timeout_ms = body.timeout_ms
        if body.on_error is not None:
            row.on_error = body.on_error
        if body.max_body_bytes is not None:
            row.max_body_bytes = body.max_body_bytes
        row.updated_at = func.now()
        await session.flush()
        await session.refresh(row)
        changes = body.model_dump(exclude_unset=True, mode="json")
        changes.pop("params", None)
        changes.pop("force", None)
        audit.record(
            session,
            action="guardrail.update",
            resource_type="guardrail",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name, "changes": changes},
        )
        _audit_forced(
            session,
            row=row,
            missing=missing,
            principal=authz.principal,
        )
        await enqueue_recompile(session, settings, "api.guardrail.update")
    return (await _outs(session, [row]))[0]


@router.delete(
    "/guardrails/{guardrail_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    operation_id="deleteGuardrail",
)
async def delete_guardrail(
    guardrail_id: uuid.UUID,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Requires an installation admin. Every binding is removed with it (each one audited),
    so the affected requests stop running it at the next compile.
    """
    await authz.require(Action.ROUTING_MANAGE)
    async with mutation(session):
        await lock_hierarchy(session)
        row = await session.get(Guardrail, guardrail_id, with_for_update=True)
        if row is None:
            raise not_found("guardrail not found")
        removed = await _audit_attachments(
            session,
            [(row, await _attachments_of(session, row.id))],
            detach=True,
            cascade=True,
            principal=authz.principal,
        )
        audit.record(
            session,
            action="guardrail.delete",
            resource_type="guardrail",
            resource_id=row.id,
            principal=authz.principal,
            details={"name": row.name, "attachments_removed": removed},
        )
        await session.delete(row)
        await session.flush()
        await enqueue_recompile(session, settings, "api.guardrail.delete")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- attachments


async def _attachments_of(
    session: AsyncSession, guardrail_id: uuid.UUID
) -> list[GuardrailAttachment]:
    return list(
        await session.scalars(
            select(GuardrailAttachment)
            .where(GuardrailAttachment.guardrail_id == guardrail_id)
            .order_by(GuardrailAttachment.id)
        )
    )


def _attachment_out(row: GuardrailAttachment) -> GuardrailAttachmentOut:
    return GuardrailAttachmentOut.model_validate(row)


def _scope_values(row: GuardrailAttachment) -> dict[str, Any]:
    return {
        "zone": row.zone,
        "org_id": row.org_id,
        "team_id": row.team_id,
        "key_id": row.key_id,
        "name_id": row.name_id,
    }


def _audit_attachment(
    session: AsyncSession,
    *,
    detach: bool,
    guardrail: Guardrail,
    attachment: GuardrailAttachment,
    principal: Principal,
    cascade: bool = False,
) -> None:
    audit.record(
        session,
        action="guardrail.detach" if detach else "guardrail.attach",
        resource_type="guardrail",
        resource_id=guardrail.id,
        principal=principal,
        details={
            "name": guardrail.name,
            "guardrail_id": guardrail.id,
            **_scope_values(attachment),
            "cascade": cascade,
        },
    )


async def _audit_attachments(
    session: AsyncSession,
    groups: list[tuple[Guardrail, list[GuardrailAttachment]]],
    *,
    detach: bool,
    cascade: bool,
    principal: Principal,
) -> int:
    count = 0
    for guardrail, attachments in groups:
        for attachment in attachments:
            count += 1
            _audit_attachment(
                session,
                detach=detach,
                guardrail=guardrail,
                attachment=attachment,
                principal=principal,
                cascade=cascade,
            )
    return count


async def guardrail_names_by_key(
    session: AsyncSession,
    keys: Sequence[ApiKey],
    org_of: Mapping[uuid.UUID, uuid.UUID] | None = None,
) -> dict[uuid.UUID, list[str]]:
    """The guardrail names each key runs, ordered org -> team -> key and deduplicated.

    Used by the key reads (`KeyOut.guardrails`) so a member sees which guardrails their own
    keys run without an installation-admin endpoint. Catalog-name bindings are not part of a
    key's list (they apply to the called name) and are not shown here. Two queries whatever
    the page size; one when the caller passes `org_of` (team id -> org id) for every key.
    """
    if not keys:
        return {}
    if org_of is None or any(key.team_id not in org_of for key in keys):
        org_of = dict(
            (
                await session.execute(
                    select(Team.id, Team.org_id).where(Team.id.in_({key.team_id for key in keys}))
                )
            ).all()
        )
    levels: dict[str, dict[Any, list[tuple[str, uuid.UUID]]]] = {
        "org": defaultdict(list),
        "team": defaultdict(list),
        "key": defaultdict(list),
    }
    rows = await session.execute(
        select(
            GuardrailAttachment.zone,
            GuardrailAttachment.org_id,
            GuardrailAttachment.team_id,
            GuardrailAttachment.key_id,
            Guardrail.id,
            Guardrail.name,
        )
        .join(Guardrail, Guardrail.id == GuardrailAttachment.guardrail_id)
        .where(GuardrailAttachment.zone.in_({key.zone for key in keys}))
    )
    for zone, org_id, team_id, key_id, guardrail_id, name in rows:
        if org_id is not None:
            levels["org"][(zone, org_id)].append((name, guardrail_id))
        if team_id is not None:
            levels["team"][(zone, team_id)].append((name, guardrail_id))
        if key_id is not None:
            levels["key"][(zone, key_id)].append((name, guardrail_id))
    for by_scope in levels.values():
        for scope_rows in by_scope.values():
            scope_rows.sort(key=lambda item: (item[0], str(item[1])))
    result: dict[uuid.UUID, list[str]] = {}
    for key in keys:
        seen: set[uuid.UUID] = set()
        names: list[str] = []
        org_id = org_of.get(key.team_id)
        for level, scope in (
            ("org", (key.zone, org_id) if org_id is not None else None),
            ("team", (key.zone, key.team_id)),
            ("key", (key.zone, key.id)),
        ):
            if scope is None:
                continue
            for name, guardrail_id in levels[level].get(scope, ()):
                if guardrail_id in seen:
                    continue
                seen.add(guardrail_id)
                names.append(name)
        result[key.id] = names
    return result


async def _require_scope(
    authz: Authz,
    session: AsyncSession,
    *,
    zone: str,
    scope: str,
    scope_id: uuid.UUID,
    write: bool,
) -> None:
    """The role the scope needs; 404 before 403, as elsewhere in the API."""
    if scope == "org_id":
        org = await session.get(Org, scope_id)
        # An org admin reads and binds the org-level guardrails that run on its teams'
        # keys; anyone else does not learn that the org exists.
        if org is None or not await authz.is_org_admin(org.id):
            raise not_found("org not found")
        if org.deleted_at is not None:
            raise not_found("org not found")
        if write:
            await authz.require(Action.ORG_GUARDRAILS_SET, org_id=org.id)
        return
    if scope == "team_id":
        await get_team_or_404(session, authz, scope_id)
        if write:
            await authz.require(Action.TEAM_QUOTA_SET, scope_id)
        else:
            await authz.require(Action.TEAM_READ, scope_id)
        return
    if scope == "key_id":
        key = await session.get(ApiKey, scope_id)
        if key is None:
            raise not_found("key not found")
        if key.zone != zone:
            raise validation_error("key_id", f"the key does not belong to zone {zone!r}")
        await ensure_key_read(authz, key)
        if not write:
            return
        action = (
            Action.SERVICE_ACCOUNT_MANAGE
            if key.owner_kind is KeyOwnerKind.SERVICE_ACCOUNT
            else Action.TEAM_MEMBERS_MANAGE
        )
        await authz.require(action, key.team_id)
        return
    # name_id
    await authz.require(Action.ROUTING_MANAGE)


@router.get(
    "/guardrails/{guardrail_id}/attachments",
    response_model=Page[GuardrailAttachmentOut],
    operation_id="listGuardrailAttachments",
)
async def list_guardrail_attachments(
    guardrail_id: uuid.UUID,
    authz: Authz,
    session: SessionDep,
    zone: Annotated[
        str | None, Query(description="Only bindings in this zone; omitted lists every zone.")
    ] = None,
    limit: LimitDep = 50,
    cursor: str | None = None,
) -> Page[GuardrailAttachmentOut]:
    """Every scope this guardrail is bound to. Requires an installation admin: the rows name
    keys and names of every team. A scope's own view is `GET /guardrail-attachments`.
    """
    await authz.require(Action.ROUTING_MANAGE)
    await _guardrail_or_404(session, guardrail_id)
    stmt = select(GuardrailAttachment).where(GuardrailAttachment.guardrail_id == guardrail_id)
    if zone is not None:
        stmt = stmt.where(GuardrailAttachment.zone == zone)
    rows, next_cursor = await uuid_page(
        session, stmt.order_by(GuardrailAttachment.id), GuardrailAttachment.id, limit, cursor
    )
    return Page[GuardrailAttachmentOut](
        items=[_attachment_out(row) for row in rows], next_cursor=next_cursor
    )


@router.post(
    "/guardrails/{guardrail_id}/attachments",
    response_model=GuardrailAttachmentOut,
    status_code=status.HTTP_201_CREATED,
    operation_id="createGuardrailAttachment",
)
async def create_guardrail_attachment(
    guardrail_id: uuid.UUID,
    body: GuardrailAttachmentCreate,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> GuardrailAttachmentOut:
    """Bind the guardrail to one org, team, key or catalog name in one zone.

    The role depends on the scope: an org binding needs an admin of that org
    (`org.guardrails.set`), a team binding an org admin (`team.quota.set`), a key binding
    the team's admin (a service account's key its `SERVICE_ACCOUNT_MANAGE` holder), and a
    catalog-name binding an installation admin.
    The key must belong to the zone; the name must be a current model, alias or router. A
    binding that would take any request in the zone over four guardrails is refused with 409
    `guardrail_limit`; it is saved only if `GET /guardrail-attachments` then shows it.
    """
    await authz.require(Action.CATALOG_READ)
    zone = body.zone or default_zone(settings)
    scope, scope_id = next(
        (name, getattr(body, name)) for name in _SCOPES if getattr(body, name) is not None
    )
    async with mutation(session):
        await lock_hierarchy(session)
        guardrail = await _guardrail_or_404(session, guardrail_id)
        await _zone_or_404(session, zone)
        await _require_scope(authz, session, zone=zone, scope=scope, scope_id=scope_id, write=True)
        if scope == "name_id":
            name = await session.get(CatalogName, scope_id)
            if name is None:
                raise not_found("catalog name not found")
        duplicate = await session.scalar(
            select(GuardrailAttachment.id).where(
                GuardrailAttachment.guardrail_id == guardrail.id,
                GuardrailAttachment.zone == zone,
                getattr(GuardrailAttachment, scope) == scope_id,
            )
        )
        if duplicate is not None:
            raise ApiError(
                409, "conflict", "the guardrail is already attached to this scope in this zone"
            )
        # The definition was checked only in the zones it was already attached in (or the
        # default zone); a new zone's gateways must serve its plugin too.
        missing: list[str] = []
        if zone not in await _plugin_zones(session, settings, guardrail.id):
            missing = await _validate_plugin(
                session, guardrail.plugin, guardrail.params or {}, zones={zone}, force=body.force
            )
        row = GuardrailAttachment(guardrail_id=guardrail.id, zone=zone, **{scope: scope_id})
        session.add(row)
        await session.flush()
        if (problem := await guardrail_resolution.cap_violation(session, zone)) is not None:
            raise ApiError(409, "guardrail_limit", problem)
        _audit_attachment(
            session,
            detach=False,
            guardrail=guardrail,
            attachment=row,
            principal=authz.principal,
        )
        _audit_forced(session, row=guardrail, missing=missing, principal=authz.principal)
        await enqueue_recompile(session, settings, "api.guardrail.attach", zone)
    return _attachment_out(row)


@router.delete(
    "/guardrails/{guardrail_id}/attachments/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    operation_id="deleteGuardrailAttachment",
)
async def delete_guardrail_attachment(
    guardrail_id: uuid.UUID,
    attachment_id: uuid.UUID,
    authz: Authz,
    session: SessionDep,
    settings: SettingsDep,
) -> Response:
    """Remove one binding. The same role that may create it may remove it; a member can read
    their key's bindings but not change them.
    """
    async with mutation(session):
        await lock_hierarchy(session)
        guardrail = await _guardrail_or_404(session, guardrail_id)
        row = await session.get(GuardrailAttachment, attachment_id)
        if row is None or row.guardrail_id != guardrail.id:
            raise not_found("attachment not found")
        scope, scope_id = next(
            (name, value) for name in _SCOPES if (value := getattr(row, name)) is not None
        )
        await _require_scope(
            authz, session, zone=row.zone, scope=scope, scope_id=scope_id, write=True
        )
        _audit_attachment(
            session,
            detach=True,
            guardrail=guardrail,
            attachment=row,
            principal=authz.principal,
        )
        await session.execute(delete(GuardrailAttachment).where(GuardrailAttachment.id == row.id))
        await enqueue_recompile(session, settings, "api.guardrail.detach", row.zone)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/guardrail-attachments",
    response_model=Page[GuardrailOut],
    operation_id="listGuardrailsForScope",
)
async def list_guardrails_for_scope(
    authz: Authz,
    session: SessionDep,
    zone: Annotated[str, Query(description="The zone the bindings apply in.")],
    org_id: Annotated[uuid.UUID | None, Query(description="List the org's guardrails.")] = None,
    team_id: Annotated[uuid.UUID | None, Query(description="List the team's guardrails.")] = None,
    key_id: Annotated[uuid.UUID | None, Query(description="List the key's guardrails.")] = None,
    name_id: Annotated[
        uuid.UUID | None, Query(description="List a catalog name's guardrails.")
    ] = None,
) -> Page[GuardrailOut]:
    """The guardrails bound directly to one scope in one zone, in the order they run.

    Exactly one scope is required. Reading follows reading the scope: a member may list their
    own key's bindings (so `/users/me/keys` rows show them), a team admin any key of the team,
    an org admin the org's, an installation admin a catalog name's.
    """
    scopes = {
        "org_id": org_id,
        "team_id": team_id,
        "key_id": key_id,
        "name_id": name_id,
    }
    supplied = [(name, value) for name, value in scopes.items() if value is not None]
    if len(supplied) != 1:
        raise validation_error("org_id", "set exactly one of org_id, team_id, key_id and name_id")
    scope, scope_id = supplied[0]
    await _zone_or_404(session, zone)
    await _require_scope(authz, session, zone=zone, scope=scope, scope_id=scope_id, write=False)
    rows = (
        await session.execute(
            select(Guardrail, GuardrailAttachment.id)
            .join(GuardrailAttachment, GuardrailAttachment.guardrail_id == Guardrail.id)
            .where(
                GuardrailAttachment.zone == zone,
                getattr(GuardrailAttachment, scope) == scope_id,
            )
            .order_by(Guardrail.name, Guardrail.id)
        )
    ).all()
    outs = await _outs(session, [row for row, _ in rows])
    items = [
        out.model_copy(update={"attachment_id": attachment_id})
        for out, (_, attachment_id) in zip(outs, rows, strict=True)
    ]
    return Page[GuardrailOut](items=items, next_cursor=None)


__all__ = ["MAX_PER_REQUEST", "router"]
