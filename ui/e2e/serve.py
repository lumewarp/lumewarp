"""Start the control plane against a fresh, migrated Postgres database for the Playwright smoke test.

Run via `uv run --project ../control-plane python e2e/serve.py` (see playwright.config.ts). Creates
`lumewarp_test_e2e_<hex>` on the dev Postgres (or LUMEWARP_TEST_DATABASE_URL), migrates it,
seeds the users the UI specs sign in as (each with a known cookie session), serves
until signalled, then drops the database.
"""

import asyncio
import os
import signal
import subprocess
import sys
import http.cookiejar
import json
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta

from lumewarp_control_plane.auth.sessions import csrf_token
from lumewarp_control_plane.models import (
    KeyOwnerKind,
    PluginKind,
    RequestOutcome,
    UsageEvent,
    UsageState,
    GatewayPlugin,
    GatewaySession,
    Guardrail,
    GuardrailAttachment,
    GuardrailMode,
    User,
    UserIdentity,
    UserSession,
)
from lumewarp_control_plane.security import hash_secret
from lumewarp_control_plane.usage.partitions import ensure_partition_day
from lumewarp_control_plane.usage.rollup import rebuild_rollup
from lumewarp_control_plane.settings import DEV_DATABASE_URL
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

# zone-catalog.spec.ts takes one zone of this pool per test; an archived zone is never reused.
ZC_POOL = 6
HTTP_PORT = os.environ.get("E2E_HTTP_PORT", "8992")
GRPC_PORT = os.environ.get("E2E_GRPC_PORT", "50952")
BREAK_GLASS_PASSWORD = "e2e-break-glass-password"
ALERTMANAGER_TOKEN = "e2e-alertmanager-token-0123456789abcdef"
# Users without a team: a spec adds them where it needs them. Their sessions are seeded here because the
# login is OIDC (or break-glass); a cookie session is the only way a spec can act as a regular member.
VIEWER_EMAIL = "viewer@e2e.test"
VIEWER_TOKEN = "e2e-viewer-session-0123456789abcdef"
MEMBER_EMAIL = "member@e2e.test"
MEMBER_TOKEN = "e2e-member-session-0123456789abcdef"
OUTSIDER_EMAIL = "outsider@e2e.test"
OUTSIDER_TOKEN = "e2e-outsider-session-0123456789abcdef"
TEAM_ADMIN_EMAIL = "teamadmin@e2e.test"
TEAM_ADMIN_TOKEN = "e2e-teamadmin-session-0123456789abcdef"
ORG_ADMIN_EMAIL = "orgadmin@e2e.test"
ORG_ADMIN_TOKEN = "e2e-orgadmin-session-0123456789abcdef"
INSTALL_ADMIN_EMAIL = "installadmin@e2e.test"
INSTALL_ADMIN_TOKEN = "e2e-installadmin-session-0123456789abcdef"
INSTALL_TARGET_EMAIL = "installtarget@e2e.test"
INSTALL_TARGET_TOKEN = "e2e-installtarget-session-0123456789abcdef"
SHOTS_EMAIL = "shots@e2e.test"
SHOTS_TOKEN = "e2e-shots-session-0123456789abcdef"
SERVER_URL = os.environ.get("LUMEWARP_TEST_DATABASE_URL", DEV_DATABASE_URL)
# Set by docs/scripts/screenshots.sh: seed the manual's example data instead of the specs' fixtures.
DOCS = bool(os.environ.get("E2E_DOCS_SHOTS"))


async def admin(sql: str) -> None:
    engine = create_async_engine(SERVER_URL, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(sql))
    finally:
        await engine.dispose()


async def seed_users(url: str) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session, session.begin():
            # One org for the specs' teams: the Admin UI has no Orgs page yet, and a team
            # needs an explicit org.
            from lumewarp_control_plane.models import Org

            session.add(Org(name="e2e"))
            for email, display_name, token in (
                (VIEWER_EMAIL, "E2E Viewer", VIEWER_TOKEN),
                (MEMBER_EMAIL, "E2E Member", MEMBER_TOKEN),
                (OUTSIDER_EMAIL, "E2E Outsider", OUTSIDER_TOKEN),
                (TEAM_ADMIN_EMAIL, "E2E Team Admin", TEAM_ADMIN_TOKEN),
                (ORG_ADMIN_EMAIL, "E2E Org Admin", ORG_ADMIN_TOKEN),
                (INSTALL_ADMIN_EMAIL, "E2E Install Admin", INSTALL_ADMIN_TOKEN),
                (INSTALL_TARGET_EMAIL, "E2E Install Target", INSTALL_TARGET_TOKEN),
                (SHOTS_EMAIL, "E2E Shots", SHOTS_TOKEN),
            ):
                user = User(email=email, display_name=display_name)
                session.add(user)
                await session.flush()
                session.add(
                    UserSession(
                        user_id=user.id,
                        token_hash=hash_secret(token),
                        csrf_hash=hash_secret(csrf_token(token)),
                        expires_at=datetime.now(UTC) + timedelta(hours=1),
                    )
                )
                if email in (ORG_ADMIN_EMAIL, INSTALL_ADMIN_EMAIL, INSTALL_TARGET_EMAIL):
                    # An org or installation admin must have signed in once before the role can be
                    # assigned (require_signed_in); a seeded identity stands in for the
                    # OIDC login the specs cannot perform.
                    session.add(
                        UserIdentity(
                            user_id=user.id,
                            issuer="e2e",
                            subject=email,
                            email=email,
                        )
                    )
    finally:
        await engine.dispose()


