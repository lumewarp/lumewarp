"""Authenticated gateway gRPC services and per-stream config synchronization.

Config/usage wire semantics are normative in ``docs/config-protocol.md``. The registry is
process-local for coordination; ``gateway_sessions`` is a status mirror, never session truth.
A zone authenticates with one fixed token (``LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN``) plus
``x-lumewarp-zone`` metadata; every stream is a new gateway whose id the control plane
assigns in the first ``Welcome``. Quarantine is per zone: every gateway receives the same
snapshot, so a version one gateway rejected is not sent to any gateway in the zone.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import logging
import re
import time
import uuid
from collections import Counter, OrderedDict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lumewarp_control_plane._proto.lumewarp.config.v1 import (
    config_service_pb2,
    config_service_pb2_grpc,
    snapshot_pb2,
)
from lumewarp_control_plane._proto.lumewarp.usage.v1 import usage_pb2, usage_pb2_grpc
from lumewarp_control_plane.compiler.plugins import (
    NormalizedHello,
    ReportedPlugin,
    normalize_hello,
    replace_gateway_plugins,
)
from lumewarp_control_plane.db import SessionFactory
from lumewarp_control_plane.ids import new_gateway_id, uuid7, valid_gateway_id
from lumewarp_control_plane.mcp import catalog_ingest
from lumewarp_control_plane.metrics import DISCARD, Metrics
from lumewarp_control_plane.models import (
    ConfigOutbox,
    ConfigVersion,
    GatewayQuarantine,
    GatewaySession,
    OutboxStatus,
    Zone,
)
from lumewarp_control_plane.security import parse_bearer
from lumewarp_control_plane.settings import Settings
from lumewarp_control_plane.usage import InvalidUsageBatch, ingest
from lumewarp_control_plane.zones import ensure_zones

log = logging.getLogger(__name__)
# Fallback only: in-process publishes wake streams via SessionRegistry.notify_published.
# Each poll reads version metadata, never payloads.
_PUBLISH_POLL_SECONDS = 2.0
_SNAPSHOT_CACHE_ENTRIES = 4
_UPDATE_CACHE_ENTRIES = 8
_RETRY_INITIAL_SECONDS = 1.0
_RETRY_MAX_SECONDS = 60.0
_GRPC_HARD_MESSAGE_LIMIT = 64 * 1024 * 1024
# The gateway pings its config stream every 30 s, idle or not (docs/config-protocol.md). gRPC
# core's server default accepts a ping without data only every 5 min and answers repeats with
# GOAWAY "too_many_pings", which reset the stream every few minutes; accept every 10 s.
_KEEPALIVE_MIN_PING_INTERVAL_MS = 10_000
# Our own pings notice a gateway that vanished without closing its stream.
_KEEPALIVE_TIME_MS = 60_000
_KEEPALIVE_TIMEOUT_MS = 20_000


@dataclass(frozen=True)
class GatewayIdentity:
    """What a zone token authenticates: its zone, never a gateway id."""

    zone: str


_identity_var: contextvars.ContextVar[GatewayIdentity | None] = contextvars.ContextVar(
    "lumewarp_gateway_identity", default=None
)


def _identity() -> GatewayIdentity | None:
    return _identity_var.get()


# How long a probe waits for the saved configuration to be published and applied.
PROBE_CONFIG_WAIT_SECONDS = 5.0
PROBE_CONFIG_POLL_SECONDS = 0.1


class ProbeUnavailable(Exception):
    """No connected gateway of the zone can run the probe (capability, plugin or
    `list_models` support)."""


class ProbeConfigPending(Exception):
    """The zone's saved configuration is not published, or no capable gateway applied it."""


class ProbeTimeout(Exception):
    """The chosen gateway did not answer a probe in time."""


class ProbeGatewayGone(Exception):
    """The gateway's stream ended while its probe was outstanding."""


class _GatewayAuthInterceptor(grpc.aio.ServerInterceptor):
    """Authenticate only the gateway protocol services; standard health RPCs stay open."""

    def __init__(self, settings: Settings, session_factory: SessionFactory) -> None:
        self.settings = settings
        self.session_factory = session_factory

    async def _authenticate(self, context) -> GatewayIdentity:
        metadata = context.invocation_metadata() or ()
        authorizations = [item.value for item in metadata if item.key.lower() == "authorization"]
        zones = [item.value for item in metadata if item.key.lower() == "x-lumewarp-zone"]
        token = parse_bearer(authorizations[0]) if len(authorizations) == 1 else None
        zone = zones[0] if len(zones) == 1 else None
        # Unknown zone and wrong token are one answer, so this does not reveal which zones
        # exist to a caller without a credential.
        expected = self.settings.gateway_zone_tokens.get(zone) if zone is not None else None
        if (
            token is None
            or expected is None
            or not hmac.compare_digest(expected, hashlib.sha256(token.encode()).digest())
        ):
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "invalid gateway credentials")
        async with self.session_factory() as session:
            row = (
                await session.execute(select(Zone.id, Zone.archived_at).where(Zone.id == zone))
            ).one_or_none()
        if row is None:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "invalid gateway credentials")
        if row.archived_at is not None:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, "zone is archived")
        return GatewayIdentity(zone=zone)

    async def intercept_service(self, continuation, handler_call_details):
        handler = await continuation(handler_call_details)
        if handler is None or not handler_call_details.method.startswith(
            ("/lumewarp.config.v1.ConfigService/", "/lumewarp.usage.v1.UsageService/")
        ):
            return handler

        if handler.request_streaming and handler.response_streaming:

            async def stream_stream(request_iterator, context):
                identity = await self._authenticate(context)
                marker = _identity_var.set(identity)
                try:
                    async for response in handler.stream_stream(request_iterator, context):
                        yield response
                finally:
                    _identity_var.reset(marker)

            return grpc.stream_stream_rpc_method_handler(
                stream_stream,
                request_deserializer=handler.request_deserializer,
                response_serializer=handler.response_serializer,
            )

        if handler.request_streaming:

            async def stream_unary(request_iterator, context):
                identity = await self._authenticate(context)
                marker = _identity_var.set(identity)
                try:
                    return await handler.stream_unary(request_iterator, context)
                finally:
                    _identity_var.reset(marker)

            return grpc.stream_unary_rpc_method_handler(
                stream_unary,
                request_deserializer=handler.request_deserializer,
                response_serializer=handler.response_serializer,
            )

        if handler.response_streaming:

            async def unary_stream(request, context):
                identity = await self._authenticate(context)
                marker = _identity_var.set(identity)
                try:
                    async for response in handler.unary_stream(request, context):
                        yield response
                finally:
                    _identity_var.reset(marker)

            return grpc.unary_stream_rpc_method_handler(
                unary_stream,
                request_deserializer=handler.request_deserializer,
                response_serializer=handler.response_serializer,
            )

        async def unary_unary(request, context):
            identity = await self._authenticate(context)
            marker = _identity_var.set(identity)
            try:
                return await handler.unary_unary(request, context)
            finally:
                _identity_var.reset(marker)

        return grpc.unary_unary_rpc_method_handler(
            unary_unary,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )


