"""Admin REST API, mounted at /api/v1.

Conventions (frozen):
- Auth: handlers take `authz.Authz` (caller in `authz.principal`) and ask it
  `require` / `allowed`; unreadable resources answer 404, readable-but-denied answer 403.
- Lists return `{items, next_cursor}` and accept `?limit=&cursor=`.
- Errors are `{error: {code, message}}`: raise `errors.ApiError` (handlers in errors.py).
- Every mutation writes `audit.record(...)` and, if it changes compiled state,
  `outbox.enqueue_recompile(...)` in the same transaction.
- Secrets (`lw-` keys, `lwp-` PATs) are returned once at creation and stored only as
  sha256 hashes. Gateway credentials are fixed per zone in the control plane's environment.

Sub-routers are included into `router` here; app.py mounts `router` and nothing else.
"""

from fastapi import APIRouter

from lumewarp_control_plane.api import (
    alerts,
    audit,
    config,
    gateways,
    guardrails,
    incidents,
    installation_admins,
    keys,
    members,
    model_groups,
    orgs,
    playground,
    plugins,
    requests,
    routing,
    service_accounts,
    session,
    targets,
    teams,
    usage,
    users,
    zone_limits,
    zones,
)
from lumewarp_control_plane.api.schemas import ErrorBody

# Declared once so the OpenAPI document describes the real `{error: {code, message}}` body
# (and replaces FastAPI's default 422 `HTTPValidationError`) for every operation.
_ERROR_RESPONSES: dict[int | str, dict] = {
    status: {"model": ErrorBody, "description": description}
    for status, description in (
        (401, "Missing or invalid credentials"),
        (403, "Not allowed"),
        (404, "Not found"),
        (409, "Conflict"),
        (422, "Validation error"),
    )
}

router = APIRouter(prefix="/api/v1", responses=_ERROR_RESPONSES)
router.include_router(teams.router)
router.include_router(orgs.router)
router.include_router(members.router)
router.include_router(service_accounts.router)
router.include_router(keys.router)
router.include_router(playground.router)
router.include_router(routing.router)
router.include_router(model_groups.router)
router.include_router(guardrails.router)
router.include_router(targets.router)
router.include_router(plugins.router)
router.include_router(users.router)
router.include_router(installation_admins.router)
router.include_router(usage.router)
router.include_router(requests.router)
router.include_router(alerts.router)
router.include_router(incidents.router)
router.include_router(audit.router)
router.include_router(gateways.router)
router.include_router(config.router)
router.include_router(zones.router)
router.include_router(zone_limits.router)
router.include_router(session.router)
