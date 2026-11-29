"""Gateway config warnings: which connected gateways cannot serve an entity's credential.

A gateway accepts a snapshot with a `credential_missing` warning for one upstream, MCP
server or A2A agent instead of NACKing the whole version; its session row mirrors the
warnings. Entity reads join them by zone so a form can show which gateways are degraded.
`ConfigWarning.name` is `<target>:<entity name>` with target `upstream`, `mcp` or `a2a`
(the proto comment); the prefix is what keeps an upstream, an MCP server and an A2A agent
of the same name apart.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane.models import GatewaySession

CREDENTIAL_MISSING = "credential_missing"
# Capability a gateway advertises when it reports warnings and `visible_env`.
CONFIG_WARNINGS_CAPABILITY = "config_warnings"


def warning_name(target: str, name: str) -> str:
    """`ConfigWarning.name` of one entity: `<target>:<name>`."""
    return f"{target}:{name}"


@dataclass
class GatewayWarnings:
    """The connected gateways of one zone and what their warnings say."""

    # ConfigWarning.name -> gateway ids reporting kind=credential_missing, sorted.
    missing: dict[str, list[str]] = field(default_factory=dict)
    # Env var names at least one of those gateways listed in Hello.visible_env.
    visible_env: set[str] = field(default_factory=set)
    # True once a connected gateway advertised `config_warnings`: only then is an absent
    # name in `visible_env` meaningful (an older gateway never reports it).
    reports_env: bool = False


async def by_zone(
    session: AsyncSession, zones: Iterable[str] | None = None
) -> dict[str, GatewayWarnings]:
    """Connected gateways' warnings, by zone; a zone with no connected gateway is absent."""
    names = None if zones is None else list(zones)
    if names is not None and not names:
        return {}
    stmt = (
        select(
            GatewaySession.zone,
            GatewaySession.gateway_id,
            GatewaySession.config_warnings,
            GatewaySession.visible_env,
            GatewaySession.capabilities,
        )
        .where(GatewaySession.connected.is_(True))
        .order_by(GatewaySession.zone, GatewaySession.gateway_id)
    )
    if names is not None:
        stmt = stmt.where(GatewaySession.zone.in_(names))
    out: dict[str, GatewayWarnings] = {}
    for zone, gateway_id, warnings, visible_env, capabilities in await session.execute(stmt):
        item = out.setdefault(zone, GatewayWarnings())
        item.visible_env.update(visible_env or ())
        if CONFIG_WARNINGS_CAPABILITY in (capabilities or ()):
            item.reports_env = True
        for warning in warnings or ():
            if not isinstance(warning, dict) or warning.get("kind") != CREDENTIAL_MISSING:
                continue
            name = warning.get("name")
            if isinstance(name, str):
                ids = item.missing.setdefault(name, [])
                if gateway_id not in ids:
                    ids.append(gateway_id)
    return out


def credential_missing(
    warnings: dict[str, GatewayWarnings], zone: str, target: str, name: str
) -> list[str]:
    """Connected gateways of `zone` that report this entity's credential as missing."""
    item = warnings.get(zone)
    return [] if item is None else list(item.missing.get(warning_name(target, name), ()))


def env_visible(
    warnings: dict[str, GatewayWarnings], zone: str, env_name: str | None
) -> bool | None:
    """Whether a connected gateway of `zone` sees `env_name`.

    Null without `env_name`, without a connected gateway, or while no connected gateway
    advertises `config_warnings` (an older gateway sends no `visible_env`).
    """
    item = warnings.get(zone)
    if item is None or env_name is None or not item.reports_env:
        return None
    return env_name in item.visible_env
