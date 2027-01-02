# Metrics

## Gateway

Scrape the **admin** port, not the primary listener. Histograms expose `_bucket`,
`_sum`, and `_count`. Zero-valued series for successful statuses are pre-registered for
`team=""`; series for a team, and every series for an error status, appear on their first
request, so `rate()` over an error series needs an absent-safe form such as
`or vector(0)`. The registry lives for
the whole process, so counters are never reset by a config change.

### Requests, latency and tokens

| Series | Type | Labels / meaning |
| --- | --- | --- |
| `lumewarp_gateway_info` | Gauge | `zone`, `gateway_id`, `version`; always `1`. |
| `lumewarp_requests_total` | Counter | `requested`, `endpoint`, `model`, `team`, `status`, `error_source`, `code`. |
| `lumewarp_requests_rejected_total` | Counter | `model`, `reason` (`max_output_tokens`, `reasoning_effort`, `invalid_body`, `model_type_mismatch`, `content_policy_violation`, `guardrail_unavailable`); requests answered 400/503 before reaching an upstream. |
| `lumewarp_playground_requests_total` | Counter | `result` (`ok`, `rejected`); Playground `lwpg.` token authentication attempts. |
| `lumewarp_messages_requests_total` | Counter | `mode` (`passthrough`, `translate`); one per `/v1/messages` upstream attempt that reached dispatch. |
| `lumewarp_messages_dropped_fields_total` | Counter | `field` (`cache_control`, `metadata`, `context_management`, `service_tier`, `speed`, `container`, `diagnostics`, `inference_geo`, `top_k`, or `other`); one per Anthropic top-level request field the chat translation dropped, per translation. Fields inside blocks and tools are dropped without a count. |
| `lumewarp_response_model_rewrite_compressed_total` | Counter | `model`; successful responses that kept the upstream's model name because the upstream compressed them despite `Accept-Encoding` being stripped. |
| `lumewarp_request_duration_seconds` | Histogram | `requested`, `endpoint`, `model`. |
| `lumewarp_gateway_overhead_seconds` | Histogram | `endpoint`. |
| `lumewarp_request_body_read_seconds` | Histogram | `endpoint`. |
| `lumewarp_ttft_seconds` | Histogram | `requested`, `model`. |
| `lumewarp_tokens_total` | Counter | `requested`, `team`, `direction` (`input`, `output`). |
| `lumewarp_spend_total` | Counter | `team`; USD computed from model prices. |

### Routing, retries, health and load

| Series | Type | Labels / meaning |
| --- | --- | --- |
| `lumewarp_request_attempts` | Histogram | `requested`; upstream attempts per request that reached routing, buckets 1, 2, 3, 4, 5, 8. |
| `lumewarp_upstream_attempts_total` | Counter | `requested`, `model`, `outcome` (`success`, `retryable_status`, `connect_error`, `timeout`, `circuit_open`, `non_retryable`). |
| `lumewarp_upstream_errors_total` | Counter | `model`, `kind` (`connect`, `timeout`, `stream`, `protocol`). |
| `lumewarp_fallbacks_total` | Counter | `router`, `model`. |
| `lumewarp_retries_budget_exhausted_total` | Counter | `router`. |
| `lumewarp_in_flight_requests` | Gauge | `model`. |
| `lumewarp_upstream_circuit_state` | Gauge | `model`; `0` closed, `1` half-open, `2` open. |
| `lumewarp_upstream_healthy` | Gauge | `upstream`; `1` healthy, `0` unhealthy. |
| `lumewarp_model_healthy` | Gauge | `model`; chat check `1` healthy, `0` unhealthy (`1` without `chat_check`). |
| `lumewarp_upstream_latency_ewma_seconds` | Gauge | `model`; `lowest_latency` EWMA (models with samples). |
| `lumewarp_split_requests_total` | Counter | `router`, `split`; requests assigned to a traffic split. |
| `lumewarp_vllm_queue_depth` | Gauge | `model`; last scraped `vllm:num_requests_waiting`. |
| `lumewarp_vllm_kv_cache_usage` | Gauge | `model`; last scraped KV-cache usage, `0..1`. |
| `lumewarp_vllm_scrape_failures_total` | Counter | `upstream`; failed or incomplete vLLM metrics scrapes. |

### Rate limits, budgets and session affinity

