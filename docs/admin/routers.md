# Routers

A router is a global name that spreads requests over member models with a strategy, and adds
retries, fallbacks and traffic splits. Each zone compiles that definition against its own
model deployments: members without a deployment there are dropped with a warning, and a
router with no remaining members is unavailable in that zone. The same model can therefore be
routed differently in different zones. This page lists the settings and their rules; how
each behaves at request time is described under [Retry and health behavior](#retry-and-health-behavior).

<Figure name="router-attempts" caption="A request picks a traffic split, then a member through the strategy; retries try the other members and splits, then fallbacks, and only failures before the first response byte can trigger another attempt." />

![Editing a router](/screenshots/router-edit.png)

## Settings

Settings that compile 1:1 into the snapshot:

| API field | Where | Snapshot / default |
| --- | --- | --- |
| `health_url`, `health_check {interval_ms, timeout_ms, unhealthy_threshold, healthy_threshold}` | upstream | `Upstream.health_check`; `null` = no active probing; a null `health_url` probes `<base_url>/models` (trailing slash trimmed, path kept); null thresholds = 3 / 1 |
| `circuit_breaker {failure_threshold, open_ms}` | upstream | `Upstream.circuit_breaker`; `null` = never opens; `{}` = gateway defaults (5 failures, 30000 ms). Breaker state is per model |
| `metrics_url` | upstream | `Upstream.metrics_url` for `vllm_load`; `null` = base URL minus `/v1` plus `/metrics` |
| `strategy`, `params` | router | `Router.strategy`, a name: `weighted`, `least_in_flight`, `lowest_latency` (EWMA), `vllm_load`, or a router-strategy plugin a gateway reports; `Router.params_json` |
| `members [{model_id, weight, params}]` | router | `Router.members`. Weight is per router; only `weighted` reads it |
| `retry {max_attempts, retry_on_status, total_timeout_ms}` | router | `Router.retry`; `null` = one attempt. `max_attempts: null` is emitted as 0, which the gateway reads as its default of 2 |
| `fallback_model_ids` (ordered) | router | `Router.fallbacks` (model names). Needs `retry` with at least 2 attempts |
| `traffic_split [{name, weight, members}]` | router | `Router.traffic_split`; with a split the router's own `members` stay empty |
| `sticky` (`none`/`header`/`team`/`key`), `sticky_header` | router | `Router.sticky` / `sticky_header` |
| `session_affinity` | router | `Router.session_affinity`; off by default ([session affinity](#session-affinity)) |

Validation mirrors the gateway's snapshot checks so an accepted write never makes a gateway
NACK (422 otherwise): health interval >= 1000 ms and 0 < timeout < interval, path absolute
without query/fragment; `metrics_url` plain http(s) without userinfo or query; `max_attempts` 1..5,
statuses 400..599 and unique; members and fallbacks exist, are models and are unique; at most
16 splits, names 1..32 of `[A-Za-z0-9_.-]` and unique, each split non-empty, weights >= 0
summing to more than 0; `sticky_header` (an HTTP header name, stored lower-case) required iff
`sticky=header`, and any sticky mode needs a split; a `weighted` router needs a positive total
member weight per split (or over its members without a split). PATCH replaces lists
that are given and keeps omitted fields; `retry: null` removes the policy and leaving
`sticky=header` drops the sticky header. A `session_affinity_header` in a router create or
update body is accepted and ignored.

## Strategies and plugins

A router is global, so its strategy is validated against the gateways of the default
`LUMEWARP_ZONE` zone: a write has no zone to ask for. It is checked against the schema those
gateways report in `Hello.plugins`, and against the committed built-in manifest, so built-ins
work with no gateway connected. An unreported strategy or a schema failure is 422. A
connected gateway of that default zone lacking the strategy is 422 unless the write has
`force`, audited as `router.force_save`, because that gateway will NACK the version and skip
every version that references it; the other gateways still receive them. Stored rows that
fail the current schema read `config_invalid: true` with `config_problems` and are not
modified. The same rule is what an MCP server's, A2A agent's or LLM upstream's auth plugin
(kinds `upstream-auth` and `a2a-middleware`) is validated against. Full rules: [gateway
plugins](../plugins.md).

| Strategy | Picks | Needs | Use when |
| --- | --- | --- | --- |
| `weighted` | A member by weight. A split is chosen separately by its own weight, then the strategy picks inside it. | A positive total weight per split (or over the members when there is no split). | You want a fixed traffic share, canary or A/B ratio. |
| `least_in_flight` | The member with the fewest requests in flight. | Nothing beyond the members. | Request durations vary and you want the gateway to spread concurrency. |
| `lowest_latency` | Power-of-two-choices on EWMA time to response headers × (in-flight + 1); 5% of picks are random. | Nothing beyond the members. | You want latency-aware balancing without vLLM metrics. |
| `vllm_load` | Power-of-two-choices on queue depth, KV-cache usage in 5% buckets and in-flight requests. | A vLLM scrape (`metrics_url`, or the derived `/metrics`). A failed or stale scrape falls back to in-flight only. | The upstreams are vLLM and expose `vllm:num_requests_waiting` / KV-cache metrics. |
| a WASM router strategy | Whatever the plugin decides. | The plugin on the gateways and its `params` schema. | You need a custom policy. |

`lowest_latency` and `vllm_load` still respect eligibility: unhealthy, open-circuit,
cooling-down and already-tried members are skipped before the strategy picks. Every strategy
picks inside the chosen split; the split itself is chosen once by weight (sticky when
configured), as described under [Load-aware routing and traffic
splits](#load-aware-routing-and-traffic-splits).

The compiler lists a capability in `required_capabilities` exactly when a field needs it
(the gateway's rule). Strategy support is checked against the gateways of the default zone;
upstream health and model probes are also aggregated within each zone. Capabilities include
`health_check`, `circuit_breaker`, `vllm_load` (a metrics URL), `retry`, `fallbacks`,
`traffic_split` (split or sticky), `session_affinity` and `strategy:<name>` for every
strategy in use. `lowest_latency` requires `strategy:lowest_latency`; it has no separate
capability.

## Reasoning default

A router's `reasoning_default_level` is added to a request that sends no `reasoning_effort`
(absent or null; `reasoning.effort` on `/v1/responses`), before the serving member's own rule
runs; a client value still wins, and an alias of the router inherits the level. The level must
be one every member, traffic-split member and fallback accepts: a `passthrough` or `strip`
model accepts any level, and a `mapped` model exactly the levels it maps.
`RouterOut.accepted_reasoning_levels` reports that intersection (`null` = any level). A router
edit that changes its members, splits or fallbacks, or a model edit that changes its reasoning,
is refused with 422 naming the router when it would remove the router's default level from
the intersection. The Playground offers the intersection for a router and its aliases, and the
standard OpenAI levels (`minimal`, `low`, `medium`, `high`) when the router accepts any level.

## Retry and health behavior

Only connect failures, timeouts before headers, and configured statuses can cause
another attempt. Streams **never** retry after upstream headers, even before the
first event; no response-body error is retried. The buffered request body is
reused; only model/usage splicing is repeated. Retry-enabled requests retain one
copy of the request headers for replay; routers without retries move their headers
directly and have no replay allocation.

An attempt prefers an untried, healthy model with a closed (or available
half-open) circuit, using the router's strategy. It then tries fallbacks in order
with their own strategies. Already-tried models are reused only after the
untried candidates are exhausted. `Retry-After` on 429/503 accepts integer seconds
or an HTTP date and cools down that model across requests, for at most 60 s
and never longer than its breaker's `open_ms` when one is configured. Retries skip
cooling models rather than sleeping, including when the cooldown exceeds
the remaining total timeout. A new client request may still make its first
attempt there if necessary. If subsequent transport attempts fail, the last received
upstream response is returned, and the request sample, usage capture and
in-flight reservation belong to the attempt that produced it (the following failed
attempt's reservation is released).

An attempt cut short by the router's `total_timeout_ms` (the deadline, not the
upstream's own `timeout_ms`, ended it) is not a model failure: it records no
breaker failure (an interrupted half-open trial is abandoned, not failed) and no
latency penalty. It still counts as `outcome="timeout"` in
`lumewarp_upstream_attempts_total` and `kind="timeout"` in
`lumewarp_upstream_errors_total`, and the client gets 504.

Breaker state is keyed by model name and survives snapshot swaps. Healthy
fallbacks can be selected immediately when every primary is unhealthy/open.
If **every** candidate is unhealthy/open, routing deliberately fails open and
tries a model anyway; it does not turn a total backend outage into a
permanent local rejection. An already-running half-open trial is never duplicated:
fail-open selection skips that model and uses another candidate (503 if
there is none). `outcome="circuit_open"` counts each open/half-open candidate at
most once per client request, labelled with the client's model (also for
fallback models). Active probes are diffed on accepted snapshot swaps by
upstream, URL, settings and credentials: unchanged probes keep running with
their consecutive failure/success counts and schedule (key-only deltas do not
reset or re-probe them); only removed or changed probes are stopped and only new
or changed ones started. Probes never increment request/attempt/usage metrics.

## Load-aware routing and traffic splits

- `lowest_latency`: each model keeps an EWMA of time to response headers
  (weight 1/5 per sample) of successful attempts. Connect errors, timeouts and
  5xx/429 responses add a penalty sample of `max(elapsed, 2 x current, 1 s)`;
  other 4xx are ignored. A pick is power-of-two-choices on
  `EWMA x (in_flight + 1)`, so concurrent load spreads roughly inversely to
  latency instead of piling onto the fastest model. A model without
  samples costs 0 (it is explored first), and 5% of picks are uniformly random
  so a model that was slow once is re-measured. The EWMA is per model
  across endpoints (a non-stream completion's headers arrive after generation,
  a stream's after the first token), keyed by name and kept across swaps.
- `vllm_load`: one background task per upstream used by a `vllm_load` router
  GETs its metrics URL every second (900 ms timeout, 8 MiB cap) and reads
  `vllm:num_requests_waiting` and `vllm:kv_cache_usage_perc` (or the older
  `vllm:gpu_cache_usage_perc`). Series whose `model_name` label equals the
  model's `upstream_model` are used when present, else all series; queue
  depth is summed and KV usage maximized across engines. A pick is
  power-of-two-choices on `(waiting, KV usage in 5% buckets, in_flight)`. If
  either candidate's last scrape failed or is older than 3 s, the two are
  compared on in-flight requests only. A failed scrape counts in
  `lumewarp_vllm_scrape_failures_total` and invalidates the values at once.
  Scraping never happens on the request path; on accepted snapshot swaps
  scrapers are diffed like health probes (unchanged ones keep running).
- `traffic_split`: the split is chosen once per request (counted in
  `lumewarp_split_requests_total`). With `sticky`, the input is hashed with a
  fixed-seed 64-bit hash (FNV-1a + SplitMix64 finalizer) and mapped onto the
  cumulative weights, so the same session/team/key keeps its split across
  requests, gateway restarts and replicas while the weights stay unchanged
  (changing weights moves only part of the users). Without sticky input the
  split is drawn at random. Retries first try the other models of the
  chosen split, then the other splits in declaration order, then fallbacks.
  If every model of the chosen split is unhealthy/open, the request moves
  to another split before any fallback.

Hot-path cost: picks read relaxed atomics only (no locks, no allocation); warm
`lowest_latency`, `vllm_load` and sticky-split picks and retries take no allocation.
`lowest_latency` adds one clock read and one CAS per attempt, only for models behind such a
router. The EWMA gauge is computed when `/metrics` is scraped, not per request.

Each client request records one request sample and one usage capture, attributed
to its final model. Abandoned attempts release their in-flight reservations.
Response `model`: a successful response carries the name the client called, whichever model
served it, retries and fallbacks included. The top-level JSON `model` (or, for SSE, each event's
`data` JSON `model`) is replaced by a streaming scanner that buffers nothing, so a response of
any size passes through without a cap, and `Content-Length` gives way to chunked encoding.
When the called name equals the serving model's `upstream_model`, the scanner is skipped; an
upstream that answers with a more specific name (`gpt-4o` answered as `gpt-4o-2024-08-06`) is
then seen as is. Error responses are never rewritten. A response the upstream compresses despite
the removed `Accept-Encoding` is forwarded as is and counted in
`lumewarp_response_model_rewrite_compressed_total`. The full decision table is in the
[config protocol](../config-protocol.md).

## Session affinity

`session_affinity` routes every request that carries a session id to the same member
model. The member is chosen by weighted rendezvous hashing over the eligible members, so
every replica picks the same model without shared state, and the strategy (including the
load-aware ones) does not pick on that attempt. Affinity works with or without a traffic
split: with a split, `sticky` still chooses the split when set, while with `sticky: none`
the session id also pins the split; the member is then chosen inside it. Retries and
fallbacks keep their order; an attempt that excludes already-tried models hashes over the
remaining ones.

Session id sources, first usable value wins:

1. header `x-lumewarp-session-id`;
2. the first other request header, in the order the request carries them, named
   `x-session-id` or `x-<name>-session-id`, where `<name>` is letters, digits and hyphens
   (header names are case-insensitive), for example `x-claude-code-session-id`;
3. the top-level JSON string body field `session_id` (JSON endpoints; multipart requests
   use headers only).

A value that is empty or over 256 bytes is skipped and the next candidate is tried. A header
name sent more than once is read by its first value only. With no usable value the request has no session and routes as if affinity were off. The id is never
stored or logged; only its 64-bit hash is kept.

When a request carries several session headers, the first one in the request wins; a
client chooses explicitly by sending `x-lumewarp-session-id`.

**Moving.** When the hashed-best member is ineligible (unhealthy, breaker open, cooling
down or already tried), the session lands on the next-scored eligible member and that move
is remembered per `(router, session hash)` in a bounded process-local table (100,000
entries by default, idle TTL one hour, refreshed on use). Later requests use the moved
member while it stays eligible, so a session does not flip back when its original member
recovers; when the moved member becomes ineligible the hash is re-run over the eligible
members and the override is updated. Only a first attempt records a move; a retry's
exclusion is transient, so a session served by a retry returns to its hashed member on the
next request. The table never makes a request wait: under lock contention a lookup falls
back to the hash and a move may go unrecorded, and a full table evicts an entry close to
expiry.

**Redis.** With `LUMEWARP_SHARED_LIMITS_REDIS_URL` set, a background task (never the
request path) publishes local overrides under `{lw:<namespace>}:affinity:<router>` and
merges the other gateways' entries every sync tick, the newest expiry winning, so
replicas converge on a move they did not see themselves. Expired entries are deleted from
Redis during the sync. A use refreshes an override's idle TTL on that gateway only, so
another gateway may let it expire up to one TTL earlier. When Redis is unavailable each
gateway keeps its own overrides and the hash still sends every replica's first request to
the same member.

The table is bounded by `LUMEWARP_SESSION_AFFINITY_MAX_ENTRIES` (default `100000`) and
entries idle out after `LUMEWARP_SESSION_AFFINITY_TTL_SECONDS` (default `3600`).
`lumewarp_session_affinity_total{router,result}` counts `hash`, `override`, `moved` and
`none` per request, `lumewarp_session_affinity_overrides` gauges live entries, and
`lumewarp_session_affinity_sync_errors_total{reason}` counts Redis sync failures.
