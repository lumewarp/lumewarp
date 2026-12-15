"""Audit log writer. Never records secrets, Authorization headers or prompts.

Whether a detail field may be stored is decided per action, by the allowlist below: a
field that is not listed is dropped, not redacted. Adding a detail therefore requires
classifying it here first, and a test scans the source so a new action cannot bypass the
table. `redact` stays as a second line of defence for sensitive-looking key names.

Free-text error columns elsewhere (`config_outbox.last_error`) store only the exception
class name.
"""

import enum
import logging
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane.models import ActorType, AuditLog, AuditVia, Team
from lumewarp_control_plane.security import Principal

log = logging.getLogger(__name__)
REDACTED = "[redacted]"
_SENSITIVE = ("secret", "token", "password", "authorization", "api_key", "key_hash", "prompt")

# A detail schema: None records a scalar (or a list of scalars) as is, a mapping lists the
# only keys that may be stored, and a one-element list applies its schema to list items.
type DetailSpec = dict[str, DetailSpec] | list[DetailSpec] | None

_MCP_GRANT: dict[str, DetailSpec] = {"server": None, "all_tools": None, "tools": None}
_POLICY: dict[str, DetailSpec] = {
    "model_access": None,
    "allowed_models": None,
    "allowed_groups": None,
    "mcp_access": None,
    "mcp_servers": [_MCP_GRANT],
    "a2a_access": None,
    "a2a_agents": None,
    "rpm_limit": None,
    "tpm_limit": None,
    "budget_nano_usd": None,
}
_POLICY_CHANGES: dict[str, DetailSpec] = {
    **_POLICY,
    "name": None,
    "description": None,
    "role": None,
    "is_active": None,
}
_HEALTH_CHECK: dict[str, DetailSpec] = {
    "interval_ms": None,
    "timeout_ms": None,
    "unhealthy_threshold": None,
    "healthy_threshold": None,
}
_CIRCUIT_BREAKER: dict[str, DetailSpec] = {"failure_threshold": None, "open_ms": None}
_RETRY: dict[str, DetailSpec] = {
    "max_attempts": None,
    "retry_on_status": None,
    "total_timeout_ms": None,
}
_ROUTER_MEMBER: dict[str, DetailSpec] = {"model_id": None, "weight": None}
_TRAFFIC_SPLIT: dict[str, DetailSpec] = {
    "name": None,
    "weight": None,
    "members": [_ROUTER_MEMBER],
}
_ROUTER_SETTINGS: dict[str, DetailSpec] = {
    "strategy": None,
    "plugin_timeout_ms": None,
    "reasoning_default_level": None,
    "retry": _RETRY,
    "fallback_model_ids": None,
    "traffic_split": [_TRAFFIC_SPLIT],
    "sticky": None,
    "sticky_header": None,
    "session_affinity": None,
}

