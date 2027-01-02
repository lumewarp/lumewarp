# Gateway settings

A Rust HTTP/1.1 gateway for OpenAI-compatible HTTP/HTTPS upstreams, including
vLLM and OpenAI. It compiles only from a protobuf config `Snapshot`
(`proto/lumewarp/config/v1/snapshot.proto`). No control plane, database, or
Python is in the request path.

Two modes are available:

- **standalone** (`--config`): read YAML at startup and convert it to a snapshot.
- **control-plane** (`--control-plane`): boot from a cached snapshot, follow the
  versioned gRPC config stream and report usage back to the control plane.

Standalone mode never contacts a control plane: it opens no config stream and has no usage
reporter.

Every YAML field is in the [Gateway YAML reference](../reference/gateway-yaml.md).

## Control-plane mode

Standalone mode (`--config`) reads the whole configuration from YAML. In
control-plane mode the gateway follows the control plane's config stream and
reports usage to the same endpoint:

```sh
# The control plane has the same secret in
# LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN. Set this variable to that value.
export LUMEWARP_GATEWAY_TOKEN='replace-with-a-random-secret-at-least-32-characters'

lumewarp \
  --control-plane http://127.0.0.1:50051 \
  --gateway-token-env LUMEWARP_GATEWAY_TOKEN \
  --state-dir /tmp/lumewarp-state \
  --zone default \
  --local-config /etc/lumewarp/local.yaml
```

The gateway reads the same secret from the variable named by `--gateway-token-env`, sends it
as `authorization: Bearer <token>` and sends `x-lumewarp-zone` on both the config stream and
usage reports. `Hello` always carries the configured zone and the process hostname. The
control plane assigns the gateway id in the first `Welcome` on each stream
(`<hostname>-<8 hex>`); reconnects get a new id and row. Usage reports use the current
assigned id, or no gateway attribution before the first `Welcome`.

### Zone tokens

A zone is declared by its control-plane environment token, never created through the API or
UI. The control plane reads `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` at startup, where `<ID>` is
the uppercase zone ID with `-` replaced by `_`, and requires at least 32 characters. It
keeps only the token's SHA-256 hash in memory. Any number of gateway processes may share one
zone token; each gateway sends it with `x-lumewarp-zone`, and its `--zone` must match the
token's zone and its cached snapshot. An archived zone keeps its token configured but
refuses handshakes with `FAILED_PRECONDITION`.