BUILTINS = ["weighted", "least_in_flight", "lowest_latency", "vllm_load"]
HOSTILE = (
    '<img src=x onerror="window.__pwned=1"> <b>bold</b> '
    "[click](javascript:window.__pwned=1) https://evil.example/phish"
)

# What gateways report in Hello for the strategies the tests use (docs/router-strategies.md, "Schema subset").
# `priority_failover` is the reference extension strategy: its descriptor is the one its crate declares.
STRATEGY_DESCRIPTORS: dict[str, dict] = {
    "priority_failover": {
        "title": "Priority failover",
        "description": "Use the lowest priority number that is healthy.",
        "uses_weight": False,
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "max_in_flight": {
                    "type": "integer",
                    "minimum": 1,
                    "title": "Max in flight",
                    "description": "Skip members with more requests in flight than this.",
                }
            },
        },
        "member_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["priority"],
            "properties": {
                "priority": {
                    "type": "integer",
                    "minimum": 1,
                    "title": "Priority",
                    "description": "Lower numbers are used first.",
                }
            },
        },
    },
    # Params and member params of every kind of field, supported by both gateways.
    "e2e_tuned": {
        "title": "E2E tuned",
        "description": "Exercises every field kind of the schema subset.",
        "uses_weight": False,
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["max_waiting"],
            "properties": {
                "headers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "x-lumewarp-widget": "header-list",
                    "title": "Pin headers",
                    "description": "Requests with the same value go to the same member.",
                },
                "max_waiting": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "title": "Max waiting requests",
                    "description": "Skip members with a longer queue.",
                },
                "mode": {"type": "string", "enum": ["strict", "relaxed"], "title": "Mode"},
                # Choices of every shape the Select contract has to carry: a 64 entry enum (the schema subset's
                # limit), number enums where 0 is a value and "" as a legal value. Optional, so the other tests
                # that use this strategy never see them in a request.
                "big": {
                    "type": "string",
                    "enum": [f"opt-{i:02d}" for i in range(64)],
                    "title": "Big list",
                },
                "level": {"type": "integer", "enum": [0, 1, 5], "title": "Level"},
                "ratio": {"type": "number", "enum": [0.5, 1, 2], "title": "Ratio"},
                "scope": {"type": "string", "enum": ["", "wide", "narrow"], "title": "Scope"},
                "skip_unpriced": {"type": "boolean", "title": "Skip unpriced models"},
                "tuning": {
                    "type": "object",
                    "additionalProperties": False,
                    "title": "Tuning",
                    "properties": {
                        "fail_back_ms": {
                            "type": "integer",
                            "minimum": 0,
                            "title": "Fail back after (ms)",
                        }
                    },
                },
            },
        },
        "member_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"region": {"type": "string", "title": "Region"}},
        },
    },
    # Text a hostile gateway could report: it must only ever be shown as text.
    "e2e_hostile": {
        "title": HOSTILE,
        "description": HOSTILE + " " + "x" * 3000,
        "uses_weight": True,
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "title": HOSTILE,
            "description": HOSTILE,
            "properties": {
                "danger": {
                    "type": "string",
                    "title": HOSTILE,
                    "description": HOSTILE,
                },
                "pick": {"type": "string", "enum": [HOSTILE, "safe"], "title": "Pick"},
            },
        },
        "member_schema": {"type": "object", "additionalProperties": False},
    },
    # Presence rules and property names: required fields of every kind (a required boolean, an enum whose
    # value "" is legal, a required list and object), an optional object with a required field of its own,
    # and property names that are also members of Object.prototype or `__proto__` itself.
    "e2e_presence": {
        "title": "E2E presence",
        "description": "Required and optional fields; empty values are values.",
        "uses_weight": False,
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["enabled", "scope", "regions", "limits"],
            "properties": {
                "enabled": {"type": "boolean", "title": "Enabled"},
                "scope": {"type": "string", "enum": ["", "wide"], "title": "Scope"},
                "regions": {"type": "array", "items": {"type": "string"}, "title": "Regions"},
                "limits": {
                    "type": "object",
                    "additionalProperties": False,
                    "title": "Limits",
                    "properties": {"soft": {"type": "integer", "title": "Soft limit"}},
                },
                "prefix": {"type": "string", "title": "Prefix", "default": "pre-"},
                "tuning": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["priority"],
                    "title": "Tuning",
                    "properties": {
                        "priority": {"type": "integer", "minimum": 1, "title": "Priority"},
                        "note": {"type": "string", "title": "Note"},
                    },
                },
                "constructor": {"type": "string", "title": "Constructor"},
                "toString": {"type": "string", "title": "To string"},
                "__proto__": {
                    "type": "object",
                    "additionalProperties": False,
                    "title": "Proto",
                    "properties": {"inner": {"type": "string", "title": "Inner"}},
                },
            },
        },
        "member_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"region": {"type": "string", "title": "Region"}},
        },
    },
    # Two strategies without a usable schema, to switch between.
    "e2e_schemaless2": {
        "title": "E2E schemaless two",
        "description": "Also reported without a schema.",
        "uses_weight": True,
        "params_schema": None,
        "member_schema": None,
        "schema_problems": [],
    },
    # No usable schema (null) and one outside the subset (kept null with a problem): JSON editor.
    "e2e_schemaless": {
        "title": "E2E schemaless",
        "description": "Reported without a schema the control plane could use.",
        "uses_weight": True,
        "params_schema": None,
        "member_schema": None,
        "schema_problems": ["$: keyword 'oneOf' is outside the subset"],
    },
}
# Not on gateway B: saving it needs "Save anyway".
ONLY_ON_A = {"priority_failover", "hmac_signature"}