@dataclass
class _PendingUpdate:
    message: config_service_pb2.ConfigUpdate
    version: int
    digest: bytes
    sent_at: float
    retry_at: float | None = None
    retry_delay: float = _RETRY_INITIAL_SECONDS


# HealthReport bounds: upstream names are at most 200 characters, catalog names 400.
_MAX_HEALTH_ENTRIES = 10_000
_MAX_UPSTREAM_NAME = 200
_MAX_MODEL_NAME = 400

# ConfigWarning / Hello.visible_env bounds. Gateway data is untrusted: excess entries and
# malformed names are dropped, never a reason to end the stream. `name` is
# `<target>:<entity name>` (proto comment), so an upstream, MCP server and A2A agent of
# the same name stay apart.
_MAX_CONFIG_WARNINGS = 200
_MAX_WARNING_NAME = 256
_MAX_WARNING_REASON = 500
_MAX_VISIBLE_ENV = 100
_WARNING_KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,199}")


def _config_warnings(warnings) -> list[dict[str, str]]:
    """At most `_MAX_CONFIG_WARNINGS` well-formed warnings; the rest is dropped."""
    out: list[dict[str, str]] = []
    for warning in warnings:
        if len(out) >= _MAX_CONFIG_WARNINGS:
            break
        kind = warning.kind
        name = warning.name[:_MAX_WARNING_NAME]
        if not _WARNING_KIND.fullmatch(kind) or not name:
            continue
        out.append(
            {
                "kind": kind,
                "name": name,
                "reason": warning.reason[:_MAX_WARNING_REASON],
            }
        )
    return out


def _visible_env(names) -> list[str]:
    """At most `_MAX_VISIBLE_ENV` distinct env var names, in the gateway's order."""
    out: list[str] = []
    seen: set[str] = set()
    for name in names:
        if len(out) >= _MAX_VISIBLE_ENV:
            break
        if not _ENV_NAME.fullmatch(name) or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


@dataclass
class _StreamState:
    identity: GatewayIdentity
    # Assigned by the control plane at handshake: one stream, its own status row.
    gateway_id: str
    session_id: uuid.UUID
    hello_version: int
    hello_digest: bytes
    gateway_version: str
    capabilities: list[str]
    peer: str | None
    connected_at: datetime
    shared_limits_enabled: bool = False
    shared_limits_namespace: str = ""
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    # Last version the gateway reported or ACKed; status only, never a delta base by itself.
    # It is only mirrored once the Hello version is verified or the first ACK arrives (F7).
    acked_version: int = 0
    # (version, digest) the gateway is known to hold with this control plane's content: the
    # Hello's version once its digest is verified, then each ACKed version. None means the
    # next update must be full (no Hello match, BASE_MISMATCH, or a full not yet ACKed).
    base: tuple[int, bytes] | None = None
    hello_checked: bool = False
    # True once the Hello's digest matched a stored version: only then is `hello_version` a
    # version this control plane can vouch for, and only then may it be shown as ACKed.
    hello_verified: bool = False
    pending: _PendingUpdate | None = None
    # Versions any gateway in this zone rejected. Nothing is sent while the desired version
    # is in here; a newer publish is tried again.
    quarantined_versions: set[int] = field(default_factory=set)
    last_nack_version: int | None = None
    last_nack_code: str | None = None
    last_nack_reason: str | None = None
    upstream_health: dict[str, bool] = field(default_factory=dict)
    model_health: dict[str, bool] = field(default_factory=dict)
    # Hello.warnings, then replaced by every ACK with the warnings of the version served.
    config_warnings: list[dict[str, str]] = field(default_factory=list)
    visible_env: list[str] = field(default_factory=list)
    # ProbeRequests waiting for this stream; drained by the Stream loop. A deque, not an
    # asyncio queue: both sides run on the same event loop and the stream's wake event is
    # what drives the send.
    probe_requests: deque[config_service_pb2.ProbeRequest] = field(default_factory=deque)
    # request_id -> future the HTTP call awaits. Resolved by ProbeResult or stream end.
    pending_probes: dict[str, asyncio.Future[config_service_pb2.ProbeResult]] = field(
        default_factory=dict
    )
    # Set when the stream must end.
    closed: tuple[grpc.StatusCode, str] | None = None

    @property
    def zone(self) -> str:
        return self.identity.zone

    @property
    def key(self) -> tuple[str, str]:
        return (self.identity.zone, self.gateway_id)

    def close(self, code: grpc.StatusCode, details: str) -> None:
        if self.closed is None:
            self.closed = (code, details)
        self.wake.set()


_UpdateKey = tuple[str, int, bytes, tuple[int, bytes] | None]