# Every `audit.record(action=...)` call site must have an entry here; an unknown action
# records no details at all. Keep this table in sync with the source (tests enforce it).
DETAIL_ALLOWLIST: dict[str, dict[str, DetailSpec]] = {
    "alias.create": {"name": None, "target": None, "kept_from_rename": None, "grants_copied": None},
    "alias.delete": {"name": None},
    "alias.rename": {"old_name": None, "new_name": None},
    "alias.update": {"name": None, "changes": {"name": None, "target": None}},
    "budget.hard_exceeded": {
        "zone": None,
        "window_start": None,
        "spent_nano_usd": None,
        "budget_nano_usd": None,
    },
    "budget.monthly_rollover": {"window_start": None},
    "config.rollback": {"to_version": None, "zone": None, "force": None},
    "a2a_agent.create": {
        "zone": None,
        "name": None,
        "url": None,
        "card_url": None,
        "credential_stored": None,
        "middleware": None,
    },
    "a2a_agent.delete": {"name": None},
    "a2a_agent.force_save": {"name": None, "plugin": None, "missing_gateways": None},
    "a2a_agent.update": {
        "name": None,
        "credential_changed": None,
        "changes": {
            "name": None,
            "url": None,
            "card_url": None,
            "auth": {"plugin": None, "params": None, "timeout_ms": None},
            "middleware": {"plugin": None, "params": None, "timeout_ms": None},
            "timeout_ms": None,
            "card_json": None,
        },
    },
    "gateway.delete": {"zone": None, "gateway_id": None},
    "zone.update": {
        "id": None,
        "changes": {
            "name": None,
            "color": None,
            "playground_gateway_url": None,
            "gateway_public_url": None,
            "key_min_creator_role": None,
            "key_max_lifetime_seconds": None,
            "key_expiry_required": None,
            "key_max_per_member": None,
            "service_account_keys_allowed": None,
            "user_keys_allowed": None,
            "playground_allowed": None,
        },
    },
    "zone.archive": {"id": None},
    "zone.limits.update": {
        "zone": None,
        "owner": {
            "org_id": None,
            "team_id": None,
            "user_id": None,
            "service_account_id": None,
        },
        "changes": {
            "rpm_limit": None,
            "tpm_limit": None,
            "budget_nano_usd": None,
        },
    },
    "zone.member_defaults.update": {
        "zone": None,
        "team_id": None,
        "changes": {
            "team_id": None,
            "rpm_limit": None,
            "tpm_limit": None,
        },
    },
    "installation_admin.assign": {"user_id": None, "role": None},
    "installation_admin.bootstrap": {"user_id": None, "role": None},
    "installation_admin.remove": {"user_id": None, "role": None, "suspended_keys": None},
    "installation_admin.revoke_tokens": {"user_id": None, "revoked": None},
    "installation_admin.transfer": {
        "previous_user_id": None,
        "new_user_id": None,
        "revoked": None,
    },
    "grant.delete": {
        "name": None,
        "name_id": None,
        "group": None,
        "group_id": None,
        "org_id": None,
        "user_id": None,
        "service_account_id": None,
        "key_id": None,
    },
    "key.create": {
        "name": None,
        "zone": None,
        "owner_kind": None,
        "owner_id": None,
        "expires_at": None,
        "model_access": None,
        "allowed_models": None,
        "allowed_groups": None,
    },
    "key.revoke": {"name": None},
    "key.rotate": {
        "name": None,
        "zone": None,
        "grace_seconds": None,
        "expires_at": None,
        "previous_key_expires_at": None,
    },
    "key.suspend": {"name": None, "user_id": None, "reason": None},
    "key.update": {
        "name": None,
        "changes": {
            "name": None,
            "expires_at": None,
            "lifecycle": None,
            "model_access": None,
            "allowed_models": None,
            "allowed_groups": None,
        },
    },
    "model_group.create": {"name": None, "members": None},
    "model_group.delete": {"name": None, "grants_removed": None},
    "model_group.member_remove": {"name": None, "member": None, "member_id": None},
    "guardrail.create": {
        "name": None,
        "mode": None,
        "plugin": None,
        "on_error": None,
        "max_body_bytes": None,
        "timeout_ms": None,
    },
    "guardrail.force_save": {"name": None, "plugin": None, "missing_gateways": None},
    "guardrail.update": {
        "name": None,
        "changes": {
            "name": None,
            "mode": None,
            "plugin": None,
            "on_error": None,
            "max_body_bytes": None,
            "timeout_ms": None,
        },
    },
    "guardrail.delete": {"name": None, "attachments_removed": None},
    "guardrail.attach": {
        "name": None,
        "guardrail_id": None,
        "zone": None,
        "org_id": None,
        "team_id": None,
        "key_id": None,
        "name_id": None,
        "cascade": None,
    },
    "guardrail.detach": {
        "name": None,
        "guardrail_id": None,
        "zone": None,
        "org_id": None,
        "team_id": None,
        "key_id": None,
        "name_id": None,
        "cascade": None,
    },
    "model_group.update": {
        "name": None,
        "changes": {"name": None, "description": None, "members": None},
    },
    "mcp_server.create": {
        "name": None,
        "zone": None,
        "url": None,
        "review_mode": None,
        "credential_stored": None,
    },
    "mcp_server.definition_approve": {
        "server": None,
        "kind": None,
        "name": None,
        "hash": None,
        "superseded": None,
    },
    "mcp_server.definition_reject": {"server": None, "kind": None, "name": None, "hash": None},
    "mcp_server.delete": {"name": None},
    "mcp_server.discover": {
        "server": None,
        "credential": None,
        "definitions": None,
        "approved": None,
        "pending": None,
    },
    "mcp_server.force_save": {"name": None, "plugin": None, "missing_gateways": None},
    "mcp_server.update": {
        "name": None,
        "credential_changed": None,
        "changes": {
            "name": None,
            "url": None,
            "auth": {"plugin": None, "params": None, "timeout_ms": None},
            "timeout_ms": None,
            "review_mode": None,
        },
    },
    "member.add": {"user_id": None, "role": None},
    "member.remove": {"user_id": None, "suspended_keys": None},
    "member.update": {
        "user_id": None,
        "role": None,
        "policy_changed": None,
        "changes": _POLICY_CHANGES,
    },
    "model.create": {"name": None, "model_type": None},
    "model.delete": {"name": None},
    "model.deployment_delete": {"name": None, "zone": None},
    "model.deployment_put": {
        "name": None,
        "zone": None,
        "upstream": None,
        "upstream_model": None,
    },
    "model.rename": {"old_name": None, "new_name": None},
    "model.update": {
        "name": None,
        "changes": {
            "name": None,
            "model_type": None,
            "price_nano_usd_per_audio_second": None,
            "price_input_nano_usd_per_mtok": None,
            "price_output_nano_usd_per_mtok": None,
            "keep_old_name_as_alias": None,
            "max_input_tokens": None,
            "max_output_tokens": None,
            "default_body_changed": None,
            "reasoning_changed": None,
            "chat_check": {
                "interval_ms": None,
                "timeout_ms": None,
                "unhealthy_threshold": None,
                "healthy_threshold": None,
            },
        },
    },
    "org.admin.assign": {"org_id": None, "user_id": None},
    "org.admin.remove": {"org_id": None, "user_id": None, "suspended_keys": None},
    "org.archive": {"name": None},
    "org.create": {"name": None},
    "org.update": {"name": None, "policy_changed": None, "changes": _POLICY_CHANGES},
    "pat.create": {"name": None, "user_id": None},
    "pat.revoke": {"name": None},
    "router.create": {"name": None, "members": None, "settings": _ROUTER_SETTINGS},
    "router.delete": {"name": None},
    "router.force_save": {"name": None, "strategy": None, "missing_gateways": None},
    "router.rename": {"old_name": None, "new_name": None},
    "router.update": {
        "name": None,
        "changes": {**_ROUTER_SETTINGS, "name": None, "members": [_ROUTER_MEMBER]},
    },
    "service_account.create": {"name": None},
    "service_account.delete": {"name": None},
    "service_account.update": {
        "name": None,
        "policy_changed": None,
        "changes": _POLICY_CHANGES,
    },
    "session.break_glass.login": {"result": None, "window_seconds": None},
    "session.break_glass.request": {"method": None, "path": None, "status": None},
    "team.create": {"name": None},
    "team.archive": {
        "name": None,
        "revoked_keys": None,
        "deactivated_service_accounts": None,
    },
    "team.update": {
        "name": None,
        "policy_changed": None,
        "changes": {
            **_POLICY_CHANGES,
            "max_keys_per_member": None,
            "max_member_key_lifetime_seconds": None,
        },
    },
    "upstream.create": {
        "name": None,
        "zone": None,
        "base_url": None,
        "credential_stored": None,
        "auth_plugin": None,
    },
    "upstream.delete": {"name": None},
    "upstream.force_save": {"name": None, "plugin": None, "missing_gateways": None},
    "upstream.update": {
        "name": None,
        "credential_changed": None,
        "changes": {
            "name": None,
            "kind": None,
            "base_url": None,
            "api_key_ref": None,
            "auth": {"plugin": None, "params": None, "timeout_ms": None},
            "timeout_ms": None,
            "stream_usage_mode": None,
            "health_url": None,
            "health_check": _HEALTH_CHECK,
            "circuit_breaker": _CIRCUIT_BREAKER,
            "metrics_url": None,
        },
    },
    "user.create": {"email": None},
    "user.delete": {"email": None},
    "user.update": {
        "email": None,
        "suspended_keys": None,
        "changes": {"email": None, "display_name": None, "is_active": None},
    },
    "usage.partition_drop": {
        "partition": None,
        "range_start": None,
        "range_end": None,
        "retention_days": None,
    },
}