# A WASM upstream-auth plugin and a WASM A2A middleware, as a gateway that loaded them reports them.
# `hmac_signature` is on gateway A only, so a form that names it needs "Save anyway".
WASM_SHA256 = "ab" * 32
TARGET_PLUGINS: dict[str, dict] = {
    "hmac_signature": {
        "kind": "upstream-auth",
        "title": "HMAC signature",
        "description": "Sign the request with a shared secret from the gateway environment.",
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["header"],
            "properties": {
                "header": {
                    "type": "string",
                    "title": "Header",
                    "description": "Header the signature is sent in.",
                },
                "clock_skew_s": {"type": "integer", "minimum": 0, "title": "Clock skew (s)"},
            },
        },
        "member_schema": None,
    },
    "strip_artifacts": {
        "kind": "a2a-middleware",
        "title": "Strip artifacts",
        "description": "Remove artifact parts of the listed MIME types from a response.",
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "mime": {
                    "type": "string",
                    "title": "MIME type",
                    "description": "Artifacts of this type are dropped.",
                }
            },
        },
        "member_schema": None,
    },
    # A guardrail plugin (`llm-middleware`), on both connected gateways.
    "pii_redact": {
        "kind": "llm-middleware",
        "title": "PII redact",
        "description": "Find email addresses and phone numbers in the request.",
        "params_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["redact", "deny"],
                    "title": "Action",
                    "description": "Rewrite the match or refuse the request.",
                }
            },
        },
        "member_schema": None,
    },
}
# What every connected gateway advertises for the built-ins: without it a built-in would look
# missing on every gateway and every form would ask for "Save anyway".
BUILTIN_CAPABILITIES = [
    *[f"strategy:{name}" for name in BUILTINS],
    *[f"auth:{name}" for name in ("none", "static_bearer", "passthrough")],
]


def plugin_descriptors() -> dict[str, dict]:
    """Every plugin the two gateways report, by name, as `GatewayPlugin.descriptor`."""
    out: dict[str, dict] = {}
    for name, body in STRATEGY_DESCRIPTORS.items():
        out[name] = {
            "kind": "router-strategy",
            "name": name,
            "needs": [],
            "schema_problems": [],
            "wasm_sha256": WASM_SHA256,
            **body,
        }
    for name, body in TARGET_PLUGINS.items():
        out[name] = {"name": name, "schema_problems": [], "wasm_sha256": WASM_SHA256, **body}
    return out