class SessionRegistry:
    """Track one active ACK/pending state machine per ``(zone, gateway_id)``.

    Every stream is a new gateway id, so a key never holds two streams. Quarantine is per
    zone: every gateway receives the same snapshot, so one rejection withholds the version
    from all of them. It also caches parsed snapshots and built updates keyed by
    ``(zone, version, digest)`` (plus the delta base), so N gateways moving between the same
    versions cost one payload load and one diff.
    """

    def __init__(
        self, session_factory: SessionFactory | None = None, metrics: Metrics = DISCARD
    ) -> None:
        self.session_factory = session_factory
        self.metrics = metrics
        self._sessions: dict[tuple[str, str], _StreamState] = {}
        # Zone-wide quarantine learned in this process, by zone. It closes the window
        # between a NACK and the row a connecting Hello reads: the version is added here
        # before its transaction commits, and `stream` merges it under `_lock`.
        self._quarantines: dict[str, set[int]] = {}
        self._lock = asyncio.Lock()
        self._build_lock = asyncio.Lock()
        self._snapshots: OrderedDict[tuple[str, int, bytes], snapshot_pb2.Snapshot] = OrderedDict()
        self._updates: OrderedDict[_UpdateKey, config_service_pb2.ConfigUpdate] = OrderedDict()
        self._last_session_id = uuid.UUID(int=0)
        # Zones with a published gateway-session gauge sample; a zone whose last
        # session left is set back to 0 instead of keeping a stale count.
        self._gauge_zones: set[str] = set()

    def _publish_session_gauge(self) -> None:
        counts = Counter(state.zone for state in self._sessions.values())
        for zone in self._gauge_zones | set(counts):
            self.metrics.gateway_sessions.labels(zone=zone).set(counts.get(zone, 0))
        self._gauge_zones = set(counts)

    def _next_session_id(self, previous: uuid.UUID | None) -> uuid.UUID:
        """Later than any session seen, as `_mirror`'s fence needs: two UUIDv7 in one
        millisecond are in random order, and the wall clock can step back.
        """
        floor = max(self._last_session_id, previous or self._last_session_id)
        candidate = uuid7()
        if candidate <= floor:
            candidate = uuid.UUID(int=floor.int + 1)
        self._last_session_id = candidate
        return candidate

    def notify_published(self, zone: str, version: int) -> None:
        """Wake all live streams in the changed zone; polling covers missed notifications."""
        for state in tuple(self._sessions.values()):
            if state.zone == zone:
                state.wake.set()

    def quarantine(self, zone: str, version: int) -> None:
        """Every live gateway in this zone skips `version` from now on.

        The caller persists it in the same transaction as the gateway row it mirrors
        (`_mirror(quarantine=...)`), so a gateway that connects later starts with it too.
        The in-process set is also merged into a Hello that is still being read when this
        runs, before its transaction could have seen the row.
        """
        self._quarantines.setdefault(zone, set()).add(version)
        for state in tuple(self._sessions.values()):
            if state.zone == zone:
                state.quarantined_versions.add(version)

    async def probe(
        self,
        zone: str,
        upstream: str,
        model: str = "",
        *,
        plugin: str | None = None,
        list_models: bool = False,
        timeout_seconds: float = 15.0,
    ) -> tuple[str, config_service_pb2.ProbeResult]:
        """Run one control-plane probe through a connected gateway of `zone`.

        The gateway must advertise `upstream_probe`, `auth:<plugin>` when the upstream uses
        a WASM auth plugin, and `upstream_models` for a `list_models` probe. Returns the
        assigned gateway id and the result. The registry is process-local, so on a
        multi-replica control plane only gateways connected to this process are candidates.

        A gateway probes the snapshot it serves, so the probe first waits, at most
        PROBE_CONFIG_WAIT_SECONDS, until what was saved before this call is published and a
        candidate has applied it. Otherwise the old configuration would be tested and its
        result kept as the new one's.

        Raises ProbeUnavailable when no candidate exists, ProbeConfigPending when that wait
        runs out, ProbeTimeout when the answer does not arrive in `timeout_seconds`, and
        ProbeGatewayGone when the stream ends first.
        """
        required = ["upstream_probe"]
        if plugin is not None:
            required.append(f"auth:{plugin}")
        if list_models:
            required.append("upstream_models")
        loop = asyncio.get_running_loop()
        request_id = uuid.uuid4().hex
        self._probe_candidates(zone, required)  # Refuse at once when no gateway can ever answer.
        deadline = loop.time() + PROBE_CONFIG_WAIT_SECONDS
        version = await self._published_version(zone, deadline)
        while True:
            async with self._lock:
                candidates = self._probe_candidates(zone, required)
                state = next(
                    (item for item in candidates if item.base and item.base[0] >= version),
                    None if version else candidates[0],
                )
                if state is not None:
                    future: asyncio.Future[config_service_pb2.ProbeResult] = loop.create_future()
                    self._queue_probe(state, request_id, future, upstream, model, list_models)
                    break
            if loop.time() >= deadline:
                raise ProbeConfigPending(
                    f"no capable gateway in zone {zone!r} has applied the saved configuration"
                    f" (version {version}) yet; test again in a moment"
                )
            await asyncio.sleep(PROBE_CONFIG_POLL_SECONDS)
        gateway_id = state.gateway_id
        try:
            return gateway_id, await asyncio.wait_for(future, timeout_seconds)
        except TimeoutError:
            raise ProbeTimeout(f"gateway {gateway_id} did not answer the probe in time") from None
        finally:
            async with self._lock:
                if state.pending_probes.get(request_id) is future:
                    del state.pending_probes[request_id]

    def _probe_candidates(self, zone: str, required: list[str]) -> list[_StreamState]:
        """Open streams of the zone with every capability, newest first; never empty."""
        live = [
            item
            for item in reversed(tuple(self._sessions.values()))
            if item.zone == zone and item.closed is None
        ]
        capable = [item for item in live if set(required) <= set(item.capabilities)]
        if capable:
            return capable
        if any(set(required) - set(item.capabilities) == {"upstream_models"} for item in live):
            raise ProbeUnavailable(
                f"a connected gateway of zone {zone!r} answers probes but is too old to list"
                " models: it does not advertise upstream_models"
            )
        raise ProbeUnavailable(
            f"no connected gateway in zone {zone!r} advertises " + " and ".join(required)
        )

    @staticmethod
    def _queue_probe(
        state: _StreamState,
        request_id: str,
        future: asyncio.Future[config_service_pb2.ProbeResult],
        upstream: str,
        model: str,
        list_models: bool,
    ) -> None:
        state.pending_probes[request_id] = future
        state.probe_requests.append(
            config_service_pb2.ProbeRequest(
                request_id=request_id, upstream=upstream, model=model, list_models=list_models
            )
        )
        state.wake.set()

    async def _published_version(self, zone: str, deadline: float) -> int:
        """The zone's current version, once every change saved before this call is in it.

        Judged by the outbox, not by `config_versions.source_revision`: a change that
        compiles to the same content is done without a new version. 0 = nothing published.
        """
        if self.session_factory is None:
            return 0
        revision: int | None = None
        while True:
            async with self.session_factory() as session:
                if revision is None:
                    revision = await session.scalar(
                        select(Zone.source_revision).where(Zone.id == zone)
                    )
                    revision = revision or 0
                # Newest request first: a later successful compile covers an earlier failure.
                request = (
                    await session.execute(
                        select(ConfigOutbox.status, ConfigOutbox.source_revision)
                        .where(ConfigOutbox.zone == zone, ConfigOutbox.source_revision <= revision)
                        .order_by(ConfigOutbox.source_revision.desc(), ConfigOutbox.id.desc())
                        .limit(1)
                    )
                ).first()
                latest = (
                    await session.execute(
                        select(ConfigVersion.version, ConfigVersion.source_revision)
                        .where(ConfigVersion.zone == zone)
                        .order_by(ConfigVersion.version.desc())
                        .limit(1)
                    )
                ).first()
            covered = latest is not None and latest.source_revision >= revision
            if covered or request is None or request.status == OutboxStatus.DONE:
                return latest.version if latest is not None else 0
            if request.status == OutboxStatus.FAILED:
                raise ProbeConfigPending(
                    f"the saved configuration of zone {zone!r} did not compile, so its gateways"
                    " still serve the previous version"
                )
            if asyncio.get_running_loop().time() >= deadline:
                raise ProbeConfigPending(
                    f"the saved configuration of zone {zone!r} is not published yet; test again"
                    " in a moment"
                )
            await asyncio.sleep(PROBE_CONFIG_POLL_SECONDS)

    async def _assign_gateway_id(self, zone: str, hostname: str) -> str:
        """A fresh id for one stream, retried if a row of the zone already has it."""
        while True:
            candidate = new_gateway_id(hostname)
            if self.session_factory is None:
                return candidate
            async with self.session_factory() as session:
                if await session.get(GatewaySession, (zone, candidate)) is None:
                    return candidate

    async def _snapshot(
        self,
        session: AsyncSession,
        zone: str,
        version: int,
        digest: bytes,
        max_bytes: int,
    ) -> snapshot_pb2.Snapshot | None:
        """Parsed payload of a version, or None once it has been compacted."""
        key = (zone, version, digest)
        cached = self._snapshots.get(key)
        if cached is not None:
            self._snapshots.move_to_end(key)
            return cached
        row = (
            await session.execute(
                select(ConfigVersion.payload, ConfigVersion.digest).where(
                    ConfigVersion.zone == zone, ConfigVersion.version == version
                )
            )
        ).one_or_none()
        if row is None or row.payload is None:
            return None
        if row.digest != digest:
            raise RuntimeError("config version digest changed while building an update")
        if len(row.payload) > max_bytes:
            raise RuntimeError("published config snapshot exceeds configured byte limit")
        snapshot = snapshot_pb2.Snapshot.FromString(row.payload)
        if snapshot.version != version or snapshot.zone != zone:
            raise RuntimeError("stored config version payload metadata is inconsistent")
        self._snapshots[key] = snapshot
        while len(self._snapshots) > _SNAPSHOT_CACHE_ENTRIES:
            self._snapshots.popitem(last=False)
        return snapshot

    async def build_update(
        self,
        session: AsyncSession,
        settings: Settings,
        zone: str,
        version: int,
        digest: bytes,
        base: tuple[int, bytes] | None,
    ) -> config_service_pb2.ConfigUpdate:
        """Full (``base is None``) or delta update to ``version``, carrying its digest."""
        key: _UpdateKey = (zone, version, digest, base)
        async with self._build_lock:
            cached = self._updates.get(key)
            if cached is not None:
                self._updates.move_to_end(key)
                return cached
            max_bytes = min(settings.max_snapshot_bytes, _GRPC_HARD_MESSAGE_LIMIT)
            target = await self._snapshot(session, zone, version, digest, max_bytes)
            if target is None:
                raise RuntimeError("latest config version payload has been compacted")
            base_snapshot = None
            if base is not None:
                base_snapshot = await self._snapshot(session, zone, *base, max_bytes)
            if base_snapshot is None:
                # A base compacted after the retention check also lands here.
                key = (zone, version, digest, None)
                cached = self._updates.get(key)
                if cached is not None:
                    return cached
                update = config_service_pb2.ConfigUpdate(full=target, target_digest=digest)
            else:
                # C3 owns this semantic diff.
                from lumewarp_control_plane.compiler import diff

                update = config_service_pb2.ConfigUpdate(
                    delta=diff(base_snapshot, target), target_digest=digest
                )
            if update.ByteSize() > min(settings.grpc_max_message_bytes, _GRPC_HARD_MESSAGE_LIMIT):
                raise RuntimeError("config update exceeds configured gRPC message limit")
            self._updates[key] = update
            while len(self._updates) > _UPDATE_CACHE_ENTRIES:
                self._updates.popitem(last=False)
            return update

    async def _mirror(
        self,
        state: _StreamState,
        *,
        disconnected: bool = False,
        reported: list[ReportedPlugin] | None = None,
        quarantine: int | None = None,
    ) -> None:
        """Upsert the status row of this gateway unless a newer session owns it. With
        `reported`, also replace the gateway's descriptors in the same transaction, under the
        row lock the upsert took, so a stale Hello never overwrites them and readers never see
        half a Hello. With `quarantine`, also record a zone-wide quarantine: a version one
        gateway rejected is withheld from every gateway of the zone.
        """
        if self.session_factory is None:
            return
        now = datetime.now(UTC)
        pending = state.pending
        # A version is only known to be the control plane's content once the Hello digest was
        # verified or an ACK arrived; a fresh gateway claims 0 and that must not read as
        # "applied version 0" (F7).
        acked = (
            state.acked_version
            if state.acked_version <= 2**63 - 1
            and (state.hello_verified or state.acked_version != state.hello_version)
            else None
        )
        values = {
            "zone": state.zone,
            "gateway_id": state.gateway_id,
            "session_id": state.session_id,
            "connected": not disconnected,
            "gateway_version": state.gateway_version[:100],
            "capabilities": state.capabilities,
            "peer": (state.peer or "")[:200] or None,
            "hello_have_version": state.hello_version if state.hello_version <= 2**63 - 1 else None,
            "acked_version": acked,
            "pending_version": pending.version if pending else None,
            "last_nack_version": state.last_nack_version,
            "last_nack_code": state.last_nack_code,
            "last_nack_reason": state.last_nack_reason,
            "shared_limits_enabled": state.shared_limits_enabled,
            "shared_limits_namespace": state.shared_limits_namespace,
            "connected_at": state.connected_at,
            "disconnected_at": now if disconnected else None,
            "last_seen_at": now,
            "upstream_health": state.upstream_health,
            "model_health": state.model_health,
            "config_warnings": state.config_warnings,
            "visible_env": state.visible_env,
        }
        stmt = pg_insert(GatewaySession).values(**values)
        updates = {
            key: getattr(stmt.excluded, key) for key in values if key not in ("zone", "gateway_id")
        }
        # A replaced stream must not overwrite the newer connection's status row on exit.
        # Session ids are UUIDv7 (time-ordered), so a newer session may take over the row
        # of an older one while an older session can never overwrite a newer one.
        stmt = stmt.on_conflict_do_update(
            index_elements=[GatewaySession.zone, GatewaySession.gateway_id],
            set_=updates,
            where=GatewaySession.session_id <= stmt.excluded.session_id,
        )
        async with self.session_factory() as session, session.begin():
            if quarantine is not None:
                record = pg_insert(GatewayQuarantine).values(
                    zone=state.zone,
                    quarantined_version=quarantine,
                    updated_at=now,
                )
                await session.execute(
                    record.on_conflict_do_update(
                        index_elements=[GatewayQuarantine.zone],
                        set_={
                            "quarantined_version": func.greatest(
                                GatewayQuarantine.quarantined_version,
                                record.excluded.quarantined_version,
                            ),
                            "updated_at": now,
                        },
                    )
                )
            owner = await session.scalar(stmt.returning(GatewaySession.session_id))
            if owner is None or reported is None:
                return
            try:
                # Descriptors only inform the API: failing here must not cost the status row
                # or the stream. A connected gateway's presence still comes from that row.
                async with session.begin_nested():
                    await replace_gateway_plugins(
                        session,
                        state.zone,
                        state.gateway_id,
                        reported,
                        now,
                    )
            except Exception:
                log.exception(
                    "could not store the plugins of gateway %s/%s",
                    state.zone,
                    state.gateway_id,
                )

    async def _normalize_hello(self, hello: config_service_pb2.Hello) -> NormalizedHello:
        """Off the event loop: its size is up to the gateway. No failure may end the stream;
        unreadable, the stream keeps no capabilities or plugins from it.
        """
        try:
            normalized = await asyncio.to_thread(normalize_hello, hello)
        except Exception:
            log.exception("could not read a gateway Hello's plugins")
            return NormalizedHello(capabilities=[], plugins=None)
        for kind, count in normalized.ignored.items():
            self.metrics.gateway_plugins_ignored.labels(kind).inc(count)
            log.warning(
                "gateway from host %s: ignored %d %s entries of its Hello",
                hello.hostname[:200],
                count,
                kind,
            )
        return normalized

    @asynccontextmanager
    async def stream(
        self,
        identity: GatewayIdentity,
        hello: config_service_pb2.Hello,
        peer: str | None,
    ) -> AsyncIterator[_StreamState]:
        quarantine: set[int] = set()
        # NACKs this process knows about, even ones whose transaction is not visible to the
        # row read below; merged again under `_lock` when the session registers.
        quarantine.update(self._quarantines.get(identity.zone, ()))
        if self.session_factory is not None:
            async with self.session_factory() as session:
                # Zone-wide: every gateway receives the same snapshot, so one rejection
                # withholds the version from all of them.
                quarantined = await session.scalar(
                    select(GatewayQuarantine.quarantined_version).where(
                        GatewayQuarantine.zone == identity.zone
                    )
                )
                if quarantined is not None:
                    quarantine.add(quarantined)
        # Every stream is a new gateway, so there is no previous row to resume from.
        gateway_id = await self._assign_gateway_id(identity.zone, hello.hostname)
        session_id = self._next_session_id(None)
        normalized = await self._normalize_hello(hello)
        state = _StreamState(
            identity=identity,
            gateway_id=gateway_id,
            session_id=session_id,
            hello_version=hello.have_version,
            hello_digest=bytes(hello.have_digest),
            gateway_version=hello.gateway_version,
            capabilities=normalized.capabilities,
            peer=peer,
            connected_at=datetime.now(UTC),
            shared_limits_enabled=hello.shared_limits.enabled,
            shared_limits_namespace=hello.shared_limits.namespace[:200],
            acked_version=hello.have_version,
            quarantined_versions=quarantine,
            config_warnings=_config_warnings(hello.warnings),
            visible_env=_visible_env(hello.visible_env),
        )
        async with self._lock:
            # A NACK that lands while this Hello is being read (after the row above was
            # loaded, before this session is registered) is not in that row: merge the
            # in-process quarantine here, under the lock that registers the session. Without
            # it this gateway could be sent a version another gateway already rejected.
            state.quarantined_versions.update(self._quarantines.get(state.zone, ()))
            # The 32-bit random suffix colliding with a stream only now registering.
            while state.key in self._sessions:
                state.gateway_id = new_gateway_id(hello.hostname)
            key = state.key
            self._sessions[key] = state
            self._publish_session_gauge()
        try:
            await self._mirror(state, reported=normalized.plugins)
            yield state
        finally:
            async with self._lock:
                if self._sessions.get(key) is state:
                    self._sessions.pop(key, None)
                self._publish_session_gauge()
            # A probe in flight on a stream that ended can never be answered. Resolve it
            # instead of leaving its HTTP call waiting for the full timeout.
            for future in state.pending_probes.values():
                if not future.done():
                    future.set_exception(
                        ProbeGatewayGone(f"gateway {state.gateway_id} disconnected")
                    )
            state.pending_probes.clear()
            await self._mirror(state, disconnected=True)


