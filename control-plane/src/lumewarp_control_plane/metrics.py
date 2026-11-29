"""Prometheus metrics of the control plane.

Every app owns one `Metrics` (a dedicated `CollectorRegistry`, never prometheus_client's
global one), exposed by `serve` on its own listener (`LUMEWARP_METRICS_BIND`), never on the
admin API port. Labels are bounded enums only: no API key, user, team or gateway ids
(CLAUDE.md rule 5). Counters are incremented after the transaction that makes the event
real has committed.

Code that is called without an app (unit tests, CLI helpers) gets `DISCARD`, a `Metrics`
nobody scrapes.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import Counter as _Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    start_http_server,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from wsgiref.simple_server import WSGIServer

    from lumewarp_control_plane.db import SessionFactory

log = logging.getLogger(__name__)
# No `*_created` series: they double the series count and nothing here uses them.
disable_created_metrics()

# How often the DB-backed gauges (outbox backlog, latest config version) are refreshed. A
# scrape never queries the database.
DB_GAUGE_INTERVAL_SECONDS = 5.0
COMPILE_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
# Every `suspended_reason` a key can get when it leaves the active state.
KEY_SUSPEND_REASONS = ("owner_removed", "owner_deactivated", "admin", "owner")
# Why a reported MCP definition was not stored (a bounded label set, never the data).
CATALOG_DISCARD_REASONS = (
    "unknown_target",
    "stale_id",
    "stale_version",
    "hash_mismatch",
    "invalid",
    "pending_limit",
    "definition_limit",
    "report_limit",
)
# What a stored definition became; "known" means the exact hash was already there.
CATALOG_DEFINITION_RESULTS = ("approved", "pending", "known")
# `session.info` key for key suspensions made in a transaction, counted on commit.
_SUSPENDED_INFO_KEY = "lumewarp.keys_suspended"
# Partition operations that can fail; a bounded label set.
PARTITION_OPERATIONS = ("startup", "maintain", "late_event")


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        r = self.registry
        self.break_glass_logins = Counter(
            "lumewarp_cp_break_glass_logins",
            "Emergency password login attempts.",
            ["result"],
            registry=r,
        )
        for result in ("success", "failure", "rate_limited"):
            self.break_glass_logins.labels(result)
        self.compile_duration = Histogram(
            "lumewarp_cp_compile_duration_seconds",
            "Duration of compiling and validating a config snapshot.",
            buckets=COMPILE_BUCKETS,
            registry=r,
        )
        self.compile_failures = Counter(
            "lumewarp_cp_compile_failures",
            "Config compilations that failed (previous version stays current).",
            registry=r,
        )
        self.config_version = Gauge(
            "lumewarp_cp_config_version",
            "Latest published config version of each zone.",
            ["zone"],
            registry=r,
        )
        self.outbox_pending = Gauge(
            "lumewarp_cp_outbox_pending",
            "Pending config outbox entries per zone (refreshed every few seconds).",
            ["zone"],
            registry=r,
        )
        self.gateway_sessions = Gauge(
            "lumewarp_cp_gateway_sessions",
            "Connected gateway config-stream sessions per zone, one per gateway process.",
            ["zone"],
            registry=r,
        )
        self.gateway_acks = Counter(
            "lumewarp_cp_gateway_acks",
            "Config update replies from gateways.",
            ["result"],
            registry=r,
        )
        self.gateway_plugins_ignored = Counter(
            "lumewarp_cp_gateway_plugins_ignored",
            "Hello entries ignored, by plugin kind: over the per-kind limit or invalid names.",
            ["kind"],
            registry=r,
        )
        self.catalog_definitions = Counter(
            "lumewarp_cp_mcp_catalog_definitions",
            "MCP definitions stored from catalog reports and discovery, by outcome.",
            ["result"],
            registry=r,
        )
        self.catalog_discarded = Counter(
            "lumewarp_cp_mcp_catalog_discarded",
            "MCP definition reports discarded, by reason.",
            ["reason"],
            registry=r,
        )
        self.agent_cards = Counter(
            "lumewarp_cp_a2a_agent_cards",
            "A2A agent cards recorded from gateway reports.",
            ["result"],
            registry=r,
        )
        self.definition_reviews = Counter(
            "lumewarp_cp_mcp_definition_reviews",
            "MCP definition review decisions made by administrators.",
            ["action"],
            registry=r,
        )
        self.mcp_discover = Counter(
            "lumewarp_cp_mcp_discover_requests",
            "Discover-now calls against an MCP server, by outcome.",
            ["result"],
            registry=r,
        )
        # The user-facing MCP server (`/mcp`, api_mcp/). `method` is a bounded JSON-RPC method
        # set (API_MCP_METHODS), toolset and kind come from the fixed tool table: never a tool
        # name, user or token.
        self.api_mcp_requests = Counter(
            "lumewarp_cp_api_mcp_requests",
            "HTTP requests to the control plane's MCP endpoint, by JSON-RPC method and outcome.",
            ["method", "outcome"],
            registry=r,
        )
        self.api_mcp_tool_calls = Counter(
            "lumewarp_cp_api_mcp_tool_calls",
            "MCP tool calls, by toolset, read/write kind and outcome.",
            ["toolset", "kind", "outcome"],
            registry=r,
        )
        self.usage_ingested = Counter(
            "lumewarp_cp_usage_events_ingested",
            "Usage events accepted (committed) from gateway reports.",
            registry=r,
        )
        self.usage_skipped = Counter(
            "lumewarp_cp_usage_events_skipped",
            "Usage events skipped by per-event validation.",
            ["reason"],
            registry=r,
        )
        self.usage_partitions = Gauge(
            "lumewarp_cp_usage_partitions",
            "Current number of daily usage_events partitions.",
            registry=r,
        )
        self.usage_partitions_created = Counter(
            "lumewarp_cp_usage_partitions_created_total",
            "Daily usage_events partitions created (startup, daily or on demand).",
            registry=r,
        )
        self.usage_partitions_dropped = Counter(
            "lumewarp_cp_usage_partitions_dropped_total",
            "Daily usage_events partitions dropped by retention.",
            registry=r,
        )
        self.usage_partition_errors = Counter(
            "lumewarp_cp_usage_partitions_errors_total",
            "Partition maintenance failures, by operation.",
            ["operation"],
            registry=r,
        )
        self.usage_partition_late_events = Counter(
            "lumewarp_cp_usage_partitions_late_events_dropped_total",
            "Late usage events older than retention, dropped instead of stored.",
            registry=r,
        )
        self.authz_checks = Counter(
            "lumewarp_cp_authz_checks",
            "Authorization backend relation checks by decision.",
            ["backend", "decision"],
            registry=r,
        )
        self.keys_suspended = Counter(
            "lumewarp_cp_keys_suspended",
            "API keys moved from active to suspended.",
            ["reason"],
            registry=r,
        )
        self.key_reconcile_last_success = Gauge(
            "lumewarp_cp_key_reconcile_last_success_timestamp_seconds",
            "Unix time of the key reconciler's last fully successful step (0 = never).",
            registry=r,
        )
        self.key_writes = Counter(
            "lumewarp_cp_key_writes",
            "Self-service key writes by operation and result.",
            ["operation", "result"],
            registry=r,
        )
        for result in ("ack", "nack"):
            self.gateway_acks.labels(result)
        for reason in KEY_SUSPEND_REASONS:
            self.keys_suspended.labels(reason)
        for operation in ("create", "rotate"):
            for result in ("success", "rate_limited"):
                self.key_writes.labels(operation, result)
        for result in CATALOG_DEFINITION_RESULTS:
            self.catalog_definitions.labels(result)
        for reason in CATALOG_DISCARD_REASONS:
            self.catalog_discarded.labels(reason)
        for result in ("stored", "discarded"):
            self.agent_cards.labels(result)
        for action in ("approve", "reject"):
            self.definition_reviews.labels(action)
        for result in ("ok", "failed"):
            self.mcp_discover.labels(result)
        for operation in PARTITION_OPERATIONS:
            self.usage_partition_errors.labels(operation)

    def init_authz_backend(self, backend: str) -> None:
        """Export zero series for a backend so rate() works from the first check."""
        for decision in ("allow", "deny", "error"):
            self.authz_checks.labels(backend, decision)

    def record_authz(self, backend: str, decisions: Mapping[str, int]) -> None:
        for decision, n in decisions.items():
            if n:
                self.authz_checks.labels(backend, decision).inc(n)

    def record_usage(self, accepted: int, skipped: Mapping[str, int]) -> None:
        if accepted:
            self.usage_ingested.inc(accepted)
        for reason, n in skipped.items():
            if n:
                self.usage_skipped.labels(reason).inc(n)

    def record_catalog(self, results: Mapping[str, int], discarded: Mapping[str, int]) -> None:
        """Count stored definitions by outcome and discarded reports by reason."""
        for result, n in results.items():
            if n:
                self.catalog_definitions.labels(result).inc(n)
        for reason, n in discarded.items():
            if n:
                self.catalog_discarded.labels(reason).inc(n)

    def record_suspended(self, reason: str, n: int = 1) -> None:
        if n:
            self.keys_suspended.labels(reason).inc(n)

    def count_committed_suspensions(self, session: AsyncSession) -> None:
        """Count suspensions noted with `note_suspended`; call after the commit."""
        noted = session.info.pop(_SUSPENDED_INFO_KEY, None)
        for reason, n in (noted or {}).items():
            self.record_suspended(reason, n)

    def value(self, name: str, labels: Mapping[str, str] | None = None) -> float:
        """Current sample value (0 if absent); for tests and debugging."""
        return self.registry.get_sample_value(name, dict(labels or {})) or 0.0


def note_suspended(session: AsyncSession, reason: str, n: int = 1) -> None:
    """Remember `n` active->suspended key transitions made in `session`'s transaction."""
    if n:
        noted: _Counter[str] = session.info.setdefault(_SUSPENDED_INFO_KEY, _Counter())
        noted[reason] += n