async def seed_gateways(url: str) -> None:
    """The specs' fleet: two connected gateways sharing a Redis namespace, plus one disconnected
    gateway. Only e2e-gw reports the plugins the specs use. Done after the server is up: serving marks every
    stored gateway disconnected, and only connected gateways make a plugin "missing"."""
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import AsyncSession
    from lumewarp_control_plane.models import ConfigVersion

    now = datetime.now(UTC)
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session, session.begin():
            latest = await session.scalar(select(func.max(ConfigVersion.version))) or 1
            descriptors = plugin_descriptors()
            # (gateway id, connected, shared limits, build)
            fleet = [
                ("e2e-gw", True, True, "e2e"),
                ("e2e-gw-b", True, True, "e2e"),
                ("e2e-gw-old", False, False, "e2e-old"),
            ]
            for n, (gateway_id, connected, shared, version) in enumerate(fleet):
                names = [name for name in descriptors if gateway_id != "e2e-gw-b" or name not in ONLY_ON_A]
                capabilities = [
                    *BUILTIN_CAPABILITIES,
                    *[
                        f"strategy:{name}"
                        for name in names
                        if descriptors[name]["kind"] == "router-strategy"
                    ],
                    *[
                        f"auth:{name}"
                        for name in names
                        if descriptors[name]["kind"] == "upstream-auth"
                    ],
                    *[
                        f"a2a_middleware:{name}"
                        for name in names
                        if descriptors[name]["kind"] == "a2a-middleware"
                    ],
                    "guardrail",
                    *[
                        f"llm_middleware:{name}"
                        for name in names
                        if descriptors[name]["kind"] == "llm-middleware"
                    ],
                ]
                session.add(
                    GatewaySession(
                        zone="default",
                        gateway_id=gateway_id,
                        connected=connected,
                        gateway_version=version,
                        capabilities=capabilities,
                        peer=f"10.0.0.{10 + n}:50051" if connected else None,
                        acked_version=latest if connected else max(1, latest - 1),
                        connected_at=now - timedelta(hours=n),
                        disconnected_at=None if connected else now - timedelta(hours=1),
                        last_seen_at=now if connected else now - timedelta(hours=1),
                        shared_limits_enabled=shared,
                        shared_limits_namespace="prod" if shared else "",
                    )
                )
            await session.flush()
            for gateway_id, connected, _, _ in fleet:
                if not connected:
                    continue
                for name, descriptor in descriptors.items():
                    if gateway_id == "e2e-gw-b" and name in ONLY_ON_A:
                        continue
                    session.add(
                        GatewayPlugin(
                            zone="default",
                            gateway_id=gateway_id,
                            kind=PluginKind(descriptor["kind"]),
                            name=name,
                            digest="e2e" + name.replace("_", "")[:20],
                            descriptor=descriptor,
                            seen_at=now,
                        )
                    )
    finally:
        await engine.dispose()


