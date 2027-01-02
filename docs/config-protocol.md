# Config stream protocol

Normative rules for `lumewarp.config.v1.ConfigService` and `lumewarp.usage.v1.UsageService`. The proto files are the wire contract; this document is the behavioural contract both sides are tested against.

## Terms

- **Zone**: one configuration and traffic boundary in an installation (`Snapshot.zone`). It is independent of orgs, teams and users. A gateway process is configured for exactly one zone and never applies or boots from a snapshot of another zone.
- **Version**: strictly increasing within a zone. Every published version has an immutable, complete `Snapshot` payload stored by the control plane.
- **Desired version**: the latest published version for a zone.
- **ACKed version**: per gateway (one process, one stream), the last version it confirmed.

`Snapshot.zone` identifies the configuration boundary. Both RPCs authenticate with
`authorization: Bearer <token>` and identify the zone with `x-lumewarp-zone`. The token is
the fixed value configured for that zone on the control plane; the gateway sends the same
zone in `Hello.zone` on every stream, even when it has no cached snapshot. A mismatch
between `Hello.zone` and the metadata fails with `FAILED_PRECONDITION`. An unknown zone or
wrong token fails with `PERMISSION_DENIED` and the same message; an archived zone fails
with `FAILED_PRECONDITION`.

## Control plane: publishing

1. Every source mutation and its audit row commit in one DB transaction with recompile outbox rows. A zone-bound mutation writes one zone's outbox; a hierarchy-wide mutation writes one row per live zone under the hierarchy advisory lock and advances their source revisions together.
2. One compiler task iterates live zones. Each zone is compiled, validated and stored as `config_versions(zone, version, payload, digest, source_revision, created_at)` in its own transaction under its own publish advisory lock. A compile failure leaves that zone's previous version current and marks its outbox row failed; it never publishes a partial snapshot or blocks other zones.
3. A later compile always sees a later source revision; a slower, older compile must not publish after a newer one (check `source_revision` under the lock).
4. Rollback is installation-wide, even when it is started from a version list for one zone. It restores upstreams, global models, per-zone model deployments, aliases, routers, MCP servers and A2A agents by id from the selected version's `catalog_state`, then compiles and publishes a new version for every live zone using each zone's own deployments and targets. Grants are not restored; deleted MCP/A2A targets absent from the state are archived rather than deleted, so their definitions and grants survive. Reviewed definition states are not part of the state: a rollback never re-decides a definition. API keys, teams, limits and statuses come from current source state, so a revoked key cannot be revived. Restored routers and targets meet today's plugin rules; an upstream auth plugin is restored as stored, so a gateway lacking it NACKs its zone's version.
5. Retention: keep the latest version, the last 50 versions and anything referenced by a connected session; older payloads may be compacted. A gateway whose base was compacted gets a full snapshot.
6. Limits: a snapshot larger than 64 MiB or with more than 200k keys fails compilation. gRPC max message size is 64 MiB on both sides.

## Session state machine

```mermaid
sequenceDiagram
  participant GW as Gateway
  participant CP as Control plane

  GW->>CP: Hello {have_version, zone, hostname, supported_capabilities, plugins, plugin_abi, shared_limits, warnings, visible_env}
  Note over CP: Authenticate zone token & x-lumewarp-zone;<br/>assign gateway_id
  CP-->>GW: Welcome {gateway_id, heartbeat_interval_ms}
  CP-->>GW: ConfigUpdate: full(desired) or delta(have_version -> desired)
  Note over GW: Apply privately, validate, persist, ArcSwap
  alt Accepted (active and durable)
    GW->>CP: Ack {version, warnings, visible_env}
  else Rejected or persist failed
    GW->>CP: Nack {version, code, have_version, reason}
  end
  CP-->>GW: Next update (only after Ack/Nack of previous)
  CP-->>GW: ConfigUpdate: heartbeat (every heartbeat_interval_ms; never ACKed)
```