| Series | Type | Labels / meaning |
| --- | --- | --- |
| `lumewarp_rate_limited_total` | Counter | `scope` (`key`, `team`, `member`, `org`, `service_account`, `other`); the gateway's own 429 for a rate limit. |
| `lumewarp_budget_guard_rejections_total` | Counter | `scope_kind` (`org`, `team`, `member`, `service_account`, `other`); requests the local budget guard refused with 429 `insufficient_quota`. |
| `lumewarp_budget_guard_scopes` | Gauge | None; budget scopes this gateway tracks locally, refreshed once a second. |
| `lumewarp_session_affinity_total` | Counter | `router`, `result` (`hash`, `override`, `moved`, `none`); how a session-affinity router picked a member. |
| `lumewarp_session_affinity_overrides` | Gauge | None; live session-affinity overrides in this process (expired entries are pruned when scraped). |
| `lumewarp_session_affinity_sync_errors_total` | Counter | `reason` (`connect`, `timeout`, `script`); override-exchange failures with Redis, registered only with a shared-limits Redis. |
| `lumewarp_shared_limits_sync_duration_seconds` | Histogram | `result` (`success`, `error`); registered only with a shared-limits Redis. |
| `lumewarp_shared_limits_sync_errors_total` | Counter | `reason` (`connect`, `timeout`, `script`); registered only with a shared-limits Redis. |
| `lumewarp_shared_limits_fallback` | Gauge | None; `1` while the gateway counts limits per gateway because Redis is unreachable. |
| `lumewarp_shared_limits_last_sync_age_seconds` | Gauge | None; seconds since the last successful sync. |
| `lumewarp_shared_limits_scopes` | Gauge | None; scopes in the last sync. |
| `lumewarp_shared_limits_budget_scopes` | Gauge | None; budget scopes whose spend was shared in the last budget sync. Budget sync failures count in `lumewarp_shared_limits_sync_errors_total`. |

### Guardrails, plugins and upstream auth

| Series | Type | Labels / meaning |
| --- | --- | --- |
| `lumewarp_guardrail_decisions_total` | Counter | `guardrail`, `action` (`allow`, `denied`, `rewritten`, `monitor_denied`, `error_open`, `error_closed`); one per `llm-middleware` call, including calls a monitor mode then ignores. |
| `lumewarp_guardrail_duration_seconds` | Histogram | `guardrail`; one guardrail call, from dispatch to its answer, including a failure. |
| `lumewarp_plugin_calls_total` | Counter | `kind` (`router-strategy`, `upstream-auth`, `a2a-middleware`, `llm-middleware`, `other`), `plugin`, `result` (`ok`, `error`, `timeout`, `trap`); every request-path WASM plugin call. |
| `lumewarp_plugin_duration_seconds` | Histogram | `kind`, `plugin`; duration of request-path WASM plugin calls. |
| `lumewarp_upstream_auth_total` | Counter | `upstream`, `result` (`ok`, `cached`, `plugin`, `timeout`, `trap`, `header`, `configure`); LLM upstream auth decisions. `ok` is a WASM call that answered, `cached` a cache hit that did not enter the sandbox. |

### MCP and A2A

| Series | Type | Labels / meaning |
| --- | --- | --- |
| `lumewarp_mcp_requests_total` | Counter | `server`, `method` (`initialize`, `tools_list`, `tools_call`, `prompts_list`, `prompts_get`, `ping`, `notification`, `other`), `status`; MCP requests by server, JSON-RPC method and HTTP status. |
| `lumewarp_mcp_tool_calls_total` | Counter | `server`, `tool`, `team`, `status`; MCP `tools/call` requests. `tool` is the unprefixed upstream name when approved, otherwise `_unapproved` (keeps cardinality bounded). |
| `lumewarp_mcp_upstream_duration_seconds` | Histogram | `server`; time to upstream response headers of an MCP request. |
| `lumewarp_mcp_catalog_reports_dropped_total` | Counter | `reason` (`oversized`, `pending_limit`, `invalid`); MCP catalog observations dropped before reporting to the control plane. |
| `lumewarp_a2a_requests_total` | Counter | `agent`, `method` (`message_send`, `message_stream`, `tasks_get`, `tasks_cancel`, `tasks_resubscribe`, `agent_card`, `other`), `status`; A2A requests by agent, method and HTTP status. |
| `lumewarp_a2a_upstream_duration_seconds` | Histogram | `agent`; time to upstream response headers of an A2A request. |

### Config stream, credentials and usage spool