class Api:
    """The control plane's HTTP API as the break-glass admin, for fixtures that need real catalog ids."""

    def __init__(self) -> None:
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        self.csrf = ""
        self.call("POST", "/session/break-glass", {"password": BREAK_GLASS_PASSWORD})
        self.csrf = self.call("GET", "/session")["csrf_token"]

    def call(self, method: str, path: str, data: dict | None = None) -> dict:
        if method == "POST" and path == "/models" and data and "upstream_id" in data:
            # A model is a global definition; its upstream is a deployment in the upstream's zone.
            data = dict(data)
            deployment = {
                k: data.pop(k) for k in ("upstream_id", "upstream_model", "chat_check") if k in data
            }
            model = self.call("POST", "/models", data)
            zone = self.call("GET", f"/upstreams/{deployment['upstream_id']}")["zone"]
            self.call("PUT", f"/models/{model['id']}/deployments/{zone}", deployment)
            return model | {"upstream_model": deployment["upstream_model"]}
        request = urllib.request.Request(
            f"http://127.0.0.1:{HTTP_PORT}/api/v1{path}",
            method=method,
            data=None if data is None else json.dumps(data).encode(),
            headers={"content-type": "application/json", "x-lumewarp-csrf": self.csrf},
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{method} {path}: {error.code} {error.read().decode()}") from None
        return json.loads(body) if body else {}


async def seed_usage(url: str) -> None:
    """A catalog with traffic through every kind of path:
    direct, via an alias, via a router, via an alias to a router, and mixed groups.

    Plus a trend across UTC days for the charts: a day with no usage (day -3), a model whose requests
    have no price, a model priced only partly, and nine models on one days-ago slot so the chart has to
    fold the tail into "Other".
    """
    from sqlalchemy.ext.asyncio import AsyncSession

    api = Api()
    upstream = api.call(
        "POST",
        "/upstreams",
        {"name": "use-up", "kind": "vllm", "base_url": "http://127.0.0.1:9/v1"},
    )
    model = {
        name: api.call(
            "POST",
            "/models",
            {
                "name": name,
                "upstream_id": upstream["id"],
                "upstream_model": up_model,
                "model_type": "llm",
            },
        )
        for name, up_model in [
            ("use/a", "Qwen/UseA"),
            ("use/b", "Qwen/UseA"),
            ("use/c", "Other/UseC"),
        ]
    }
    # Existed once: usage keeps its names, the catalog does not.
    model["use/retired"] = {"id": str(uuid.uuid4()), "upstream_model": "Org/Retired"}
    router = api.call(
        "POST",
        "/routers",
        {
            "name": "use-router",
            "members": [{"model_id": model["use/a"]["id"]}, {"model_id": model["use/b"]["id"]}],
        },
    )
    alias = api.call("POST", "/aliases", {"name": "use-alias", "target": router["id"]})
    direct_alias = api.call(
        "POST", "/aliases", {"name": "use-direct", "target": model["use/c"]["id"]}
    )

    now = datetime.now(UTC).replace(second=0, microsecond=0)
    owner, team, key = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    events = [
        # (requested, model, alias, router, tokens, count)
        ("use-alias", "use/a", alias, router, 1000, 2),
        ("use-alias", "use/b", alias, router, 500, 1),
        ("use/c", "use/c", None, None, 200, 1),
        # Served under an upstream name no model maps to any more (the model was remapped or deleted).
        ("use/retired", "use/retired", None, None, 100, 1),
        ("use-direct", "use/c", direct_alias, None, 300, 1),
    ]
    # (days_ago, model, tokens, cost known?). Day -3 stays empty: the chart draws an empty slot for it.
    trend = [
        (0, "trend/unpriced", 900, False),
        (0, "trend/partial", 300, False),
        (1, "trend/a", 4000, True),
        (1, "trend/b", 1000, True),
        (1, "trend/partial", 500, True),
        (2, "trend/a", 2500, True),
        (4, "trend/c", 1200, True),
        (5, "trend/a", 800, True),
        # A name long enough to wrap in the tooltip.
        (8, "trend/a-very-long-model-name-for-the-tooltip", 40, True),
        # Nine models, strictly decreasing, on one day outside the default 30-day window: 8 hues + Other.
        *[(40, f"fold/m{n}", 1000 - n * 100, True) for n in range(1, 10)],
        # A subset of the same models a day later: a range change must not repaint the survivors.
        (39, "fold/m1", 700, True),
        (39, "fold/m3", 500, True),
        (39, "fold/m9", 300, True),
    ]
    # (days_ago, model, tokens, cost_nano_usd): m10 is last by tokens and first by cost, so the token rank and
    # the cost rank give different top eights. A chart that ranks by the drawn metric then names other models.
    rank = [(50, f"rank/m{n}", 1000 - n * 100, True, (1000 - n * 100) * 1000) for n in range(1, 10)]
    rank.append((50, "rank/m10", 10, True, 900_000_000))
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session, session.begin():
            for back in range(-1, 91):
                await ensure_partition_day(session, datetime.now(UTC).date() - timedelta(days=back))

            def add(
                ts: datetime,
                requested: str,
                name: str,
                via_alias: dict | None,
                via_router: dict | None,
                tokens: int,
                known: bool,
                cost: int | None = None,
                guardrail: tuple[str, str] | None = None,
            ) -> None:
                session.add(
                    UsageEvent(
                        request_id=uuid.uuid4(),
                        gateway_id="e2e-gw",
                        zone="default",
                        ts=ts,
                        started_at=ts - timedelta(seconds=1),
                        key_id=key,
                        team_id=team,
                        owner_kind=KeyOwnerKind.USER,
                        owner_id=owner,
                        requested=requested,
                        model=name,
                        alias=via_alias["name"] if via_alias else "",
                        router=via_router["name"] if via_router else "",
                        upstream="use-up",
                        upstream_model=model[name]["upstream_model"]
                        if name in model
                        else "Trend/Model",
                        fallback=False,
                        attempts=1,
                        model_id=uuid.UUID(model[name]["id"]) if name in model else None,
                        alias_id=uuid.UUID(via_alias["id"]) if via_alias else None,
                        router_id=uuid.UUID(via_router["id"]) if via_router else None,
                        endpoint="chat.completions",
                        status=200,
                        stream=False,
                        prompt_tokens=tokens,
                        completion_tokens=tokens // 2,
                        cost_nano_usd=cost if cost is not None else (tokens * 1000 if known else 0),
                        cost_known=known,
                        duration_ms=120,
                        config_version=1,
                        usage_state=UsageState.REPORTED,
                        outcome=RequestOutcome.COMPLETED,
                        guardrail_action=guardrail[0] if guardrail else None,
                        guardrail_name=guardrail[1] if guardrail else None,
                    )
                )

            for requested, name, via_alias, via_router, tokens, count in events:
                for n in range(count):
                    add(
                        now - timedelta(minutes=5 + n),
                        requested,
                        name,
                        via_alias,
                        via_router,
                        tokens,
                        True,
                        # The guardrail column and filter: one request a guardrail rewrote.
                        guardrail=("rewritten", "e2e-pii") if requested == "use/retired" else None,
                    )
            for days_ago, name, tokens, known, *explicit in trend + rank:
                # Noon UTC, so a run at midnight cannot land two events on one day or split a bucket.
                cost = explicit[0] if explicit else None
                add(
                    (now - timedelta(days=days_ago)).replace(hour=12),
                    name,
                    name,
                    None,
                    None,
                    tokens,
                    known,
                    cost,
                )
    finally:
        await engine.dispose()


async def rollup_seeded_usage(url: str) -> None:
    """The seeds write detail rows directly; the usage reads come from the hourly rollup."""
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session, session.begin():
            now = datetime.now(UTC)
            await rebuild_rollup(session, now - timedelta(days=90), now + timedelta(days=2))
    finally:
        await engine.dispose()


async def published_versions(url: str) -> dict[str, int]:
    """Wait until every live zone's outbox is drained and its latest version is current."""
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import AsyncSession
    from lumewarp_control_plane.models import ConfigOutbox, ConfigVersion, OutboxStatus, Zone

    engine = create_async_engine(url)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            async with AsyncSession(engine) as session:
                zone_rows = list(
                    (
                        await session.execute(
                            select(Zone.id, Zone.source_revision).where(
                                Zone.archived_at.is_(None)
                            )
                        )
                    ).all()
                )
                versions: dict[str, int] = {}
                for zone, source_revision in zone_rows:
                    pending = await session.scalar(
                        select(func.count()).where(
                            ConfigOutbox.zone == zone,
                            ConfigOutbox.status == OutboxStatus.PENDING,
                        )
                    )
                    latest = (
                        await session.execute(
                            select(ConfigVersion.version, ConfigVersion.source_revision)
                            .where(ConfigVersion.zone == zone)
                            .order_by(ConfigVersion.version.desc())
                            .limit(1)
                        )
                    ).first()
                    if (
                        not pending
                        and latest is not None
                        and latest.source_revision >= source_revision
                    ):
                        versions[zone] = latest.version
                if len(versions) == len(zone_rows):
                    return versions
            await asyncio.sleep(0.05)
        raise RuntimeError("the config compiler did not drain every zone's outbox")
    finally:
        await engine.dispose()


async def seed_docs(url: str) -> None:
    """The manual's screenshots (docs-shots.spec.ts): one global org/team and catalog, two
    zones with their own upstreams, deployments, keys, gateway sessions and usage."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    api = Api()
    org = api.call("POST", "/orgs", {"name": "acme"})
    team = api.call(
        "POST",
        "/teams",
        {"name": "search", "org_id": org["id"], "model_access": "all", "max_keys_per_member": 5},
    )
    api.call(
        "PATCH", "/zones/default", {"playground_gateway_url": "https://gateway-default.example.com"}
    )
    api.call(
        "PATCH",
        "/zones/prod",
        {
            "name": "Production",
            "color": "blue",
            "playground_gateway_url": "https://gateway-prod.example.com",
        },
    )
    users = {u["email"]: u["id"] for u in api.call("GET", "/users?limit=200")["items"]}
    api.call("PUT", f"/teams/{team['id']}/members/{users[MEMBER_EMAIL]}", {"role": "member"})
    api.call("PUT", f"/teams/{team['id']}/members/{users[TEAM_ADMIN_EMAIL]}", {"role": "admin"})
    # The traffic below uses service-account keys bound to both zones.
    ingest = api.call("POST", f"/teams/{team['id']}/service-accounts", {"name": "search-ingest"})
    default_key = api.call(
        "POST",
        f"/teams/{team['id']}/keys",
        {"name": "default-ingest", "service_account_id": ingest["id"], "zone": "default"},
    )["key"]
    prod_key = api.call(
        "POST",
        f"/teams/{team['id']}/keys",
        {"name": "prod-ingest", "service_account_id": ingest["id"], "zone": "prod"},
    )["key"]
    upstream = api.call(
        "POST",
        "/upstreams",
        {
            "name": "vllm-gpu-a",
            "kind": "vllm",
            "base_url": "http://vllm-gpu-a.internal:8000/v1",
            "zone": "default",
        },
    )
    prod_upstream = api.call(
        "POST",
        "/upstreams",
        {
            "name": "vllm-gpu-a",
            "kind": "vllm",
            "base_url": "http://vllm-gpu-b.internal:8000/v1",
            "zone": "prod",
        },
    )
    prices = {
        "price_input_nano_usd_per_mtok": 200_000_000,
        "price_output_nano_usd_per_mtok": 600_000_000,
    }
    model = {
        name: api.call(
            "POST",
            "/models",
            {
                "name": name,
                "upstream_id": upstream["id"],
                "upstream_model": up_model,
                "model_type": model_type,
                **prices,
                # An embedding has no output tokens to price.
                **({"price_output_nano_usd_per_mtok": 0} if model_type == "embedding" else {}),
            },
        )
        for name, up_model, model_type in [
            ("llama-3.1-8b", "meta-llama/Llama-3.1-8B-Instruct", "llm"),
            ("qwen2.5-7b", "Qwen/Qwen2.5-7B-Instruct", "llm"),
            ("bge-m3", "BAAI/bge-m3", "embedding"),
        ]
    }
    for name, up_model in [
        ("llama-3.1-8b", "meta-llama/Llama-3.1-8B-Instruct"),
        ("qwen2.5-7b", "Qwen/Qwen2.5-7B-Instruct"),
        ("bge-m3", "BAAI/bge-m3"),
    ]:
        api.call(
            "PUT",
            f"/models/{model[name]['id']}/deployments/prod",
            {"upstream_id": prod_upstream["id"], "upstream_model": up_model},
        )
    router = api.call(
        "POST",
        "/routers",
        {
            "name": "chat",
            "strategy": "least_in_flight",
            "members": [
                {"model_id": model["llama-3.1-8b"]["id"]},
                {"model_id": model["qwen2.5-7b"]["id"]},
            ],
            "retry": {"max_attempts": 2},
        },
    )

    versions = await published_versions(url)
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session, session.begin():
            for back in range(-1, 91):
                await ensure_partition_day(session, datetime.now(UTC).date() - timedelta(days=back))
            from lumewarp_control_plane.models import InstallationAdmin, InstallationRole

            # Real-looking names in the header, and the shots user as the installation's
            # proxy_admin so admin pages are not photographed as break-glass.
            for email, display_name, shown in (
                (MEMBER_EMAIL, "Dana Lee", "dana@acme.example"),
                (TEAM_ADMIN_EMAIL, "Sam Ortiz", "sam@acme.example"),
                (SHOTS_EMAIL, "Alex Kim", "alex@acme.example"),
            ):
                user = await session.scalar(select(User).where(User.email == email))
                user.display_name, user.email = display_name, shown
            session.add(
                InstallationAdmin(
                    user_id=uuid.UUID(users[SHOTS_EMAIL]), role=InstallationRole.PROXY_ADMIN
                )
            )
            gateways = {
                "default": ["gw-a-7f3c1d2e", "gw-a-9b1e4c6a", "gw-a-2d8f5b0c"],
                "prod": ["gw-prod-6a3c2b1d"],
            }
            for zone, gateway_ids in gateways.items():
                for n, gateway_id in enumerate(gateway_ids, start=1):
                    session.add(
                        GatewaySession(
                            zone=zone,
                            gateway_id=gateway_id,
                            connected=True,
                            gateway_version="0.1.0",
                            capabilities=BUILTIN_CAPABILITIES,
                            peer=f"10.42.{10 if zone == 'default' else 20}.{10 + n}:51234",
                            acked_version=versions[zone],
                            shared_limits_enabled=True,
                            shared_limits_namespace=zone,
                            connected_at=now - timedelta(days=2, hours=n),
                            last_seen_at=datetime.now(UTC),
                        )
                    )
            await session.flush()
            for zone, gateway_ids in gateways.items():
                for gateway_id in gateway_ids:
                    session.add(
                        GatewayPlugin(
                            zone=zone,
                            gateway_id=gateway_id,
                            kind=PluginKind.LLM_MIDDLEWARE,
                            name="pii_redact",
                            digest="docspiiredact",
                            descriptor=plugin_descriptors()["pii_redact"],
                            seen_at=now,
                        )
                    )
            # Two guardrails for the Guardrails page and the Requests column: one redacting on
            # the org in both zones, one only watching the team's traffic in the default zone.
            redact = Guardrail(name="pii-redact", plugin="pii_redact", params={"action": "redact"})
            watch = Guardrail(
                name="no-contact-details",
                mode=GuardrailMode.MONITOR,
                plugin="pii_redact",
                params={"action": "deny"},
            )
            session.add_all([redact, watch])
            await session.flush()
            for zone in gateways:
                session.add(
                    GuardrailAttachment(
                        guardrail_id=redact.id, zone=zone, org_id=uuid.UUID(org["id"])
                    )
                )
            session.add(
                GuardrailAttachment(
                    guardrail_id=watch.id, zone="default", team_id=uuid.UUID(team["id"])
                )
            )
            owner = uuid.UUID(ingest["id"])
            traffic_zones = [
                ("default", default_key, "vllm-gpu-a", "gw-a-7f3c1d2e"),
                ("prod", prod_key, "vllm-gpu-a", "gw-prod-6a3c2b1d"),
            ]
            for zone, zone_key, upstream_name, gateway_id in traffic_zones:
                key = uuid.UUID(zone_key["id"])
                for day in range(14):
                    weekday = (now - timedelta(days=day)).weekday() < 5
                    for name, endpoint, requests in [
                        ("llama-3.1-8b", "chat_completions", 30 if weekday else 8),
                        ("qwen2.5-7b", "chat_completions", 18 if weekday else 5),
                        ("bge-m3", "embeddings", 40 if weekday else 10),
                    ]:
                        for n in range(requests):
                            ts = (now - timedelta(days=day)).replace(hour=9 + n % 9)
                            prompt = 600 + (n * 37) % 900
                            completion = 0 if endpoint == "embeddings" else 150 + (n * 53) % 400
                            chat = endpoint == "chat_completions"
                            guardrail = (
                                ("rewritten", "pii-redact")
                                if chat and n % 7 == 3
                                else ("monitor_denied", "no-contact-details")
                                if chat and zone == "default" and n % 11 == 5
                                else (None, None)
                            )
                            session.add(
                                UsageEvent(
                                    request_id=uuid.uuid4(),
                                    gateway_id=gateway_id,
                                    zone=zone,
                                    ts=ts,
                                    started_at=ts - timedelta(seconds=2),
                                    key_id=key,
                                    team_id=uuid.UUID(team["id"]),
                                    owner_kind=KeyOwnerKind.SERVICE_ACCOUNT,
                                    owner_id=owner,
                                    requested="chat" if endpoint == "chat_completions" else name,
                                    model=name,
                                    router="chat" if endpoint == "chat_completions" else "",
                                    upstream=upstream_name,
                                    upstream_model=model[name]["upstream_model"],
                                    fallback=False,
                                    attempts=1,
                                    model_id=uuid.UUID(model[name]["id"]),
                                    router_id=uuid.UUID(router["id"])
                                    if endpoint == "chat_completions"
                                    else None,
                                    endpoint=endpoint,
                                    status=200,
                                    stream=endpoint == "chat_completions",
                                    prompt_tokens=prompt,
                                    completion_tokens=completion,
                                    cost_nano_usd=prompt * 200 + completion * 600,
                                    cost_known=True,
                                    duration_ms=900 if completion else 80,
                                    config_version=versions[zone],
                                    usage_state=UsageState.REPORTED,
                                    outcome=RequestOutcome.COMPLETED,
                                    guardrail_action=guardrail[0],
                                    guardrail_name=guardrail[1],
                                )
                            )
    finally:
        await engine.dispose()


def wait_ready() -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{HTTP_PORT}/readyz", timeout=2):
                return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("control plane did not become ready")


def cp(*args: str, env: dict[str, str]) -> None:
    subprocess.run([sys.executable, "-m", "lumewarp_control_plane", *args], env=env, check=True)


def zone_tokens() -> dict[str, str]:
    """The zones this server declares: a zone exists because `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` is set.
    The default zone has no token in the specs' mode, so its "No gateway token" note can be checked; the
    docs mode gives it one."""
    ids = ["prod", "default"] if DOCS else ["zdev", "zk-b", *[f"zc-b{n}" for n in range(1, ZC_POOL + 1)]]
    return {
        f"LUMEWARP_GATEWAY_ZONE_{zone.upper().replace('-', '_')}_TOKEN": f"e2e-{zone}-token-0123456789abcdef0123456789"
        for zone in ids
    }


def main() -> None:
    name = f"lumewarp_test_e2e_{uuid.uuid4().hex[:12]}"
    asyncio.run(admin(f'CREATE DATABASE "{name}"'))
    url = make_url(SERVER_URL).set(database=name).render_as_string(hide_password=False)
    env = {
        **os.environ,
        "LUMEWARP_DATABASE_URL": url,
        "LUMEWARP_BREAK_GLASS_PASSWORD": BREAK_GLASS_PASSWORD,
        # incidents.spec.ts posts Alertmanager payloads with this token.
        "LUMEWARP_ALERTMANAGER_TOKEN": ALERTMANAGER_TOKEN,
        # Seals an API key or an MCP/A2A token stored through the API; a deployment sets this too.
        "LUMEWARP_ENCRYPTION_KEY": "e2e-encryption-key-0123456789abcdef",
        "LUMEWARP_DEV_MODE": "true",
        "LUMEWARP_SESSION_COOKIE_SECURE": "false",
        "LUMEWARP_METRICS_BIND": "",
        "LUMEWARP_HTTP_BIND": f"127.0.0.1:{HTTP_PORT}",
        "LUMEWARP_GRPC_BIND": f"127.0.0.1:{GRPC_PORT}",
        **zone_tokens(),
    }
    server: subprocess.Popen[bytes] | None = None
    try:
        cp("migrate", env=env)
        asyncio.run(seed_users(url))
        server = subprocess.Popen(
            [sys.executable, "-m", "lumewarp_control_plane", "serve"], env=env
        )
        wait_ready()
        if DOCS:
            asyncio.run(seed_docs(url))
        else:
            # Gateways first: plugin support must be there before a spec can open a form that
            # names a plugin. seed_usage publishes the catalogue, and its versions are later
            # than the sessions' initial ACK; the rows stay usable and no warning depends on it.
            asyncio.run(seed_gateways(url))
            asyncio.run(seed_usage(url))
        asyncio.run(rollup_seeded_usage(url))
        signal.signal(signal.SIGTERM, lambda *_: server and server.terminate())
        signal.signal(signal.SIGINT, lambda *_: server and server.terminate())
        server.wait()
    finally:
        if server and server.poll() is None:
            server.terminate()
            server.wait(timeout=10)
        asyncio.run(admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


if __name__ == "__main__":
    main()