To rotate, set the same new value in the control-plane variable and in the gateway's
environment, then restart both so they load it. There is no grace period: gateways keep
serving their last good snapshots while they reconnect, and the old gateway row stays
visible for 24 hours. The Helm chart creates `<release>-gateway-tokens` with a random
48-character token per zone (`global.gatewayTokens.secretName` uses an existing Secret,
`global.gatewayTokens.zones` adds zones); Docker Compose and the plain manifests pass the
same value to both components. See [Zones](../admin/zones.md#declare-and-configure-a-zone)
for the zone UI.

Every process needs its own `--state-dir` (the directory holds that process's last good
snapshot); the control plane keys each stream by its assigned id
([protocol](../config-protocol.md#gateway-sessions)). The Helm chart runs every pod as its
own gateway. It runs the pod as UID/GID 65532 with
`fsGroup: 65532` so the mounted state directory is writable. `--local-config` is a YAML
file with only the `server:` block described below (listener, admin listener, timeouts);
upstreams, routers, teams and keys (including `server.api_keys`) are ignored in this mode.

### Flags

| Flag | Environment variable | Default | Meaning |
| --- | --- | --- | --- |
| `--config`, `-c` | `LUMEWARP_CONFIG` | required for standalone | Standalone YAML. Conflicts with every control-plane flag. |
| `--control-plane URL` | `LUMEWARP_CONTROL_PLANE` | unset | Control-plane gRPC URL (`http://` or `https://`). Enables control-plane mode and requires the three flags below. |
| `--gateway-token-env NAME` | none | required in control-plane mode | Name of the environment variable that holds the gateway token. |
| `--state-dir DIR` | none | required in control-plane mode | Directory for the last good snapshot, the usage spool and the budget ledger. It is created `0700` on the first successful persist. Keep it on persistent storage ([Usage spool](#usage-spool)). |
| `--zone ZONE` | `LUMEWARP_ZONE` | required in control-plane mode | ID of the config zone this gateway serves. Must be the gateway token's zone and match the cached snapshot. |
| `--local-config FILE` | none | unset | YAML with only `server:` listener/timeout settings. Without it the defaults from the YAML reference apply. |
| `--shared-limits-redis-url URL` | `LUMEWARP_SHARED_LIMITS_REDIS_URL` | unset | `redis://` or `rediss://` endpoint used to share rate-limit counters between gateways. Empty/unset keeps the limits per gateway. The value is never logged. |
| `--shared-limits-sync-ms MS` | `LUMEWARP_SHARED_LIMITS_SYNC_MS` | `100` | Background sync interval, 10–1000 ms; it doubles up to 1 s while a sync takes more than half of it. |
| `--shared-limits-namespace NAME` | `LUMEWARP_SHARED_LIMITS_NAMESPACE` | `--zone` in control-plane mode | Redis key namespace. Required with a URL in standalone mode; gateways share counters only when both the Redis endpoint and the namespace match. |
| `--usage-spool-dir DIR` | `LUMEWARP_USAGE_SPOOL_DIR` | `<state-dir>/usage-spool` | Directory of the [usage spool](#usage-spool), created `0700`. Control-plane mode only; standalone mode has no usage reporting and ignores it with a warning. |
| `--usage-spool-max-bytes N` | `LUMEWARP_USAGE_SPOOL_MAX_BYTES` | `1073741824` (1 GiB) | Size at which the spool drops the newest events; `0` is unlimited. |
| `--config-stream-liveness-timeout-ms MS` | `LUMEWARP_CONFIG_STREAM_LIVENESS_TIMEOUT_MS` | `0` | Fail the admin `/healthz` with 503 `config_stream_stale` after this long without proof of a live config stream; `0` disables it and standalone YAML ignores it ([Config stream liveness](#config-stream-liveness)). |

A minimal local config only needs the listeners:

```yaml
server:
  listen: 0.0.0.0:4000
  admin_listen: 0.0.0.0:9464
```

The client listener binds `0.0.0.0:4000` by default; the admin listener binds only
`127.0.0.1:9464` and stays unauthenticated, so keep it private (see the auth section).

### Commands

Without a subcommand the binary runs the server with the flags above.

| Command | What it does |
| --- | --- |
| `lumewarp plugins [--json]` | List the built-in and startup-loaded plugins with their kind and name; `--json` adds titles, schemas, digests and built-in flags. |
| `lumewarp openapi` | Print the gateway's OpenAPI document as JSON. |

The binary also accepts `--help` and `--version`.

### Environment settings

These have no flag. All are read at startup; a malformed numeric value
keeps the default.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_STREAM_IDLE_TIMEOUT_MS` | `300000` | Longest gap between two frames of an upstream response body before it is aborted; `0` disables. Overrides `server.stream_idle_timeout_ms` ([Stream idle timeout](#stream-idle-timeout)). |
| `LUMEWARP_SESSION_AFFINITY_MAX_ENTRIES` | `100000` | Upper bound on remembered session-affinity moves per process; the oldest entries are evicted first. |
| `LUMEWARP_SESSION_AFFINITY_TTL_SECONDS` | `3600` | Idle time after which a remembered session-affinity move is forgotten. |
| `LUMEWARP_ENCRYPTION_KEY` | unset | Opens upstream API keys the control plane stores sealed (`api_key_ciphertext`). Must equal the control plane's value; a sealed key that does not open is a `credential_missing` warning for that upstream: the version is ACKed and only the upstream is degraded, while a standalone YAML gateway refuses to start. Read when a snapshot is applied, never per request. |
| `LUMEWARP_GATEWAY_ID_KEY` | unset | Base64, at least 32 bytes. MACs A2A task and context ids and seals MCP sessions; identical on every gateway of the installation. Unset makes both MCP and A2A answer 503. |
| `LUMEWARP_GATEWAY_PUBLIC_URL` | unset | Absolute external base URL (http or https, no query) written into A2A agent cards. Unset makes A2A answer 503; MCP is unaffected. |
| `LUMEWARP_ROUTER_PLUGIN_DIR` | unset | Directory of WASM router-strategy components. |
| `LUMEWARP_AUTH_PLUGIN_DIR` | unset | Directory of WASM upstream-auth components. |
| `LUMEWARP_A2A_MIDDLEWARE_DIR` | unset | Directory of WASM A2A middleware components. |
| `LUMEWARP_LLM_MIDDLEWARE_DIR` | unset | Directory of WASM LLM-middleware (guardrail) components. |
| `LUMEWARP_PLUGIN_MEMORY_LIMIT_BYTES` | `1073741824` (1 GiB) | Total linear memory all plugin instances may use; each instance is capped at 32 MiB on its own. |
| `LUMEWARP_PLUGIN_SECRET_<NAME>` | unset | Any variable with this prefix is readable by an upstream-auth plugin through `secret()`; values without the prefix are not exposed. |

`RUST_LOG` controls console tracing and the OTel exporter variables are listed in
[Metrics, alerts and tracing](./observability.md#tracing-and-otlp).

### Plugins

The four directories are read once at startup; a replaced `.wasm` file needs a restart. A
directory variable that is set must name an existing directory, or the gateway refuses to
start; leave the variable of an unused kind unset. A plugin's settings are stored in the snapshot, never credentials; an
upstream-auth plugin reads its secret from `LUMEWARP_PLUGIN_SECRET_<NAME>`. See
[Gateway plugins](../plugins.md) for the component model, sandbox and timeout rules.

### Boot and readiness

- On start the gateway reads `<state-dir>/snapshot.pb`. The file starts with a
  format marker, has a trailing SHA-256, is size-capped and must carry the
  configured zone; a corrupt, truncated, wrong-zone or older-format file is
  never served and never offered as a delta base. The next full snapshot
  replaces it.
- With a valid snapshot it serves `/v1/*` immediately and connects to the
  control plane in the background. Without one it stays not ready: `/v1/*`
  returns 503 `not_ready` **before authentication**, the admin `/readyz` returns
  503, and the process never falls back to an open router.
- Control-plane mode always requires a key: with zero keys in the snapshot every
  `/v1/*` request is 401. A revoked, suspended or expired key is 401; a key over
  budget is 429 `insufficient_quota` (the control plane flips its status).
- The stream sends `Hello` with the cached version, zone and digest, then
  applies at most one update at a time: apply to a private copy, validate,
  compile, persist (`snapshot.pb.tmp` → fsync → rename → fsync directory), swap
  with ArcSwap, then ACK. A persist failure NACKs `PERSIST_FAILED` and keeps
  serving the previous version. ACK therefore means "active and durable": a
  restart boots into that version even while the control plane is down.
- Reconnects use exponential backoff from 0.5 s to 30 s with full jitter.
  `lumewarp_config_stream_connected`, `lumewarp_config_version` and
  `lumewarp_config_apply_failures_total{code}` expose the stream state.

### Config stream liveness

The control plane sends an application-level heartbeat on the config stream when the gateway
advertises `stream_heartbeat`, by default every 15 s; `Welcome.heartbeat_interval_ms` carries
the interval and `0` means this stream receives none
([protocol](../config-protocol.md#heartbeats-and-stream-liveness)). HTTP/2 keepalive alone
does not prove the control plane is alive, because an L7 proxy answers the PING.

- **Watchdog (always on, no setting).** Connecting and receiving `Welcome` must finish
  within 30 s. With a heartbeat interval greater than 0, receiving no control-plane message
  of any kind for three intervals (45 s by default) ends the session; the gateway reconnects
  with the normal backoff and keeps its ACKed version as the delta base, and like every
  reconnect it gets a new gateway id. `lumewarp_config_stream_connected` becomes `1` on
  `Welcome`. With an old control plane (interval `0`) there is no watchdog and liveness
  counts only disconnects.
- **Gauge.** `lumewarp_config_stream_last_message_timestamp_seconds` is the Unix time of the
  last control-plane message on the stream. It is absent in standalone YAML and when the
  control plane sends no heartbeats; the `LumewarpConfigStreamStale` alert fires when it is
  more than two minutes old.
- **Opt-in liveness timeout.** `--config-stream-liveness-timeout-ms` /
  `LUMEWARP_CONFIG_STREAM_LIVENESS_TIMEOUT_MS` (default `0`, off; ignored in standalone YAML)
  makes the admin listener's `/healthz` (port 9464, the probe Kubernetes runs) answer 503
  `config_stream_stale` once that long has passed without proof of a live stream. Proof is
  any control-plane message, or an established session while the control plane sends no
  heartbeats; the client listener's `/healthz` (port 4000) and `/readyz` do not change. The
  time is counted from process start, and the gateway recovers by itself when proof arrives.

  During a control-plane outage every gateway restarts once per timeout. A restart drops
  in-flight SSE, MCP and A2A streams and resets in-memory limiter, circuit-breaker and
  affinity state, although the cached config would have kept serving. That is why the
  timeout is opt-in: leave it off, or set it to 10 minutes (`600000`) or more. In Docker
  Compose it only shows on the admin `/healthz` ([Docker](./docker.md#operating-it)).

### A missing credential degrades one upstream

An upstream whose `api_key_ref` names an environment variable this gateway does not have, a
sealed key that does not open (no or wrong `LUMEWARP_ENCRYPTION_KEY`), or an MCP server or
A2A agent whose `secret_ref` cannot be resolved does not reject the snapshot. The gateway
ACKs it, applies everything else and degrades only that upstream or target; the version
carries a warning in its `Ack` (see [protocol](../config-protocol.md#credential-warnings)).
A plugin that refuses its `configure`, an invalid URL and every other fault in the snapshot
are still `INVALID_CONFIG`.

- **LLM upstream.** It is excluded from routing in every pass, health-aware or not, so a router
  skips its members on it and a fallback serves instead. It is not probed and not scraped
  for vLLM metrics, and it reports unhealthy. When every candidate of a request is excluded
  for this reason the answer is 503 `upstream_credential_missing`, not the "recovery trial"
  503 of an open circuit.
- **MCP.** A request to `POST /mcp/servers/<name>` is 503 `upstream_credential_missing`. The
  aggregate `POST /mcp` leaves the server out of `initialize`, `tools/list` and
  `prompts/list` and answers 503 for a call to one of its tools (a tool the key is not granted
  is still 403). A session opened before the credential went missing stays valid.
- **A2A.** A call is 503 with the JSON-RPC reason `CREDENTIAL_MISSING`, after the grant check
  (an agent the key may not call is still 404 `UNKNOWN_AGENT`). The agent is omitted from
  `GET /a2a` and its card is 503.

`lumewarp_upstream_credential_missing{upstream}` and
`lumewarp_target_credential_missing{kind,target}` are `1` while one is degraded; the shipped
`LumewarpCredentialMissing` alert fires after two minutes. The Gateways page lists each
gateway's warnings, and the upstream, MCP server and A2A agent pages show a badge when a
connected gateway reports one. Set the variable on every gateway of the zone, or fix the
sealed key; the next version, or a restart, clears the warning. A **standalone** YAML
gateway still refuses to start on the same fault.

### Usage reporting

Control-plane mode also enables usage reporting to the same URL with the same
token. Each finalized proxied request (including a rejection for a known key)
produces one event with a UUIDv7 `request_id`, returned to the client in the
`x-lumewarp-request-id` response header: tokens, status, config version, cost
computed from `models[].price`, the name the client called (`requested`), the
model that served it (`model`), how it got there (`alias`, `router`, `fallback`),
what the final attempt used (`upstream`, `upstream_model`) and `attempts`; see
[the table](../config-protocol.md). The control plane's
[request log](../admin/requests.md) is built from these events and stores the same
metadata, never a prompt or response.

Events are delivered at least once. They enter a bounded in-memory queue (100,000), a
writer appends them to a disk spool, and the reporter sends them from the spool every 1 s
or every 500 events; a batch counts as delivered only when the control plane accepted it.
The control plane keeps one row per `request_id`, so a replayed event is stored once. If
the queue is full when an event is produced, the event is dropped and
`lumewarp_usage_events_dropped_total` increments.

### Usage spool

The spool (`<state-dir>/usage-spool`, or `--usage-spool-dir`) makes usage survive both a
gateway restart and a long control-plane outage. Events are written to 64 MiB segment
files, fsynced about every 100 ms, and a segment is deleted once everything in it has been
accepted. A restarted gateway first sends what it finds there, in order. Only the events
produced in the last ~100 ms before a crash or power loss (those not yet fsynced) are lost.
A graceful stop writes the tail to disk and flushes for up to 5 s.

- **The state directory must be persistent.** On Kubernetes an `emptyDir` survives a
  container restart but not a rescheduled pod; use `gateway.persistence.enabled` for a claim
  per pod ([Deploy with Helm](./helm.md#state-volume)). In Docker the `gateway-state` volume
  is enough. Without persistence the spool still covers a control-plane outage, but not a lost
  pod.
- **Size.** The disk must hold `--usage-spool-max-bytes` (1 GiB by default) next to the
  snapshot and the budget ledger. When the spool reaches the limit, or the disk is full, new
  events are dropped and counted (`lumewarp_usage_spool_dropped_total{reason="full"}`). A
  damaged segment is skipped (`corrupt`), and a batch the control plane refuses as invalid is
  dropped so it cannot block the rest (`rejected`).
- **Metrics.** `lumewarp_usage_spool_bytes` and `lumewarp_usage_spool_segments` show the
  backlog, and `lumewarp_usage_queue_depth` the events not yet written. The
  `LumewarpUsageSpoolGrowing` and `LumewarpUsageSpoolDropped` alerts watch them.
- **Fatal disk errors.** If the writer cannot rotate or truncate a segment it closes the
  spool and logs an error; events then pile up in the memory queue and are dropped when it is
  full. There is no metric for this state yet: watch for the error log and a rising
  `lumewarp_usage_events_dropped_total`.

For chat/completions streams the gateway injects `stream_options.include_usage: true` when the
upstream's `stream_usage_mode` is `include_usage` (the default) and the client
did not ask for usage; the extra usage-only chunk is stripped before it reaches
the client. `passthrough` disables the injection for upstreams that do not
support it. Non-stream usage is parsed from a bounded copy of the response body.

## Shared rate limits

By default each gateway counts a key's `requests_per_minute` and
`tokens_per_minute` for itself, so N gateways allow up to N times a configured
limit. Setting `--shared-limits-redis-url` (both modes) makes the gateways that use the
same Redis and namespace share one window instead.

The request path never touches Redis. A background task every
`--shared-limits-sync-ms` sends this gateway's dirty per-minute counts (absolute
values, so a retry overwrites and never double-counts) in one pipelined script per 250
scopes, then applies the other gateways' counts to the local limiter. Only scopes whose
counters changed since the last successful sync are written; a clean scope with counts
in the current or previous minute is a read-only entry. Dirty, finite-share and
multi-gateway scopes are read every interval; a clean scope with only local counts and
one gateway is read every fifth interval (it notices a joining gateway within at most
five intervals). The gateway count of a scope comes from the gateways with a positive
rpm or tpm count in the current or previous minute; an idle scope that has no counts on
any gateway is not read. Key TTLs are set whenever a write creates a field or key and
refreshed at most every five seconds per scope. The interval doubles (up to 1 s) when a
sync takes more than half of it; only a successful sync steps it back down, and a
connect failure leaves it unchanged. A sync that finds a connect in flight waits for it
inside its own timeout. The interval must exceed the Redis round-trip time plus the
script time; measure it on the deployment's Redis.

Between two syncs a gateway may use at most `ceil(headroom / n)` of a scope's rpm
limit. `n` counts the gateways with a positive rpm count in the current or previous
minute. With one gateway the behaviour is exactly the per-gateway limiter. A window may
over-admit by about `n` requests, plus up to five sync intervals of traffic when a
gateway first joins a scope (a clean gateway refreshes its read-only view every fifth
interval).

The store layout is namespaced as `{lw:<namespace>}:<scope>:`: one hash per scope,
dimension and minute (`HSET` of the gateway's absolute count under a process-local
random instance key, separate from the control-plane-assigned gateway id, 150 s
expiry). A zero count is an `HDEL`, not a zero-valued field or key. A key created by a
write always gets its expiry immediately, so even a gateway killed in the refresh gap
leaves nothing permanent. The minute keys use the gateway's wall clock, so keep hosts
on NTP to line the windows up. A restarted process gets a new instance key, so its old
fields expire with their keys. One Redis or Valkey 6.2+ endpoint is supported
(`rediss://` for TLS); Cluster and Sentinel are not.

Redis is never on the critical path. After one second without a successful sync the
gateway falls back to counting for itself (the full local limit, not `limit / n`), so N
gateways allow up to N times the limit again; `/readyz` is unaffected. The next
successful sync resumes sharing; counts admitted during the outage stay dirty and are
written then (their minute windows expire as usual). A timed-out sync whose write did
reach Redis is harmless: the retry sends the same absolute counts and overwrites them.
An idle gateway still sends a `PING`, so it leaves fallback and does not page. The
`lumewarp_shared_limits_*` metrics and the `LumewarpSharedLimitsFallback` alert show
the state ([Observability](./observability.md)).

The same endpoint and namespace also exchange session-affinity moves for routers with
`session_affinity` (hash `{lw:<namespace>}:affinity:<router>`). That exchange runs in its
own background task on the same tick and never delays a request; without a URL each
gateway keeps its own moves and the rendezvous hash still agrees on a first pick.

The URL may carry a password: set `LUMEWARP_SHARED_LIMITS_REDIS_URL` rather than passing
`--shared-limits-redis-url`, because command-line arguments are visible in `ps`. The value
is never logged.

Measured on a local `redis:7` (Docker on WSL2), one 250-scope chunk took about 5.8 ms for
dirty counters and 4.4 ms for read-only entries (4.0 ms when the scope has only one
dimension). These are aggregate per-Redis figures, across every gateway on that Redis:
with the five-interval read cadence, 1,000 clean recently used keys cost about 35 ms of
Redis CPU per second per gateway, so four gateways with 1,000 clean keys each use about
0.14 s/s (roughly 14% of one Redis); 1,000 dirty keys per gateway cost about 0.23 s/s, so
about four gateways with that much dirty traffic saturate this host. A dedicated Redis is
faster; measure the deployment's own limit.

## Local budget guard

A key over its monthly budget is refused with 429 `insufficient_quota`. The control plane
flips the key's status when its spend crosses the budget, but that takes a usage report and a
config version. So the snapshot also carries, per budget scope (org, team, member, service
account), the budget remaining at the time the snapshot was compiled. The gateway adds up
the cost of the LLM requests it completes after that moment and refuses a key whose scope has
spent the remainder, after authentication and before routing, without consuming its rate
limit. That keeps budgets enforced while the control plane is unreachable and tightens
enforcement while it is reachable.

- Keys of one member, or of one team, share one counter per scope, as they share rate limits.
- The guard is biased to refuse early: spend is counted from three seconds before the
  snapshot's reading, so requests that completed just before may be counted twice, and a
  counter is sampled once a second. A key can therefore be refused slightly before its
  budget is really spent, never noticeably after it.
- The running totals are written once a second to `<state-dir>/budget-ledger`, so a restart
  does not forget spend. Keep the state directory persistent for this too; a missing or
  corrupt ledger is ignored with a warning.
- Without a shared-limits Redis each gateway counts only its own requests, so N gateways
  can together spend up to about N times the remainder before the control plane catches
  up.
- With `--shared-limits-redis-url` the gateways of a zone share their spend through the
  same background sync as the rate limits, at most every 250 ms (or the sync interval, if
  longer). Each gateway publishes its own running total and counts the others' spend from
  the snapshot's reading on, so a zone can overshoot by about one sync interval of spend
  per other gateway. If Redis is unreachable for a second, each gateway counts only its
  own spend again (N times) until the sync recovers.
- The ledger also records which counter in Redis is this gateway's, so a restart with the
  ledger continues it. A gateway that loses its ledger starts a new counter and its
  earlier spend in the month is counted twice: refusals come earlier, never later.
- `lumewarp_budget_guard_rejections_total{scope_kind}` counts the refusals and
  `lumewarp_budget_guard_scopes` the scopes tracked. MCP and A2A requests have no price
  and are not guarded.

## Stream idle timeout

`timeout_ms` of an upstream stops at the response headers, so an upstream that sends headers
and then goes quiet would hold the model's in-flight reservation and the client
connection forever.
The gateway therefore aborts a response body that sends nothing for
`server.stream_idle_timeout_ms` (default 300000, `0` disables) or
`LUMEWARP_STREAM_IDLE_TIMEOUT_MS`, which wins (an invalid value is logged and ignored). It
restarts whenever the gateway asks for the next frame, so it limits the upstream's gap
between frames (time a slow client takes to read does not count), not the length of a
stream, and applies to LLM response bodies, MCP responses and A2A responses. It is local to each gateway; the control plane
does not send it.

On expiry the body ends with an error (the client sees a truncated chunked response, as
for any other upstream failure after headers), the router's in-flight guard and the other
guards are released, the usage event has outcome `upstream_error` with `error_code`
`stream_idle_timeout`, and for an LLM response `lumewarp_upstream_errors_total{kind="stream"}`
increments (MCP and A2A have no upstream error counter). There is no per-upstream
override yet.

## Shutdown and current limitations

On SIGTERM (Unix) or Ctrl-C, both listeners stop accepting, active HTTP
connections begin graceful shutdown, and in-flight responses can drain for up
to `shutdown_grace_ms`. At the deadline remaining connection tasks are aborted.
In control-plane mode the config stream task is then aborted and the usage
reporter flushes what is queued for up to 5 seconds. If OTel is enabled,
exporter shutdown/flush follows; the SDK's shutdown timeout is 5 seconds.
Exporter shutdown failures only warn and do not change an otherwise successful
exit code.

For Kubernetes, set `terminationGracePeriodSeconds` **above**
`shutdown_grace_ms / 1000 + 5`, with extra margin for scheduling and any lifecycle
hooks. The default drain alone is 25 seconds; a 30-second pod grace period leaves
no margin when an exporter stalls. Also override the default loopback admin bind
if Prometheus scrapes from outside the pod.

Listener and timeout settings are read at startup and do not change without a
restart; in control-plane mode only the config snapshot is hot-swapped. The
gateway does not yet implement:

- canary or percentage config rollout; publishing and rollback are whole-zone
  versions driven by the control plane;
- TPOT metrics; JWT/mTLS client authentication;
- a per-upstream stream idle timeout (the gateway-wide timeout is described above);
- client TLS termination (terminate it in front of the gateway).

In-flight streams are never cut by a budget. Usage events are lost only when the bounded
queue or the spool is full, or in the ~100 ms before a crash. Without a shared Redis, rate
limits and the local budget guard are per gateway (see above).

MCP and A2A are served on the same listener: `POST /mcp`, `POST /mcp/servers/<name>`,
`POST /a2a/<agent>`, the agent-card endpoint and `GET /a2a`. They authenticate only
`X-Lumewarp-Key`, read the snapshot, and need `LUMEWARP_GATEWAY_ID_KEY` (both) and
`LUMEWARP_GATEWAY_PUBLIC_URL` (A2A). Their settings, routes and the four WASM plugin
directories are documented in [gateway plugins](../plugins.md).

See the [architecture](../architecture.md) for planned capabilities, not a
statement that those features ship today.