async def _desired_update(
    state: _StreamState,
    settings: Settings,
    session_factory: SessionFactory,
    registry: SessionRegistry,
) -> config_service_pb2.ConfigUpdate | None:
    """Pick the next update for an idle session from version metadata; payloads are only
    loaded (through the registry cache) when an update is actually sent."""
    if state.pending is not None or state.closed is not None:
        return None
    async with session_factory() as session:
        latest = (
            await session.execute(
                select(ConfigVersion.version, ConfigVersion.digest)
                .where(ConfigVersion.zone == state.zone)
                .order_by(ConfigVersion.version.desc())
                .limit(1)
            )
        ).one_or_none()
        if latest is None:
            return None
        version, digest = latest.version, bytes(latest.digest)
        if version in state.quarantined_versions:
            return None
        if not state.hello_checked:
            # The Hello version is a delta base only if it is this zone's content: same
            # zone, not ahead of us (restore from backup) and the digest we stored for it.
            state.hello_checked = True
            if 0 < state.hello_version <= version and state.hello_digest:
                stored = await session.scalar(
                    select(ConfigVersion.digest).where(
                        ConfigVersion.zone == state.zone,
                        ConfigVersion.version == state.hello_version,
                    )
                )
                if stored is not None and bytes(stored) == state.hello_digest:
                    state.base = (state.hello_version, state.hello_digest)
                    state.hello_verified = True
                    # The row was mirrored before this check; an up-to-date gateway gets no
                    # update, so show its verified version now instead of never.
                    await registry._mirror(state)
        base = state.base
        if base == (version, digest):
            return None
        if base is not None and base[0] < version:
            row = (
                await session.execute(
                    select(ConfigVersion.digest, ConfigVersion.compacted_at).where(
                        ConfigVersion.zone == state.zone, ConfigVersion.version == base[0]
                    )
                )
            ).one_or_none()
            if row is None or row.compacted_at is not None or bytes(row.digest) != base[1]:
                base = None
        else:
            base = None
        update = await registry.build_update(session, settings, state.zone, version, digest, base)
        if state.closed is not None or state.pending is not None:
            return None
        state.pending = _PendingUpdate(
            message=update, version=version, digest=digest, sent_at=time.monotonic()
        )
        if update.WhichOneof("update") == "full":
            # A NACKed full is never followed by a delta: no base until this one is ACKed.
            state.base = None
    await registry._mirror(state)
    return update