# Names that match `_SENSITIVE` but hold no secret: an env var name and token counts.
_NOT_SENSITIVE = frozenset({"api_key_ref", "max_input_tokens", "max_output_tokens"})

_DROP = object()


def redact(value: Any) -> Any:
    """Recursively replace values under sensitive-looking keys, except the known
    non-secrets in `_NOT_SENSITIVE`.
    """
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            lowered = key.lower()
            if lowered not in _NOT_SENSITIVE and any(s in lowered for s in _SENSITIVE):
                out[key] = REDACTED
            else:
                out[key] = redact(v)
        return out
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, bytes):
        return REDACTED
    return value


def _scalar(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, enum.Enum):
        return str(value)
    # Anything else is not a classified scalar: storing it could leak a repr.
    return REDACTED


def _filter(value: Any, spec: DetailSpec) -> Any:
    if spec is None:
        if isinstance(value, Mapping):
            return _DROP
        if isinstance(value, list | tuple):
            items = [_filter(item, None) for item in value]
            return _DROP if any(item is _DROP for item in items) else items
        return _scalar(value)
    if isinstance(spec, dict):
        if value is None:
            return None
        if not isinstance(value, Mapping):
            return _DROP
        kept: dict[str, Any] = {}
        for key, item_spec in spec.items():
            if key not in value:
                continue
            filtered = _filter(value[key], item_spec)
            if filtered is not _DROP:
                kept[key] = filtered
        return kept
    if value is None:  # an explicit null removes a nested setting
        return None
    if not isinstance(value, list | tuple):
        return _DROP
    kept_items = []
    for item in value:
        filtered = _filter(item, spec[0])
        if filtered is not _DROP:
            kept_items.append(filtered)
    return kept_items