DISCARD = Metrics()


# --------------------------------------------------------------------------- DB gauges


async def refresh_db_gauges(metrics: Metrics, session_factory: SessionFactory) -> None:
    """One bounded refresh per zone: pending outbox rows and the latest version."""
    from lumewarp_control_plane.models import ConfigOutbox, ConfigVersion, OutboxStatus, Zone

    async with session_factory() as session:
        zones = list((await session.scalars(select(Zone.id))).all())
        pending = dict(
            (
                await session.execute(
                    select(ConfigOutbox.zone, func.count())
                    .where(ConfigOutbox.status == OutboxStatus.PENDING)
                    .group_by(ConfigOutbox.zone)
                )
            ).all()
        )
        latest = dict(
            (
                await session.execute(
                    select(ConfigVersion.zone, func.max(ConfigVersion.version)).group_by(
                        ConfigVersion.zone
                    )
                )
            ).all()
        )
    for zone in zones:
        metrics.outbox_pending.labels(zone=zone).set(pending.get(zone, 0))
        if latest.get(zone) is not None:
            metrics.config_version.labels(zone=zone).set(latest[zone])


async def run_db_gauges(
    metrics: Metrics,
    session_factory: SessionFactory,
    stop: asyncio.Event,
    *,
    interval_seconds: float = DB_GAUGE_INTERVAL_SECONDS,
) -> None:
    """Refresh the DB-backed gauges every `interval_seconds` until `stop` is set."""
    while not stop.is_set():
        try:
            await refresh_db_gauges(metrics, session_factory)
        except Exception:
            log.warning("metrics: refreshing database gauges failed", exc_info=True)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            pass


# --------------------------------------------------------------------------- listener


class MetricsServer:
    """prometheus_client's threaded HTTP exposition server for one registry."""

    def __init__(self, server: WSGIServer, thread: threading.Thread) -> None:
        self._server = server
        self._thread = thread

    @property
    def port(self) -> int:
        return self._server.server_port

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def start_metrics_server(metrics: Metrics, host: str, port: int) -> MetricsServer:
    """Serve the text exposition format on host:port (any path). Raises OSError on bind."""
    server, thread = start_http_server(port, addr=host, registry=metrics.registry)
    return MetricsServer(server, thread)