class _ConfigService(config_service_pb2_grpc.ConfigServiceServicer):
    def __init__(
        self,
        settings: Settings,
        session_factory: SessionFactory,
        registry: SessionRegistry,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.registry = registry

    async def Stream(self, request_iterator, context):
        identity = _identity()
        if identity is None:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "invalid gateway credentials")
        try:
            first = await anext(request_iterator)
        except StopAsyncIteration:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Hello is required")
        if first.WhichOneof("msg") != "hello":
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "first message must be Hello")
        hello = first.hello
        # The metadata zone is the credential's zone; a mismatched Hello would serve one
        # zone's catalog under another on-disk label.
        if hello.zone != identity.zone:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "Hello.zone does not match x-lumewarp-zone",
            )

        async with self.registry.stream(identity, hello, peer_address(context.peer())) as state:
            heartbeat_seconds = (
                self.settings.grpc_heartbeat_seconds
                if self.settings.grpc_heartbeat_seconds > 0
                and "stream_heartbeat" in state.capabilities
                else 0.0
            )
            heartbeat_interval_ms = (
                max(1, round(heartbeat_seconds * 1000)) if heartbeat_seconds > 0 else 0
            )
            yield config_service_pb2.ConfigUpdate(
                welcome=config_service_pb2.Welcome(
                    gateway_id=state.gateway_id,
                    heartbeat_interval_ms=heartbeat_interval_ms,
                )
            )
            next_heartbeat_at = (
                time.monotonic() + heartbeat_seconds if heartbeat_seconds > 0 else None
            )
            update = await _desired_update(
                state, self.settings, self.session_factory, self.registry
            )
            if update is not None:
                yield update
            request_task = asyncio.create_task(anext(request_iterator))
            wake_task = None
            try:
                while True:
                    if state.closed is not None:
                        await context.abort(*state.closed)
                    # One-off probes are independent of the config ACK state machine.
                    while state.probe_requests:
                        yield config_service_pb2.ConfigUpdate(probe=state.probe_requests.popleft())
                    # Application-level liveness tick; independent of the ACK state machine
                    # and checked on every iteration so frequent gateway messages cannot
                    # starve it.
                    if next_heartbeat_at is not None and time.monotonic() >= next_heartbeat_at:
                        next_heartbeat_at = time.monotonic() + heartbeat_seconds
                        yield config_service_pb2.ConfigUpdate(
                            heartbeat=config_service_pb2.Heartbeat()
                        )
                    if wake_task is None:
                        wake_task = asyncio.create_task(state.wake.wait())
                    pending = state.pending
                    now = time.monotonic()
                    deadlines = [_PUBLISH_POLL_SECONDS]
                    if next_heartbeat_at is not None:
                        deadlines.append(max(0.0, next_heartbeat_at - now))
                    if pending is not None:
                        if pending.retry_at is not None:
                            deadlines.append(max(0.0, pending.retry_at - now))
                        else:
                            deadlines.append(
                                max(
                                    0.0,
                                    self.settings.ack_timeout_seconds - (now - pending.sent_at),
                                )
                            )
                    done, _ = await asyncio.wait(
                        (request_task, wake_task),
                        timeout=min(deadlines),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if state.closed is not None:
                        await context.abort(*state.closed)

                    if request_task in done:
                        try:
                            incoming = request_task.result()
                        except StopAsyncIteration:
                            return
                        request_task = asyncio.create_task(anext(request_iterator))
                        await self._handle_reply(state, incoming, context)
                        update = await _desired_update(
                            state, self.settings, self.session_factory, self.registry
                        )
                        if update is not None:
                            yield update
                        continue

                    if wake_task in done:
                        state.wake.clear()
                        wake_task = None
                    now = time.monotonic()
                    pending = state.pending
                    if pending is not None:
                        if pending.retry_at is not None and now >= pending.retry_at:
                            pending.retry_at = None
                            pending.sent_at = now
                            await self.registry._mirror(state)
                            yield pending.message
                        elif (
                            pending.retry_at is None
                            and now - pending.sent_at >= self.settings.ack_timeout_seconds
                        ):
                            await context.abort(
                                grpc.StatusCode.DEADLINE_EXCEEDED,
                                "config update ACK timeout",
                            )
                    else:
                        # Polling is deliberate: it recovers even when the compiler could
                        # not reach this process to deliver an in-memory wake-up.
                        update = await _desired_update(
                            state, self.settings, self.session_factory, self.registry
                        )
                        if update is not None:
                            yield update
            finally:
                request_task.cancel()
                if wake_task is not None:
                    wake_task.cancel()
                await asyncio.gather(
                    request_task,
                    *(tuple([wake_task]) if wake_task is not None else ()),
                    return_exceptions=True,
                )

    async def _handle_reply(self, state: _StreamState, incoming, context) -> None:
        kind = incoming.WhichOneof("msg")
        if kind == "health":
            upstreams, models = incoming.health.upstreams, incoming.health.models
            if (
                len(upstreams) + len(models) > _MAX_HEALTH_ENTRIES
                or any(not 0 < len(u.name) <= _MAX_UPSTREAM_NAME for u in upstreams)
                or any(not 0 < len(m.name) <= _MAX_MODEL_NAME for m in models)
            ):
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "invalid health report")
            upstream_health = {u.name: u.healthy for u in upstreams}
            model_health = {m.name: m.healthy for m in models}
            if (upstream_health, model_health) != (state.upstream_health, state.model_health):
                state.upstream_health = upstream_health
                state.model_health = model_health
                await self.registry._mirror(state)
            return
        if kind == "catalog":
            await self._ingest_catalog(state, incoming.catalog)
            return
        if kind == "probe_result":
            # A late answer for a timed-out or cancelled probe is ignored; the request id
            # only ever matches a future this stream created.
            result = incoming.probe_result
            future = state.pending_probes.get(result.request_id)
            if future is not None and not future.done():
                future.set_result(result)
            return
        if kind == "hello":
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Hello may only be sent once")
        pending = state.pending
        if pending is None or kind not in ("ack", "nack"):
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT, "ACK/NACK without a pending update"
            )
        reply = getattr(incoming, kind)
        if reply.version != pending.version:
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "ACK/NACK version does not match pending update",
            )
        if kind == "ack":
            self.registry.metrics.gateway_acks.labels("ack").inc()
            state.acked_version = pending.version
            state.base = (pending.version, pending.digest)
            # The ACK names the warnings of the version now served; the previous version's
            # warnings must not outlive it.
            state.config_warnings = _config_warnings(reply.warnings)
            if "config_warnings" in state.capabilities:
                # Hello listed the names for the snapshot served at connect time; the
                # ACKed version may reference others (or Hello had no snapshot at all).
                state.visible_env = _visible_env(reply.visible_env)
            state.pending = None
            state.last_nack_version = None
            state.last_nack_code = None
            state.last_nack_reason = None
            await self.registry._mirror(state)
            return

        code = reply.code
        reasons = {
            config_service_pb2.NACK_CODE_BASE_MISMATCH: "base mismatch",
            config_service_pb2.NACK_CODE_INVALID_CONFIG: "invalid config",
            config_service_pb2.NACK_CODE_UNSUPPORTED_FEATURE: "unsupported feature",
            config_service_pb2.NACK_CODE_PERSIST_FAILED: "persist failed",
        }
        if code not in reasons:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "unknown NACK code")
        self.registry.metrics.gateway_acks.labels("nack").inc()
        state.last_nack_version = pending.version
        state.last_nack_code = config_service_pb2.NackCode.Name(code)
        state.last_nack_reason = reasons[code]
        if code == config_service_pb2.NACK_CODE_BASE_MISMATCH:
            state.acked_version = reply.have_version
            state.base = None
            state.pending = None
        elif code == config_service_pb2.NACK_CODE_INVALID_CONFIG:
            # The gateway keeps its previous version, so a delta base (if any) still holds;
            # after a NACKed full, base is already None. Every gateway of the zone skips
            # the version: they all receive the same snapshot, so it is invalid for all.
            self.registry.quarantine(state.zone, pending.version)
            state.pending = None
            await self.registry._mirror(state, quarantine=pending.version)
            return
        elif code == config_service_pb2.NACK_CODE_UNSUPPORTED_FEATURE:
            # A missing plugin or capability is this gateway's own: only this stream skips
            # the version, and the other gateways of the zone still receive it.
            state.quarantined_versions.add(pending.version)
            state.pending = None
            await self.registry._mirror(state)
            return
        else:
            pending.retry_at = time.monotonic() + pending.retry_delay
            pending.retry_delay = min(pending.retry_delay * 2, _RETRY_MAX_SECONDS)
        await self.registry._mirror(state)

    async def _ingest_catalog(self, state: _StreamState, report) -> None:
        """What the gateway observed at an MCP server or A2A agent. Unlike a HealthReport a
        report adds to earlier ones, and it is never a reply to an update.

        Every bound is applied per item by `catalog_ingest`: an oversized or malformed
        definition, or a card error longer than the 500-byte contract, is dropped and
        counted. A report is never a reason to abort the stream — one broken upstream must
        not cost a gateway its other reports (or its snapshot).
        """
        async with self.session_factory() as session, session.begin():
            result = await catalog_ingest.ingest_report(
                session, state.gateway_id, report, zone=state.zone
            )
        # After the commit, so the counters never run ahead of the rows.
        self.registry.metrics.record_catalog(result.counts(), result.discarded)
        if result.cards:
            self.registry.metrics.agent_cards.labels("stored").inc(result.cards)