def details_of(action: str, details: Mapping[str, Any] | None) -> dict[str, Any]:
    """Apply the action's allowlist, then the sensitive-name redaction."""
    if not details:
        return {}
    spec = DETAIL_ALLOWLIST.get(action)
    if spec is None:
        log.warning("audit action %r has no detail allowlist; details were dropped", action)
        return {}
    kept = _filter(details, spec)
    return redact(kept) if isinstance(kept, dict) else {}


def actor_of(principal: Principal) -> tuple[ActorType, str | None]:
    if principal.user_id is None:
        return ActorType.BREAK_GLASS, None
    return ActorType.USER, str(principal.user_id)


def via_of(principal: Principal) -> AuditVia | None:
    """How the principal authenticated; break-glass is only ever a cookie session."""
    if principal.via is None and principal.is_break_glass:
        return AuditVia.SESSION
    return principal.via


def record(
    session: AsyncSession,
    *,
    action: str,
    resource_type: str,
    resource_id: str | uuid.UUID | None = None,
    principal: Principal | None = None,
    actor_type: ActorType | None = None,
    actor_id: str | None = None,
    team_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
    details: Mapping[str, Any] | None = None,
    via: AuditVia | None = None,
) -> AuditLog:
    """Add an audit row to the caller's transaction (commit together with the change).

    Pass `principal` for API callers, or `actor_type`/`actor_id` for gateways and system
    jobs (e.g. ActorType.SYSTEM, "budget"). `via` comes from the principal (session, PAT or
    MCP); gateway and system rows leave it NULL, and a break-glass actor is a session. A
    team-scoped row gets the team's current org,
    read in the same INSERT so no call site can forget it; a caller that deletes the team
    in the same transaction passes `org_id` explicitly.
    """
    if principal is not None:
        actor_type, actor_id = actor_of(principal)
        via = via_of(principal)
    if actor_type is None:
        raise ValueError("audit.record needs a principal or an actor_type")
    if via is None and actor_type is ActorType.BREAK_GLASS:
        via = AuditVia.SESSION
    if team_id is not None and org_id is None:
        org_id = select(Team.org_id).where(Team.id == team_id).scalar_subquery()
    row = AuditLog(
        actor_type=actor_type,
        actor_id=actor_id,
        via=via,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        team_id=team_id,
        org_id=org_id,
        details=details_of(action, details),
    )
    session.add(row)
    return row