- **At most one un-ACKed update per session.** If several versions are published while one is pending, the next update goes straight from the session's ACKed version to the current desired version (delta if the base is retained, otherwise full).
- Besides updates, the control plane may send a `ProbeRequest` on the same stream. It is not a configuration version and is never ACKed or NACKed ([Probes from the control plane](#probes-from-the-control-plane)). It also sends `ConfigUpdate.heartbeat` on streams whose gateway advertises `stream_heartbeat`, which is likewise never ACKed or NACKed ([Heartbeats and stream liveness](#heartbeats-and-stream-liveness)).
- The base of a delta is always the session's ACKed version (or Hello.have_version before the first ACK) — never a global "last sent" version.
- `Welcome` is the first message on every accepted stream and carries the control-plane-assigned gateway id and `heartbeat_interval_ms` (`0` = no heartbeats on this stream). The first config update follows it. A delta is sent only when `Hello.zone` matches the authenticated metadata zone, `have_version` is retained there, `have_version <= desired` and `Hello.have_digest` equals that zone's stored digest for `have_version`; otherwise full. Until the first ACK after a full, the session has **no** delta base (a NACKed full is never followed by a delta).
- Digest = `config_versions.digest` (sha256 of the control plane's serialized payload). It is sent as `ConfigUpdate.target_digest`; the gateway treats it as opaque, persists it with the snapshot and echoes it in `Hello.have_digest` (serialization is not byte-identical across languages, so the gateway never recomputes it). `have_version > desired` (control plane restored from backup) → full.

- `Hello.plugins` lists a `PluginDescriptor` per plugin the gateway has: built-ins and the WASM components loaded from its four plugin directories at startup. A descriptor carries the kind (`router-strategy`, `upstream-auth`, `a2a-middleware`, `llm-middleware`), name, title, description, `builtin`, the params JSON Schema, the router-only `uses_weight`/`needs`/member schema, the component's `wasm_sha256` (empty for built-ins) and a `digest` that changes whenever any other field does. `Hello.plugin_abi` is the WIT package major version the gateway hosts (1). The list is untrusted and only informs the API and UI, which validate writes against its schemas: nothing in it can end the stream, and it does not gate snapshots, which `supported_capabilities` and the gateway's own `configure` still do. [Gateway plugins](plugins.md) has the manifest and schema rules.
  - Normalized off the event loop: at most 128 plugins per kind per gateway, descriptors first, then that kind's capabilities, names matching `^[a-z][a-z0-9_]{0,62}$`; each schema capped at 16 KiB and restricted to a subset, or dropped. The rest is ignored, logged and counted in `lumewarp_cp_gateway_plugins_ignored_total`. Other capabilities are capped at 64, of at most 128 characters each. The session's stored capabilities list every kept plugin.
  - The status row and the stored descriptors change in one transaction, under that row's lock, and only for the session owning the row. Every accepted stream has its own assigned id and row, so reconnects do not replace the prior stream's row. A reader sees one Hello, never parts of two.
  - A Hello supplies the capabilities and plugin descriptors for its stream's row. A disconnected row remains for 24 hours and is then deleted with its plugin reports. A connected gateway has what its Hello lists; a disconnected row retains its last report.
- `Ack.warnings` lists the `ConfigWarning { kind, name, reason }` the gateway accepted with that version (see [Credential warnings](#credential-warnings)); an empty list clears the previous version's warnings. A warning is not a NACK: the version is active.
- `Ack.visible_env` carries the same environment-variable name list as `Hello.visible_env` for the snapshot this `Ack` just activated, replacing the list from `Hello` (a gateway that booted without a cached snapshot sends an empty `Hello.visible_env` and populates `Ack.visible_env` on its first full snapshot).
- ACK/NACK must name the session's pending version; anything else is a protocol error and the control plane closes the stream.
- NACK handling:
  - `BASE_MISMATCH` → send full(desired).
  - `INVALID_CONFIG` → quarantine that version for the whole zone: no gateway in it is sent the version, and a gateway connecting later starts with the quarantine. Do not resend it; send again only when a newer version is published. Surface it in gateway status and metrics. A gateway that had already been sent the version before the NACK may still ACK it and keeps it until the next version; quarantine applies from the NACK on.
  - `UNSUPPORTED_FEATURE` → only this gateway skips the version; the other gateways in the zone still receive it. It keeps its previous config and NACKs each later version that needs the missing plugin or capability. Surface it on that gateway's row.
  - `PERSIST_FAILED` → retry the same version with exponential backoff (1 s → 60 s).
- ACK timeout: 30 s, then the control plane closes the stream; the gateway reconnects with backoff (0.5 s → 30 s, full jitter).
- Keepalive: the gateway sends an HTTP/2 PING every 30 s, also while the stream is idle, and drops the connection if no ACK arrives within 10 s. The control plane must accept pings without data at least every 10 s (`grpc.http2.min_ping_interval_without_data_ms`, `grpc.keepalive_permit_without_calls`); gRPC core's default (5 min) answers them with GOAWAY `too_many_pings` and resets the stream every few minutes. The control plane pings every 60 s (20 s timeout) to notice gateways that vanished. Any L7 proxy between them must allow the same ping rate. An L7 proxy answers HTTP/2 PINGs itself, so a half-open stream can look alive; the application-level heartbeat is the end-to-end liveness check.
- Delta semantics: upserts replace the whole entity by key (name / key_id / team id); removes delete by key; MCP servers and A2A agents are keyed by name, and removing one drops its grants from the next compile; guardrails are keyed by `id`; `created_at_unix_ms`, `required_capabilities` and `budget_as_of_unix_ms` replace the target metadata. Removing an entity that does not exist is not an error. A delta whose result fails validation is NACKed `INVALID_CONFIG`.

### Heartbeats and stream liveness

HTTP/2 keepalive PINGs are answered by an L7 proxy, not by the control plane, so a half-open stream can look alive indefinitely. The control plane therefore sends an application-level `ConfigUpdate.heartbeat` (an empty `Heartbeat` message) to a gateway whose `Hello` advertises the `stream_heartbeat` capability, every `LUMEWARP_GRPC_HEARTBEAT_SECONDS` (default 15, `0` disables). `Welcome.heartbeat_interval_ms` tells the gateway the interval on that stream; `0` means the stream receives no heartbeats.

- A heartbeat is not a configuration version: it changes no state, is never ACKed or NACKed and does not affect the ACK timeout.
- The gateway watchdog is always on and has no setting. Connecting and receiving `Welcome` is bounded by 30 s. With an interval greater than 0, a stream that receives no control-plane message of any kind for three intervals (45 s at the default) is closed; the gateway reconnects with the normal backoff, keeps its ACKed version as the delta base, and like every reconnect gets a new gateway id. `lumewarp_config_stream_connected` becomes `1` on `Welcome`.
- Mixed versions: a new control plane with an old gateway sends no heartbeats (the capability is absent). A new gateway with an old control plane receives interval `0`, runs no watchdog, and liveness counts only disconnects.

### Credential warnings

A snapshot whose upstream `api_key_ref`, sealed key, or MCP/A2A `secret_ref` cannot be resolved on a gateway is still valid. The gateway ACKs it, degrades only the affected upstream, MCP server or A2A agent ([behaviour](./operations/gateway.md#a-missing-credential-degrades-one-upstream)) and says so in the ACK; the control plane never decides this, because only the gateway knows its own environment. Plugin `configure` refusals, invalid URLs and every other fault stay `INVALID_CONFIG`, and a standalone YAML gateway still fails to start.

- `ConfigWarning.kind` is a fixed lower-snake-case class (`credential_missing` today). `name` is `<target>:<entity name>` with target `upstream`, `mcp` or `a2a`, using the entity's name, not its id. `reason` is short human text and never contains a secret value. The control plane drops an entry with a malformed `kind` and truncates `name` to 256 and `reason` to 500 characters; it keeps at most 200 warnings per message and never ends the stream over them.
- `Hello.warnings` is the list for the snapshot the gateway already serves at handshake (from its on-disk cache after a restart), so a degraded entity is visible before the next update; every `Ack` replaces it with the warnings of the version just applied.
- `Hello.visible_env` and `Ack.visible_env` list the names of the environment variables the gateway can see that the active snapshot references (`api_key_ref`, `UpstreamAuth.secret_ref`): names only, never values, at most 100 distinct names. `Hello.visible_env` reflects the cached snapshot at handshake (empty if none), and every `Ack.visible_env` replaces it for the newly activated version. It is display only: the Admin UI uses it to note that no connected gateway of the zone has the variable an upstream names.
- The control plane mirrors both on the gateway's session row (`gateway_sessions.config_warnings`, `visible_env`), shown on `GET /api/v1/gateways` and joined onto upstreams, MCP servers and A2A agents as `credential_missing_gateways` (connected gateways of the entity's zone that report `credential_missing` for it) and, for an upstream with an `api_key_ref`, `credential_env_visible` (null unless a connected gateway of the zone advertises the `config_warnings` capability, since an older gateway sends no `visible_env`).

### Gateway sessions

A gateway is one process and one zone. `Hello` carries the zone and the process hostname,
but no gateway id. Once the control plane accepts the handshake, its first stream message is
`Welcome { gateway_id }`, with an id of `<hostname>-<8 hex>`. The control plane sanitizes the
hostname for that id. Every stream gets a new id and row, including a reconnect; the previous
row remains disconnected for 24 hours before cleanup. Any number of gateway processes in a
zone may use its fixed token.

- `Hello.gateway_id` is reserved and is not sent. The control plane assigns the id in `Welcome`, and the gateway uses that current id on usage reports. Before the first `Welcome`, reports carry an empty id and are attributed to no gateway.
- `Hello.shared_limits { enabled, namespace }` says whether the gateway shares its rate-limit counters and under which namespace. It is display only: the control plane shows it on the Gateways page and derives no behaviour from it. Connected gateways may disagree during a rollout; the API shows each value.
- Each gateway has its own ACKed version, pending update, last NACK, capabilities and plugin reports. `GET /api/v1/gateways` has one row per gateway, connected first; a disconnected row stays for 24 h and is then deleted with its plugin reports.
- A capability or plugin counts as available only if **every** connected gateway reports it; otherwise the version needing it would be NACKed by the gateways that lack it, so the compiler warns and a save needs `force`.
- A target (upstream or model deployment) counts as unhealthy in its zone if **any** connected gateway there reports it unhealthy: one gateway that cannot reach it takes it out of rotation in that zone.
- `INVALID_CONFIG` quarantine is per zone: a NACK from any gateway withholds that version from every gateway in that zone, including one that connects later. A gateway that already applied the version keeps it until the next one.
- `UNSUPPORTED_FEATURE` is per gateway: only the gateway that lacks the plugin or capability skips the version; the others apply it. It keeps its previous config and NACKs later versions that still need it.
- During a rolling upgrade, a gateway still on the old build can therefore serve an older config than the new-build gateways. Publish a config that needs the new build only when every gateway can apply it; the old-build gateways stay on their previous config until the rollout finishes or the requirement goes away.


## Probes from the control plane

A saved Test now for an upstream or model deployment, and `GET /upstreams/{id}/models`, run on
a gateway of the upstream's zone. The control plane sends `ConfigUpdate.probe` carrying
`ProbeRequest { request_id, upstream, model, list_models }` on an existing stream for that
zone; it is not a configuration version and the gateway never ACKs or NACKs it. `upstream`
is an `Upstream.name` and `model` is a `Model.name`; an empty `model` probes the upstream
with `GET` on its health check URL when a periodic health check has a `url` in the
snapshot, else `GET <base_url>/models`. Otherwise the model's typed endpoint is called.
`list_models` is meaningful only when `model` is empty: it always fetches
`GET <base_url>/models` and asks for the raw response body.

The gateway answers with `GatewayMessage.probe_result` carrying `ProbeResult { request_id,
ok, status, latency_ms, error_class, models_body }`. `models_body` is the upstream's raw
`/models` body, set only for a `list_models` probe answered with 2xx, at most 4 MiB. The
limit is enforced while streaming; a larger body is `error_class = protocol`, with an empty
`models_body` and the received `status`. A broken body is `protocol` and a body still unread
when the upstream timeout expires is `timeout`; neither returns a partial body. Every other
probe carries no body. `ok` is true for a 2xx answer, and false when a `list_models` body
exceeds 4 MiB. `status` is 0 when no response arrived. `latency_ms` is the time to the
response headers, or to the failure. `error_class` is empty when `ok`, otherwise one of
`not_found` (unknown upstream), `not_found_model` (unknown model, or a model on another
upstream), `config` (the auth plugin cannot be configured, a stored key cannot be opened, or
`api_key_ref` is unset on the gateway), `auth` (the plugin failed or its headers were
refused), `connect`, `timeout`, `protocol`, or `upstream_status` (a non-2xx answer; `status`
carries it).

The gateway resolves the upstream's credential from its own snapshot and environment. A
sealed key needs `LUMEWARP_ENCRYPTION_KEY`, `api_key_ref` names a gateway environment
variable, a WASM auth plugin supplies its headers, and an upstream with none is called
without `Authorization`; a static bearer is sent only to the origin of `base_url`.
Redirects are not followed and the gateway never parses the body. A `list_models` request
on a gateway that does not advertise `upstream_models` is ignored and answered without a
body.

The probe runs against the snapshot active when it arrives; a later snapshot does not
change it. A gateway advertises `upstream_probe` in `Hello.supported_capabilities`. The
control plane sends a probe only to a connected gateway in the zone that advertises it,
plus `auth:<plugin>` for a plugin upstream and `upstream_models` for `list_models`; it
first waits, at most 5 s, for such a gateway to hold the zone's saved configuration, then
correlates the answer by `request_id` and waits up to the upstream's timeout, capped at
15 s, plus 2 s. A late or unknown `request_id` is ignored, and a gateway disconnect ends the
outstanding probes. Only gateways connected to the control-plane process serving the
request are candidates.

## Catalog reports

A gateway reports what it observed upstream that the control plane cannot fetch
itself (it does not run WASM auth plugins and holds no user's token). A
`CatalogReport` travels on the same stream as `HealthReport`, any time after
`Hello`; unlike `HealthReport` it adds to what was reported before rather than
replacing it.

- `ObservedDefinition { server, server_id, kind, name, hash, definition_json,
  auto_approved, observed_at_unix_ms, config_version }`: one MCP tool or prompt.
  Every definition the gateway withheld is reported, and every definition TOFU
  served on first sight is reported once so grants can be written against it.
  `definition_json` is the canonical definition, at most 64 KiB; `hash` is its
  sha256. `auto_approved` is true only for a TOFU first sight.
- `AgentCardReport { agent, agent_id, card_json, error, fetched_at_unix_ms,
  config_version }`: the card the gateway fetched (rewritten as the gateway
  serves it) or the sanitized fetch error (at most 500 bytes); a failed fetch
  carries the last good card too. A `passthrough` agent usually has no card the
  gateway can fetch, and an administrator's pasted `card_json` stays the
  fallback.
- `server_id`/`agent_id` and `config_version` are provenance: the control plane
  discards a report whose id no longer matches the name, whose `config_version` it never
  published, or whose version was compiled before the target's last write
  (`McpServer.config_revision` / `A2aAgent.config_revision`). It recomputes the definition
  hash itself and honours `auto_approved` only when the name is also new to it and the server is not `MANUAL` (first
  writer wins).
- Bounds: a gateway holds at most 200 unreported definitions per server, reports
  the same (server, hash) at most once per gateway per 10 minutes, and drops what
  exceeds a definition's 64 KiB or a report's size limits, counting
  `lumewarp_mcp_catalog_reports_dropped_total{reason}`. The control plane shows
  the result as text only.

## Gateway: applying an update

```mermaid
flowchart LR
  recv["Receive update"]:::cp --> copy["Apply to private copy"]:::gw
  copy --> val["Validate capabilities, refs, enums"]:::gw
  val -->|invalid / configure err| nack_inv["NACK INVALID_CONFIG"]:::warn
  val -->|missing capability| nack_unsup["NACK UNSUPPORTED_FEATURE"]:::warn
  val --> compile["Compile indexes & resolve env secrets"]:::gw
  compile --> persist["Write snapshot.pb.tmp, fsync, rename, fsync dir"]:::store
  persist -->|I/O error| nack_per["NACK PERSIST_FAILED"]:::warn
  persist --> swap["ArcSwap new router"]:::gw
  swap --> ack["ACK {version, warnings, visible_env}"]:::ok
```

- One background apply task; blocking file I/O never runs on the request path.
- Persist failure → NACK `PERSIST_FAILED`, keep serving the previous version in memory.
- ACK means "active and durable": a gateway restarted right after ACK boots into that version.
- Validation failure (including a WASM plugin `configure` error) → NACK `INVALID_CONFIG`, keep the previous version.
- State survives swaps: per-model in-flight counters and circuit breakers,
  upstream health, the gateway retry budget, rate-limit buckets (by
  `RateLimitScope.id`) and the metrics registry are process-lifetime. Active
  probes are reconfigured only after an accepted snapshot, not during validation
  or compilation of a candidate that might fail persistence, and are diffed by
  (upstream, URL, `HealthCheck`, credentials): a delta that leaves an upstream's
  probe unchanged (e.g. key-only) keeps that probe running with its failure
  counts. Removing `Upstream.circuit_breaker` resets the breakers of its
  models to closed on activation.

### Upstreams

An upstream carries exactly one credential: `api_key_ref` (a gateway environment
variable), `api_key_ciphertext` (sealed), or `auth` (a WASM `upstream-auth` plugin;
capability `auth:<plugin>`). `auth` is an `UpstreamAuth` whose `plugin` is a
`PluginRef`; on an LLM upstream the built-ins and `secret_ref`/`secret_ciphertext` are
refused, and `auth` cannot be combined with the API-key fields. A gateway without the
plugin NACKs `UNSUPPORTED_FEATURE`.

### Names: models, aliases, routers

A snapshot has three kinds of callable name, unique across all three. `unknown`
is reserved in every kind.

- `Model { name, upstream, upstream_model, price, type }`: callable directly, as a
  single-attempt pool with no retry and no fallback. `type` is required
  (`MODEL_TYPE_UNSPECIFIED` is `INVALID_CONFIG`) and fixes the endpoints that
  may call the name: LLM `/v1/chat/completions`, `/v1/completions`,
  `/v1/responses`, `/v1/messages` (an Anthropic Messages body; a vLLM upstream
  receives it natively and other kinds are translated to chat completions); EMBEDDING
  `/v1/embeddings`; TRANSCRIPTION
  `/v1/audio/transcriptions`, `/v1/audio/translations`; DECISION
  `/v1/decisions`, `/v1/systemone`; PASSTHROUGH
  `/vllm/rerank`, `/vllm/v1/rerank`, `/vllm/v2/rerank`, `/vllm/score`,
  `/vllm/v1/score`, `/vllm/pooling`, `/vllm/classify`, `/vllm/tokenize`,
  `/vllm/detokenize` (forwarded to the upstream server root). An alias has its
  target's type; a router's members, split members and fallbacks must share one type,
  which is the router's (`INVALID_CONFIG` otherwise). `max_output_tokens` and
  `reasoning_effort` are LLM-only, `default_body_json` is not allowed on
  TRANSCRIPTION or PASSTHROUGH, and a price field outside the type's units is
  `INVALID_CONFIG`. PASSTHROUGH requires an upstream of kind
  `UPSTREAM_KIND_VLLM` or `UPSTREAM_KIND_OPENAI_COMPATIBLE`; `OPENAI` is
  `INVALID_CONFIG`. Its token price is input-only, and `Price.nano_usd_per_request`
  adds a per-request charge allowed only here and charged only for a completed 2xx
  response; `tokenize` and `detokenize` are free (cost 0, known). The request body is
  forwarded unchanged except `model`; the response's top-level `model` is rewritten to
  the called name. Unknown `/vllm/*` paths are 404 before authentication. A PASSTHROUGH
  model requires the `model_types` and `passthrough` capabilities; a gateway that does
  not advertise `passthrough` NACKs the snapshot `UNSUPPORTED_FEATURE`.
- `Alias { name, target }`: a second name for a model or a router, one level
  only. It shares the target's pool and has no settings of its own.
- `Router { name, members, strategy, params_json, retry, fallbacks,
  traffic_split, sticky, sticky_header, session_affinity, reasoning_default_level }`: a
  strategy pool.
  `RouterMember { model, weight, params_json }` holds a model and its weight in
  this router, so one model can have different weights in different routers.
  Members and `fallbacks` are always models, never routers or aliases. With
  `traffic_split`, members live in the splits and `Router.members` is ignored
  and may be empty.

`Router.session_affinity` routes every request that carries a session id to the same member
model, with or without a traffic split; with splits and `STICKY_BY_NONE` the id also picks
the split. The id is the first usable value of the `x-lumewarp-session-id` header, the
other `x-session-id` or `x-<name>-session-id` request headers in request order, and the
top-level JSON string field `session_id`; see
[session affinity](./admin/routers.md#session-affinity). The snapshot names no session
header: field 17 of `Router` and the name `session_affinity_header` are reserved. Requires
capability `session_affinity`.

`Router.reasoning_default_level` is added to a request that sends no
`reasoning_effort` (absent or null; `reasoning.effort` on `/v1/responses`) before the
serving member's own transform, for members, split members and fallbacks; a client
value wins, and an alias of the router carries the level. Empty means none. The control
plane only accepts a level every member, split member and fallback accepts: a
passthrough or strip model accepts any level, a mapped model exactly its
`fragments_json` keys, so the router's accepted set is their intersection. The
control plane leaves a stored level out of the snapshot with a warning when its
name is invalid or it is no longer accepted by every member, split member and
fallback. Requires capability `router_reasoning_default`.

`params_json` is empty or a JSON object, at most 16 KiB; empty means `{}`. A
built-in strategy takes no router params. `Router.strategy` is a name:
`weighted`, `least_in_flight`, `lowest_latency`, `vllm_load`, or a
`router-strategy` plugin the gateway loaded at startup (built-in or WASM).
`Router.plugin_timeout_ms` bounds one WASM `pick`; `0` means 60 s and built-in
strategies ignore it. The name's capability is `strategy:<name>`.

`ApiKey.policy.allowed_models` holds expanded names. A grant covers exactly the
named entry: a key allowed a router cannot call its members by name, and a key
allowed an alias cannot call its target by name, unless those names are granted
too. A rename therefore changes affected keys, which go out in the same delta
with the upserts and removes of the renamed entry and of whatever references it.
`GET /v1/models` lists every name the key may call, of any kind, sorted.

`Model`, `Alias` and `Router` each carry `guardrail_ids`, and
`EffectivePolicy.guardrail_ids` carries the org, team and key bindings of that
key's owner. An alias does not inherit the target's ids.

### Guardrails

`Snapshot.guardrails` holds `GuardrailPolicy { id, name, mode, plugin,
on_error, max_body_bytes }`, referenced by id from the fields above. Names are
unique among guardrails and match `^[a-z][a-z0-9_-]{0,62}$`; an id that no
entry carries, a duplicate name, an unknown mode or `on_error`, an empty
plugin name or a missing `llm_middleware:<plugin>` capability is
`INVALID_CONFIG`. `max_body_bytes` defaults to 4 MiB and may not exceed 32 MiB.
The run order, the four-guardrail bound and the decisions are described in
[Guardrails](./admin/guardrails.md); the plugin contract in
[LLM middleware](./plugins.md#llm-middleware). The capability `guardrail`
gates every field here, and `llm_middleware:<name>` gates each `plugin.name`.

Standalone YAML has no guardrails.

### MCP servers and A2A agents

A snapshot also carries the MCP servers and A2A agents the gateway proxies. A
server needs capability `mcp`; an agent needs `a2a`. Their names match
`^[a-z][a-z0-9_-]{0,62}$` and contain no `__` (the aggregate MCP endpoint splits
on the first `__`), and are unique within their kind. The snapshot and grants
reference them by name; usage carries the name as `target`; a catalog report
also carries the id so the control plane can reject stale data.

- `McpServer { id, name, url, auth, timeout_ms, review_mode, definitions }`:
  `url` is the upstream Streamable HTTP endpoint (absolute http(s), no
  userinfo); `timeout_ms` bounds one upstream HTTP request, `0` = the gateway
  default. `auth` is an `UpstreamAuth`: `plugin` names a built-in (`none`,
  `static_bearer`, `passthrough`) or a `upstream-auth` plugin, with
  `params_json` (at most 16 KiB, never a secret) and `timeout_ms` (WASM plugins only:
  one plugin call, `0` = 60 s; built-in auth ignores it). `static_bearer` takes its token
  from `secret_ref` (a gateway environment variable) or `secret_ciphertext` (sealed like
  `Upstream.api_key_ciphertext`), never from settings.
- `definitions` is the review state of every tool and prompt the control plane
  knows, never the definition itself: `McpDefinition { kind, name, hash,
  state }`. `hash` is 32 bytes of sha256 over the canonical definition JSON;
  `state` is `APPROVED`, `PENDING` or `REJECTED`, and `UNSPECIFIED` counts as
  pending. `review_mode` is `TOFU` (also the meaning of `UNSPECIFIED`),
  `MANUAL` or `OFF`. [MCP and A2A protocol](./reference/mcp-a2a-protocol.md#mcp-definition-review) has
  what each mode does with an observed definition.
- `A2aAgent { id, name, url, card_url, auth, middleware, timeout_ms,
  card_json }`: `url` is the JSON-RPC endpoint; `card_url` empty means the
  origin of `url` plus `/.well-known/agent-card.json`. `middleware` is an
  optional `PluginRef` naming an `a2a-middleware` plugin (at most one per
  agent); `card_json` is the card served when the gateway has not fetched one
  (at most 64 KiB).
- `PluginRef { plugin, params_json, timeout_ms }` is the reference inside an MCP
  server's `auth`, an A2A agent's `middleware` and an LLM upstream's `auth`. A
  plugin a gateway does not have is `UNSUPPORTED_FEATURE` for that gateway; using
  one without its `auth:<name>` or `a2a_middleware:<name>` capability is
  `INVALID_CONFIG`.
- `ApiKey.policy` carries the MCP and A2A grants: `allow_all_mcp` with
  `mcp_grants []McpGrant{server, all_tools, tools}`, and `allow_all_agents`
  with `allowed_agents`. A server absent from `mcp_grants` is invisible. A
  granted server exposes the tools its grant covers and all of its prompts.
  MCP `tools/call` is charged as one request against the key's
  `requests_per_minute` scopes; A2A is not rate limited, and neither charges
  tokens or budget.

### Key rotation grace

`ApiKey.previous_key_hash` and `ApiKey.previous_key_expires_at_unix_ms` carry the secret
being replaced while the control plane's rotation grace is open. The gateway indexes it as
the same key (same `key_id`, team, status, policy and limiter scopes), so usage during the
grace is attributed to one key. It stops authenticating at the earlier of its own expiry
and `ApiKey.expires_at_unix_ms`; a gateway that boots from its persisted snapshot enforces
that without the control plane. The control plane omits the pair from its next compile
after it expires, which removes it from every gateway through the normal delta. Only one
previous hash exists: rotating twice inside the grace ends the older grace immediately.
Standalone YAML has no previous-hash field.

### Routing capabilities

The gateway advertises `retry`, `fallbacks`, `health_check`, `circuit_breaker`,
`traffic_split`, `session_affinity`, `vllm_load`, `rotation_grace`, `encrypted_api_key`,
`model_limits`, `default_body`, `reasoning_effort`, `router_reasoning_default`,
`model_chat_check`, `model_types`, `audio_price`, `passthrough`, `guardrail`, `mcp`, `a2a`,
`upstream_probe`, `upstream_models`, `budget_guard`, `config_warnings`, `stream_heartbeat`, plus `strategy:<name>`, `auth:<name>`,
`a2a_middleware:<name>` and `llm_middleware:<name>` for every plugin it has (built-ins
included). Compilers add a capability to `Snapshot.required_capabilities` only when the
corresponding field is used (advertised-only capabilities are never added):

| Capability | Fields |
| --- | --- |
| `retry` | Present `Router.retry`, including an empty message |
| `fallbacks` | Nonempty `Router.fallbacks` |
| `health_check` | Present `Upstream.health_check` |
| `circuit_breaker` | Present `Upstream.circuit_breaker`, including an empty message |
| `traffic_split` | Nonempty split, non-NONE sticky, or nonempty sticky header |
| `session_affinity` | `Router.session_affinity = true` |
| `vllm_load` | Nonempty `Upstream.metrics_url` |
| `rotation_grace` | Nonempty `ApiKey.previous_key_hash` |
| `encrypted_api_key` | Nonempty `Upstream.api_key_ciphertext` |
| `model_limits` | Nonzero `Model.max_output_tokens` |
| `default_body` | Nonempty `Model.default_body_json` |
| `reasoning_effort` | Present `Model.reasoning_effort` |
| `router_reasoning_default` | Nonempty `Router.reasoning_default_level` |
| `model_chat_check` | Present `Model.chat_check` |
| `model_types` | Any `Model.type` other than `MODEL_TYPE_LLM` |
| `audio_price` | Nonzero `Price.nano_usd_per_audio_second` |
| `passthrough` | Any `Model.type = MODEL_TYPE_PASSTHROUGH` (also requires `model_types`) |
| `mcp` | Nonempty `Snapshot.mcp_servers` |
| `a2a` | Nonempty `Snapshot.a2a_agents` |
| `strategy:<name>` | Any router with `Router.strategy = <name>`, including `strategy:weighted` |
| `auth:<name>` | Any MCP server, A2A agent or LLM upstream whose `auth.plugin = <name>` |
| `a2a_middleware:<name>` | Any A2A agent whose `middleware.plugin = <name>` |
| `guardrail` | Nonempty `Snapshot.guardrails` or any `guardrail_ids` |
| `llm_middleware:<name>` | Any `GuardrailPolicy.plugin.name = <name>` |
| `upstream_probe` | Advertised only (no snapshot field): gateway can answer a `ProbeRequest` |
| `upstream_models` | Advertised only (never required): gateway answers a `list_models` `ProbeRequest` with the raw `/models` body (at most 4 MiB); an older gateway ignores `list_models` and answers without a body |
| `budget_guard` | Advertised only (never required): gateway enforces `EffectivePolicy.budget_scopes` and `Snapshot.budget_as_of_unix_ms` locally |
| `config_warnings` | Advertised only (never required): gateway reports `Hello.warnings`, `Ack.warnings`, `Hello.visible_env` and `Ack.visible_env` |
| `stream_heartbeat` | Advertised only (never required): control plane sends `ConfigUpdate.heartbeat` on the stream at `Welcome.heartbeat_interval_ms` |

Using a field without its capability is `INVALID_CONFIG`; requiring an
unsupported capability is `UNSUPPORTED_FEATURE`, and so is a `Router.strategy`
this gateway does not have, whatever the snapshot lists. No field can bypass the
gate by omitting its capability. A snapshot with no routers requires no strategy
capability. Standalone YAML emits the same presence-based capabilities. Retry
attempts are capped at five; statuses must be 400..599; fallbacks must name
existing models. Health and chat-check intervals must be at least 1000 ms with a positive
timeout below the interval. Fallbacks do not recurse: a model has none. If all
candidates are unhealthy/open, routing tries one anyway, except that a half-open
trial already in progress is never duplicated (another candidate is used
instead). Circuit breaker state belongs to the model and is shared by every
router that holds it; its configuration comes from the upstream.

Response `model` contract: a successful (2xx) response carries the name the
client called, which may be a model, an alias or a router, in its top-level
`model` (the JSON body, or each SSE event's `data` JSON). Which model served it,
retry or fallback included, makes no difference. There are three exceptions:

- **Same name.** When the called name equals `Model.upstream_model` of the model
  that served, the response is not scanned and carries whatever the upstream
  sent, which may differ from what was asked for (OpenAI answers `gpt-4o` with a
  dated `gpt-4o-2024-08-06`). `Content-Length` and the client's `Accept-Encoding`
  are kept.
- **Compressed anyway.** When a rewrite is needed the gateway removes the client's
  `Accept-Encoding` from that upstream attempt. An upstream whose `Content-Encoding`
  still names anything other than `identity`, in any field or list item, is passed
  through byte for byte, not decompressed: the client sees the upstream's name, usage is
  `USAGE_STATE_INVALID` as for any encoded body, and
  `lumewarp_response_model_rewrite_compressed_total{model}` increments.
- **Errors.** Non-2xx responses are forwarded unchanged and may name the upstream
  model.
- **Not JSON or SSE.** Only `application/json`, `application/*+json` and
  `text/event-stream` are scanned, compared case-insensitively with parameters
  ignored. Any other declared `Content-Type`, an empty one, or more than one field
  makes the body opaque: the gateway leaves it alone, even for a `stream: true`
  request. Without a `Content-Type` the request decides, because OpenAI-compatible
  servers vary: `stream: true` is scanned as SSE, otherwise as JSON. Usage metering
  reads the body the same way. An opaque body is only observed: its bytes and
  `Content-Length` stay, nothing is filtered out, not even an event that looks like
  the forced usage event, and tokens found in it still count.

The rewrite never buffers: bytes are forwarded as each frame is scanned, whatever
the size of the body, and the length changes, so `Content-Length` is dropped and
the response is chunked. `Content-MD5`, `Digest`, `Content-Digest`, `Repr-Digest`
and `ETag` describe the upstream's bytes, so a rewritten response drops them from
its headers and trailers; other trailers stay. All the exceptions above keep them.
The scanner follows the structure, it does not validate:

| Upstream sends | Result |
| --- | --- |
| Top-level `model` with a string value | Value replaced; every other byte unchanged |
| Key spelled with escapes (`"m\u006fdel"`) | Same key to a JSON parser, so the same; the key's spelling is kept |
| Duplicate top-level `model` | All replaced |
| `model` with a non-string value | Unchanged |
| No top-level `model`, or only nested ones | Unchanged, none added |
| Body that is not a JSON object, including JSON preceded by a UTF-8 byte order mark | Unchanged |
| Invalid structure of the top-level object, mismatched brackets, nesting deeper than 128 | Unchanged from that byte on; a `model` already passed stays replaced, and the connection is not failed |
| Invalid scalars, commas in nested values, or string contents | Not checked: a later `model` is still replaced in a body that stays invalid |
| `model` string cut by EOF, or holding a raw control byte | The called name in full, then unchanged from the control byte on |
| Bytes after the top-level object closes | Unchanged |

SSE: the `data` lines of one event form one document, joined by a newline, and
each event starts over at the blank line. Comments and other fields pass through,
also between `data` lines. CR, LF and CRLF end a line. `[DONE]` and any other
non-object data, and events with no data, are unchanged. One UTF-8 byte order
mark at the very start of the body is skipped when reading fields and forwarded;
later it is part of an unknown field. The meter reads upstream
bytes before the rewrite, so token counts are unaffected; the SSE filter that
drops the forced usage event runs before it too.

The retry budget (`retry_budget_percent`, gateway-local) is funded only by
requests on routers with `Router.retry` set. A `Retry-After` cooldown is
capped at 60 s and at the upstream's `CircuitBreaker.open_ms`. An attempt cut
short by `RetryPolicy.total_timeout_ms` is not a breaker failure.

Traffic split validation (`INVALID_CONFIG` otherwise): at most 16 splits; names
unique and 1..=32 characters of `[A-Za-z0-9_.-]` (they are a metric label); each
split has a nonempty list of members on distinct existing models; split weights sum
to more than 0. With splits, `Router.members` is ignored and may be
empty. `STICKY_BY_HEADER` requires a valid `sticky_header`; `sticky_header` with
any other `sticky` is rejected, as is a non-NONE `sticky` without splits. A
nonempty `Upstream.metrics_url` must be an absolute http(s) URL without
userinfo. Sticky assignment uses a fixed-seed hash, so every gateway replica
puts the same header value / team / key in the same split for the same weights.
Latency EWMAs and scraped vLLM load are keyed by model name and survive
swaps; scrapers, like probes, are diffed only after a snapshot is accepted.

## Gateway: boot

- The four plugin directories are read before any configuration is applied (a
  persisted snapshot in control-plane mode, the YAML in standalone mode). A
  configured directory that is missing or unreadable, a file that does not
  implement its directory's world, a duplicate or built-in name, an unsupported
  ABI or an invalid manifest refuses to start: a gateway never skips a plugin
  silently. There is no hot reload. See [Gateway plugins](plugins.md#loading).
- CP mode always requires keys: zero keys means every `/v1/*` request is 401.
- With a valid on-disk snapshot of the configured zone: serve it immediately, then connect in the background.
- Without one (missing, wrong zone, corrupt, or written in an older format — the file starts with the format marker `LWSNAP02`, has a trailing sha256 and is size-capped): do not serve `/v1/*` (503 `not_ready`, readiness false) until the first full snapshot is applied. Never fall back to an open router. A file without the marker is not decoded: protobuf skips unknown fields, so an older file would otherwise decode into a snapshot with empty routers. `Hello` then offers version 0, the control plane sends a full, and the file is replaced.
- The gateway token is read from the environment and never written to disk. The state dir is created `0700`, the file `0600`.

## Usage reporting and attribution

- The report carries the id most recently assigned in `Welcome.gateway_id`
  (`ReportRequest.gateway_id`): 1–100 of `[A-Za-z0-9._-]`, or empty before the first
  `Welcome`. An empty id is accepted and attributed to no gateway; a nonempty malformed id
  fails the batch with `INVALID_ARGUMENT`. The `x-lumewarp-zone` metadata, authenticated
  against the fixed token, determines the event's zone; the report has no zone field.
- Usage is attributed to the key's team and to the key's owner (a team member or a service
  account). The event's `team_id` must match the key; the owner is read from the key, never
  from the event. There is no project level.
- Totals are kept per zone and UTC calendar month: the team (`usage_totals.scope_type=team`)
  and the key owner (`member`, with `member_scope_id = uuid5(team_id, user_id)`, or
  `service_account`, with the service account id). Org spend is derived within each zone on
  read: the sum of that zone's org teams' totals, so there is no `org` row and no drift. `member_scope_id` is
  derived, not stored, so removing and re-adding a member keeps the same total and bucket.
  There is no key-level total.
- A key has at most four rate-limit scopes, one per level that sets a limit:
  `org:<org_id>`, `team:<team_id>`, `member:<member_scope_id>` and
  `sa:<service_account_id>`, plus `key:<key_id>`. Every key of the same scope id shares that
  bucket within a gateway. Control plane and gateway reject a fifth scope.
- Events are produced off the request path into a bounded queue (default 100k events) and appended to a disk spool under the gateway's state directory ([usage spool](./operations/gateway.md#usage-spool)). Batches are read back from the spool and go out every 1 s or at 500 events; the spool position advances only when a `Report` returned success, or `INVALID_ARGUMENT` (counted as dropped, so a poison batch cannot loop). Failed reports retry with backoff and are replayed after a restart, so delivery is at least once; events that arrive while the queue or the spool is full are dropped and counted (`lumewarp_usage_events_dropped_total`, `lumewarp_usage_spool_dropped_total`).
- `request_id` is a UUIDv7 generated by the gateway at request start and reused for retries.
- `Report` validates per event and is idempotent (`ON CONFLICT (request_id, ts) DO NOTHING`: `usage_events` is partitioned by day on `ts`, so the unique key includes it; a replayed event is byte-identical and keeps its `ts`, so it is stored once, while the same `request_id` with a different `ts` would be a second row). An invalid event (malformed field, unknown or mismatched key hierarchy, a `request_id` reused for different content) is skipped and logged by the control plane; the rest of the batch is recorded and `ReportResponse.accepted` counts what was kept, so one bad event never drops billable usage. Only batch-level errors (an empty or invalid gateway id, more than the configured maximum events) fail the call with `INVALID_ARGUMENT`. Per new event the control plane adds the cost once to the team total and once to the owner total for the event's UTC calendar month, in the same transaction, then evaluates budgets. In the same transaction it adds the event to the hourly rollup that the Usage page reads ([Usage and audit](./admin/usage-and-audit.md#how-usage-is-stored)). An event for a day that has no partition gets one created on demand; an event older than `LUMEWARP_USAGE_RETENTION_DAYS` is dropped and counted (`lumewarp_cp_usage_partitions_late_events_dropped_total`).
- `requested` and `model` are required except for `REQUEST_OUTCOME_REJECTED` events: a request rejected at authentication has no requested name yet (the body is not read; this is the only case where `requested` is empty), and one rejected by policy or for an unknown name (403/404/429) has no selected model. They are stored as empty strings.
- `requested` is the name the client sent, kept even when it does not exist, cut to 400 bytes on a character boundary with NUL replaced. `model` is the model that finally served the request. `alias` and `router` say how the request got there:

  | Call | `model` | `alias` | `router` | `fallback` |
  | --- | --- | --- | --- | --- |
  | Model `gpt-4o` | `gpt-4o` | | | false |
  | Alias `gpt-4` → model `gpt-4o` | `gpt-4o` | `gpt-4` | | false |
  | Router `coder`, a member serves | the member | | `coder` | false |
  | Alias `latest` → router `coder` | the member | `latest` | `coder` | false |
  | Same, members failed, fallback serves | the fallback | `latest` | `coder` | true |

  `upstream` and `upstream_model` are what the final attempt used, sent by the gateway so a later catalog change cannot misattribute them. `attempts` counts all upstream attempts of the request; 0 means none was made. A rejected request with a known name carries its `alias` and `router`.
- MCP and A2A requests emit one event per JSON-RPC request with `kind`
  (`MCP` or `A2A`), `target` (server or agent name), `method`, `tool` for MCP
  tool and prompt calls, `status` and the final outcome and duration. They carry
  no model, tokens, cost or `requested`, and the control plane records them
  without adding them to zone/team/owner usage totals. MCP `tools/call` still consumes the
  key's RPM limit; neither protocol consumes token limits or budgets, and
  A2A has no rate limit. A streaming request's event is emitted when the stream ends, with the
  final outcome (`COMPLETED`, `UPSTREAM_ERROR`, or `CLIENT_CANCELLED`/499 when
  the client disappears).
- Budget enforcement has two layers. The control plane flips an exhausted budget's keys in that zone to `BUDGET_EXCEEDED` once usage is ingested and publishes a new version there within 5 s. The gateway adds its own guard: `EffectivePolicy.budget_scopes` carries, per level that sets a hard budget, `BudgetScope { id, remaining_nano_usd, window_end_unix_ms }` (id in the rate-limit scope id format, `org:`, `team:`, `member:` or `sa:`, so keys of one owner share one counter; there is no key-level budget scope; the remainder is the budget minus that zone's spend, never below 0), and `Snapshot.budget_as_of_unix_ms` is when the control plane read the spend (the compile's start, so never later than the spend it saw; 0 when the snapshot has no budget scopes). The gateway counts the cost of LLM requests completed after that instant and refuses with 429 `insufficient_quota` once a scope's remainder is spent ([local budget guard](./operations/gateway.md#local-budget-guard)). `budget_as_of_unix_ms` is a freshness value, not configuration: a recompile whose only difference is a later reading publishes no version. In a delta, `Delta.budget_as_of_unix_ms` replaces the value wholesale, and the scopes ride in the upserted keys' policies (a team budget change therefore upserts every key of the team). `budget_guard` is advertised in `Hello.supported_capabilities` for display but is not a required capability, so a gateway without the guard ignores the fields and keeps today's behaviour. Lost events (a full queue or spool, the ~100 ms before a crash) are not recovered, and streams in flight when a budget runs out are not cut.
- Month rollover is driven by a scheduler (runs at startup and at each UTC month boundary), not by incoming usage. While the control plane is down, blocked keys stay blocked.