| Series | Type | Labels / meaning |
| --- | --- | --- |
| `lumewarp_config_version` | Gauge | None; active snapshot version, standalone YAML is `0`. |
| `lumewarp_config_info` | Gauge | `source="yaml"`, `sha256` (first 12 lowercase hex characters of the YAML file hash); value `1`. Standalone mode only. |
| `lumewarp_config_apply_failures_total` | Counter | `code` (`base_mismatch`, `invalid_config`, `unsupported_feature`, `persist_failed`, `unspecified`). |
| `lumewarp_config_stream_connected` | Gauge | None; `1` from the `Welcome` that opens a stream until the session ends, `0` otherwise (always `0` in standalone YAML). |
| `lumewarp_config_stream_last_message_timestamp_seconds` | Gauge | None; Unix time of the last control-plane message on the stream. Absent in standalone YAML and when the control plane sends no heartbeats. |
| `lumewarp_upstream_credential_missing` | Gauge | `upstream`; `1` while the gateway has no credential for the upstream and excludes it from routing, `0` otherwise. One series per configured upstream, rewritten at every config swap. |
| `lumewarp_target_credential_missing` | Gauge | `kind` (`mcp`, `a2a`), `target`; `1` while an MCP server or A2A agent has no resolvable credential. |
| `lumewarp_usage_capture_total` | Counter | `state` (`unspecified`, `reported`, `missing`, `partial`, `invalid`); metering gaps. |
| `lumewarp_usage_events_dropped_total` | Counter | None; events dropped because the in-memory report queue was full. |
| `lumewarp_usage_events_reported_total` | Counter | None; events accepted by the control plane. |
| `lumewarp_usage_events_failed_total` | Counter | None; events in report attempts that failed (retried from the queue/spool). |
| `lumewarp_usage_queue_depth` | Gauge | None; events in the memory queue that the spool writer has not taken yet. |
| `lumewarp_usage_spool_bytes` | Gauge | None; bytes the usage spool holds on disk (up to one 64 MiB segment is normal even when everything is delivered). |
| `lumewarp_usage_spool_segments` | Gauge | None; segment files of the spool. |
| `lumewarp_usage_spool_dropped_total` | Counter | `reason` (`full`: size cap or full disk; `corrupt`: a damaged frame or tail; `rejected`: a batch the control plane refused as invalid). |

The `lumewarp_shared_limits_*` series exist only when
`--shared-limits-redis-url` is set and carry no scope or key labels. The same
URL, namespace and interval carry the session-affinity override exchange;
`lumewarp_session_affinity_sync_errors_total` exists only then too. The
config-stream series move in control-plane mode; `lumewarp_config_info` is
set only in standalone mode. `lumewarp_config_stream_last_message_timestamp_seconds`
exists only on streams that receive heartbeats (the gateway advertises
`stream_heartbeat` and the control plane sends them; `Welcome.heartbeat_interval_ms`
carries the interval). Usage event counters, queue depth, the spool and budget-guard series move in
control-plane mode. Token and spend series move in both modes whenever the
upstream reports usage; control-plane mode forces stream usage where the
upstream supports it.

### Label semantics

- `requested` is the **name the client called**, of any kind, never
  `upstream_model`. Unknown requested names use the fixed label `unknown`; other pre-routing rejections and local
  endpoints use `requested=""` / `model=""`. Arbitrary client names never become
  labels; they are kept only in the usage event.
- `endpoint` is `chat_completions`, `completions`, `responses`, `messages`, `embeddings`,
  `audio_transcriptions`, `audio_translations`, `decisions`, `systemone`,
  `vllm_rerank`, `vllm_v1_rerank`, `vllm_v2_rerank`, `vllm_score`, `vllm_v1_score`,
  `vllm_pooling`, `vllm_classify`, `vllm_tokenize`, `vllm_detokenize`, or `models`; local
  health/admin/other paths use bounded `healthz`, `metrics`, or `other` labels.
- `model` is the configured model name, also in `lumewarp_fallbacks_total`, where
  `router` is the router whose fallback was used, whatever name the client called.
- `team` is the caller key's team id; `""` for anonymous callers, team-less
  keys, and requests rejected before authentication succeeds (401, and 429
  `insufficient_quota`).
- `status` uses `200`, `204`, `400`, `401`, `403`, `404`, `408`, `413`, `429`, `499`,
  `500`, `502`, `503`, `504`, or fallback `other`. A handler dropped **before a
  response exists** records 499; this is a metric label, not a sent HTTP response.
  After headers, a dropped/broken body retains the response's HTTP status.