class _UsageService(usage_pb2_grpc.UsageServiceServicer):
    def __init__(
        self, settings: Settings, session_factory: SessionFactory, metrics: Metrics = DISCARD
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.metrics = metrics

    async def Report(self, request, context):
        identity = _identity()
        if identity is None:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "invalid gateway credentials")
        # The zone token authenticates; attribution is the id Welcome assigned to the
        # reporting process, empty for events served before any handshake.
        if request.gateway_id and not valid_gateway_id(request.gateway_id):
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "ReportRequest.gateway_id must be empty or 1..100 of [A-Za-z0-9._-]",
            )
        skipped: Counter[str] = Counter()
        try:
            async with self.session_factory() as session, session.begin():
                accepted = await ingest(
                    session,
                    request.gateway_id,
                    request.events,
                    zone=identity.zone,
                    max_batch_events=self.settings.max_usage_batch_events,
                    skipped=skipped,
                )
        except InvalidUsageBatch as exc:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        # Committed: a retried report after a failed commit is not double counted.
        self.metrics.record_usage(accepted, skipped)
        return usage_pb2.ReportResponse(accepted=accepted)


async def serve(
    settings: Settings, session_factory: SessionFactory, metrics: Metrics = DISCARD
) -> grpc.aio.Server:
    """Start ConfigService, UsageService and gRPC health with symmetric 64 MiB limits.

    If TLS cert and key are configured the listener uses TLS; otherwise it is plaintext and
    must be protected by a trusted local proxy/mesh. The returned server exposes its registry
    as ``server.session_registry`` (useful for publish wakeups) and its selected ephemeral
    port as ``server.bound_port`` when grpc_bind uses port 0.
    """
    if bool(settings.grpc_tls_cert_file) != bool(settings.grpc_tls_key_file):
        raise ValueError("both gRPC TLS certificate and private key must be configured")
    message_limit = min(settings.grpc_max_message_bytes, _GRPC_HARD_MESSAGE_LIMIT)
    if message_limit <= 0:
        raise ValueError("gRPC message limit must be positive")
    options = (
        ("grpc.max_send_message_length", message_limit),
        ("grpc.max_receive_message_length", message_limit),
        ("grpc.keepalive_permit_without_calls", 1),
        ("grpc.http2.min_ping_interval_without_data_ms", _KEEPALIVE_MIN_PING_INTERVAL_MS),
        ("grpc.keepalive_time_ms", _KEEPALIVE_TIME_MS),
        ("grpc.keepalive_timeout_ms", _KEEPALIVE_TIMEOUT_MS),
    )
    registry = SessionRegistry(session_factory, metrics)
    server = grpc.aio.server(
        options=options,
        interceptors=(_GatewayAuthInterceptor(settings, session_factory),),
    )
    config_service_pb2_grpc.add_ConfigServiceServicer_to_server(
        _ConfigService(settings, session_factory, registry), server
    )
    usage_pb2_grpc.add_UsageServiceServicer_to_server(
        _UsageService(settings, session_factory, metrics), server
    )
    health_servicer = health.aio.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    await health_servicer.set("", health_pb2.HealthCheckResponse.SERVING)
    await health_servicer.set(
        "lumewarp.config.v1.ConfigService", health_pb2.HealthCheckResponse.SERVING
    )
    await health_servicer.set(
        "lumewarp.usage.v1.UsageService", health_pb2.HealthCheckResponse.SERVING
    )

    if settings.grpc_tls_cert_file:
        with open(settings.grpc_tls_key_file, "rb") as key_file:
            private_key = key_file.read()
        with open(settings.grpc_tls_cert_file, "rb") as cert_file:
            certificate_chain = cert_file.read()
        credentials = grpc.ssl_server_credentials(((private_key, certificate_chain),))
        bound_port = server.add_secure_port(settings.grpc_bind, credentials)
    else:
        bound_port = server.add_insecure_port(settings.grpc_bind)
    if bound_port == 0:
        raise OSError(f"could not bind gRPC listener to {settings.grpc_bind}")
    # Every zone named by an env token has its row before the first handshake can arrive;
    # the app lifespan also does this, which covers a `serve` embedder (tests included).
    await ensure_zones(session_factory, settings)
    # One control-plane instance serves every zone. Its process-local registry starts
    # empty, so any connected mirror belongs to a previous process (possibly crashed).
    # Commit before accepting streams; stale mirrors must not pin payloads indefinitely.
    async with session_factory() as session, session.begin():
        await session.execute(
            update(GatewaySession)
            .where(GatewaySession.connected.is_(True))
            .values(connected=False, disconnected_at=func.now())
        )
    await server.start()
    # grpc.aio.Server currently permits attributes; keep a side table fallback for future
    # implementations that use slots.
    try:
        server.session_registry = registry
        server.bound_port = bound_port
    except AttributeError:
        _server_registries[id(server)] = registry
        _server_ports[id(server)] = bound_port
    return server


_server_registries: dict[int, SessionRegistry] = {}
_server_ports: dict[int, int] = {}


def registry_for(server: grpc.aio.Server) -> SessionRegistry | None:
    """Return the registry attached by ``serve`` for compiler wake-up wiring."""
    return getattr(server, "session_registry", _server_registries.get(id(server)))


def bound_port(server: grpc.aio.Server) -> int | None:
    """Return the port selected by ``serve`` when grpc_bind used port 0."""
    return getattr(server, "bound_port", _server_ports.get(id(server)))


def peer_address(peer: str | None) -> str | None:
    """`ipv4:10.0.0.1:5000` / `ipv6:[::1]:5000` from gRPC as the bare address and port;
    other forms (`unix:...`) stay as they are."""
    if not peer:
        return None
    for prefix in ("ipv4:", "ipv6:"):
        if peer.startswith(prefix):
            return peer[len(prefix) :]
    return peer