- `error_source` says who an unsuccessful request is to blame on: `none` for a success,
  `client` (a malformed or unauthenticated request, a 4xx other than 403 and 429, or a client
  that went away), `policy` (403 and 429: a name, a limit or a budget refused it),
  `guardrail` (`content_policy_violation` and `guardrail_unavailable`: a guardrail refused
  the request or could not run),
  `upstream` (an `upstream_*` gateway code, or a non-2xx status the upstream answered and
  the gateway passed through) or `gateway` (everything else, 5xx included).
- `code` is the stable code of the error: one of the gateway's own
  [error codes](./errors.md#gateway); `upstream_<status>` (for example `upstream_503`) for
  a passed-through upstream status; `client_cancelled` when the client dropped before any
  response existed (the 499 `status`, which is not an error code the gateway ever sends);
  empty on success. The set is fixed, so the label cannot grow from client input. The same
  value is the usage event's `error_code`, shown in the [request log](../admin/requests.md).
- `lumewarp_gateway_info` names the gateway by its zone and its control-plane-assigned id;
  a standalone gateway has both empty. A reconnect assigns a new id and removes the old
  series. Join it onto other gateway series on `namespace` and `instance` with
  `group_left(zone)`, as the shipped [alert rules](../operations/alerts-and-incidents.md#rules-that-ship-with-lumewarp) do.
- `lumewarp_rate_limited_total` counts the gateway's own 429 (an LLM request over its
  rpm or tpm limit, or an MCP `tools/call` over the key's rpm), by the scope
  whose limit was hit. A 429 that an upstream answered is `upstream_429` in
  `lumewarp_requests_total`, never here.
- `lumewarp_request_attempts` is observed once per request that reached an upstream
  attempt (a success, a passed-through error or all attempts exhausted); a request refused
  or dropped before routing completes is not observed.
- `kind` in `lumewarp_upstream_errors_total` is `connect`, `protocol` (other upstream request failures), `timeout`
  (response headers), or `stream` (upstream body failure, including non-stream
  response bodies, and an upstream body that stayed silent longer than the
  [stream idle timeout](../operations/gateway.md#stream-idle-timeout), which also records the
  usage `error_code` `stream_idle_timeout`). A truncated 200 response increments `kind="stream"` while
  its request counter still records 200.
- `upstream` in `lumewarp_upstream_auth_total` is the configured upstream name;
  `result` is the auth decision class. The matching `upstream_auth` span carries
  `upstream`, `plugin`, `method`, `result` and `cached`.
- No API-key labels exist. In-flight gauges read the process-lifetime model
  counters at scrape time.

### Timing definitions

These follow the doc comments in [`metrics.rs`](https://github.com/lumewarp/lumewarp/blob/main/gateway/crates/lumewarp-gateway/src/metrics.rs):

- **Request duration:** handler entry through response-body completion or drop,
  including upload, upstream waiting, and stream lifetime. Counters and duration
  are finalized once at completion/drop, not at receipt of response headers.
- **Body read:** only the client body collection interval, including failed,
  timed-out, and cancelled reads. No observation is made if body collection was
  never started (for example an early auth failure or Content-Length rejection).
- **Gateway overhead:** excludes client uploads and all upstream waiting,
  including prefill. For both stream and non-stream responses it is
  `(body_read → upstream sent) + (upstream headers → handler return)`.
  Streams additionally include the first frame's local forwarding work
  `(upstream frame ready → frame forwarded)`. Neither upstream body generation
  nor client socket flush/ACK time is measured. Without routing, it is
  `body_read → handler return` (request start if no body read). Cancelled uploads
  contribute only to body-read duration, not gateway overhead.
- **TTFT:** for successful upstream stream responses, handler entry through the
  first nonempty data frame ready for forwarding to hyper. It includes upload
  and prefill, observes only the first frame, and does not parse SSE tokens or
  measure client socket flush/ACK time.

Overhead histogram finite buckets run from 25 µs to 50 ms. These internal
processing estimates are not the benchmark's difference between gateway and
direct end-to-end latency distributions; see [bench/README.md](https://github.com/lumewarp/lumewarp/blob/main/bench/README.md).
Requests rejected before hyper constructs a handler request (for example an
incomplete HTTP header) do not have endpoint request metrics.

## Control plane

`serve` exposes Prometheus metrics on `LUMEWARP_METRICS_BIND` (default
`127.0.0.1:9465`, text format on any path). Each app owns its own `CollectorRegistry`;
there are no process/platform collectors and no `*_created` series. Labels
are bounded enums only: no key, user, team or gateway ids. Counters move only after the
transaction that makes the event real has committed. The shipped alert rules
and Grafana dashboards consume these names.

### Config compilation and gateway sessions

| Metric | Type | Labels | Updated |
| --- | --- | --- | --- |
| `lumewarp_cp_compile_duration_seconds` | Histogram | None | Per committed compile: snapshot compile + validation, including compiles whose content is unchanged and failed ones. |
| `lumewarp_cp_compile_failures_total` | Counter | None | A compile that raised `CompileError` (outbox rows marked failed; previous version stays current). |
| `lumewarp_cp_config_version` | Gauge | `zone` | Latest published version in each zone: set on publish, and refreshed from `config_versions` every 5 s (covers API rollbacks and restarts). |
| `lumewarp_cp_outbox_pending` | Gauge | `zone` | Pending `config_outbox` rows in each zone; one `COUNT` every 5 s by a background task, never per scrape. |
| `lumewarp_cp_gateway_sessions` | Gauge | `zone` | Connected config-stream sessions per zone in this process. |
| `lumewarp_cp_gateway_acks_total` | Counter | `result` (`ack`, `nack`) | Each valid ACK/NACK of a pending update. Protocol errors are not counted. |
| `lumewarp_cp_gateway_plugins_ignored_total` | Counter | `kind` (`router-strategy`, `upstream-auth`, `a2a-middleware`, `llm-middleware`, `other`) | Entries of a `Hello` ignored: past the per-gateway limit of 128 per kind, an invalid name, or (for `other`) a descriptor whose kind is unusable or a non-plugin capability over its own limit of 64. The stream stays up. |

### Usage ingest and partition retention

| Metric | Type | Labels | Updated |
| --- | --- | --- | --- |
| `lumewarp_cp_usage_events_ingested_total` | Counter | None | Events accepted by a committed `UsageService.Report` (an identical replay is accepted again but not re-costed). |
| `lumewarp_cp_usage_events_skipped_total` | Counter | `reason` (`invalid_event`, `request_id_conflict`, `key_mismatch`) | Events skipped by per-event validation of a committed report: malformed fields; a request id reused with different data in the batch or vs. a stored event; unknown key or key not in the event's team. Batch-level rejections (`INVALID_ARGUMENT`) count nothing. |
| `lumewarp_cp_usage_partitions` | Gauge | None | Daily `usage_events` partitions that exist, refreshed by every maintenance pass. |
| `lumewarp_cp_usage_partitions_created_total` | Counter | None | Partitions created at startup, by the daily pass or on demand for a late event. |
| `lumewarp_cp_usage_partitions_dropped_total` | Counter | None | Partitions dropped by retention (`LUMEWARP_USAGE_RETENTION_DAYS`). |
| `lumewarp_cp_usage_partitions_errors_total` | Counter | `operation` (`startup`, `maintain`, `late_event`) | Failed maintenance passes (the daily pass retries until it succeeds or the next UTC midnight) and failed on-demand partition creation for a late event during ingest (`late_event`, the report then fails). |
| `lumewarp_cp_usage_partitions_late_events_dropped_total` | Counter | None | Events older than retention, discarded instead of stored. |

### Identity, authorization and keys

| Metric | Type | Labels | Updated |
| --- | --- | --- | --- |
| `lumewarp_cp_break_glass_logins_total` | Counter | `result` (`success`, `failure`, `rate_limited`) | Emergency password login attempts. |
| `lumewarp_cp_authz_checks_total` | Counter | `backend`, `decision` (`allow`, `deny`, `error`) | Every `Authorizer.check` and every item of `Authorizer.batch_check` (native batch failures count one `error` per item). `backend` is `LUMEWARP_AUTHZ_BACKEND`. |
| `lumewarp_cp_keys_suspended_total` | Counter | `reason` (`owner_removed`, `owner_deactivated`, `admin`, `owner`) | Keys moved from active to suspended: key reconciler and member removal (`owner_removed`), user deactivation (`owner_deactivated`), `PATCH /keys/{id}` (`admin`/`owner`). |
| `lumewarp_cp_key_reconcile_last_success_timestamp_seconds` | Gauge | None | Unix time of the key reconciler's last fully successful step: no exception, a decision for every owner checked and, with `changes()`, a readable change stream. `0` until the first success; not exported when `LUMEWARP_KEY_RECONCILE_ENABLED=false`. |
| `lumewarp_cp_key_writes_total` | Counter | `operation` (`create`, `rotate`), `result` (`success`, `rate_limited`) | Self-service key writes: a successful committed create/rotate, and an attempt rejected by the in-process per-principal, per-operation limiter. |

### MCP, A2A and control-plane MCP server

| Metric | Type | Labels | Updated |
| --- | --- | --- | --- |
| `lumewarp_cp_mcp_catalog_definitions_total` | Counter | `result` (`approved`, `pending`, `known`) | MCP definitions stored from a gateway `CatalogReport` or Discover now (`known`: the exact hash was already there). |
| `lumewarp_cp_mcp_catalog_discarded_total` | Counter | `reason` (`unknown_target`, `stale_id`, `stale_version`, `hash_mismatch`, `invalid`, `pending_limit`, `definition_limit`, `report_limit`) | Definition reports dropped by validation or bounds. |
| `lumewarp_cp_mcp_definition_reviews_total` | Counter | `action` (`approve`, `reject`) | Administrator decisions on pending definitions. |
| `lumewarp_cp_mcp_discover_requests_total` | Counter | `result` (`ok`, `failed`) | Discover-now calls against an MCP server. |
| `lumewarp_cp_a2a_agent_cards_total` | Counter | `result` (`stored`, `discarded`) | A2A agent cards recorded from gateway reports. |
| `lumewarp_cp_api_mcp_requests_total` | Counter | `method` (`initialize`, `tools/list`, `tools/call`, `ping`, `notification`, `other`), `outcome` (`ok`, `unauthorized`, `forbidden`, `rejected`, `error`) | HTTP requests to the control plane's user-facing MCP endpoint (`/mcp`), by JSON-RPC method and outcome. |
| `lumewarp_cp_api_mcp_tool_calls_total` | Counter | `toolset` (`me`, `keys`, `usage`, `incidents`, `tenancy`, `other`), `kind` (`read`, `write`, `other`), `outcome` (`ok`, `rest_error`, `refused`, `invalid`, `error`, `unknown`) | Control-plane MCP `tools/call`, by toolset and read/write kind; a tool name outside the table is `other`/`other`/`unknown`. |

## PromQL recipes

Error series appear only on their first occurrence, so wrap error numerators in `or vector(0)` when dividing by total traffic.

### Gateway error rate by error source (5 m)

```promql
(
  sum by (error_source) (
    rate(lumewarp_requests_total{error_source!="none"}[5m])
  ) or vector(0)
)
/
ignoring(error_source) group_left()
sum(rate(lumewarp_requests_total[5m]))
```

### p99 gateway overhead and streaming TTFT (5 m)

```promql
# Gateway-only processing overhead by endpoint
histogram_quantile(
  0.99,
  sum by (le, endpoint) (rate(lumewarp_gateway_overhead_seconds_bucket[5m]))
)

# Time to first forwarded SSE frame by called name
histogram_quantile(
  0.99,
  sum by (le, requested) (rate(lumewarp_ttft_seconds_bucket[5m]))
)
```

### Rate-limit and local budget-guard rejections

```promql
sum by (scope) (rate(lumewarp_rate_limited_total[5m]))
sum by (scope_kind) (rate(lumewarp_budget_guard_rejections_total[5m]))
```

### Guardrail denials and WASM plugin latency

```promql
# Guardrail denials and failures by guardrail name
sum by (guardrail, action) (
  rate(lumewarp_guardrail_decisions_total{action!="allow"}[5m])
)

# p99 WASM plugin call latency by kind and plugin
histogram_quantile(
  0.99,
  sum by (le, kind, plugin) (rate(lumewarp_plugin_duration_seconds_bucket[5m]))
)
```

### Control-plane outbox backlog and gateway config drift

```promql
# Zones with uncompiled config changes
lumewarp_cp_outbox_pending > 0

# Gateways behind their own zone's latest published version
(lumewarp_config_version * on(namespace, instance) group_left(zone) max by (namespace, instance, zone) (lumewarp_gateway_info))
  != on(namespace, zone) group_left max by (namespace, zone) (lumewarp_cp_config_version)

# Seconds since the last control-plane message on each gateway stream
time() - lumewarp_config_stream_last_message_timestamp_seconds
```
