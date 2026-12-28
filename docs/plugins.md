# Gateway plugins

A plugin is a WebAssembly component that changes one behaviour of the data plane: which member of a router serves a request, how the gateway authenticates to an MCP server, an A2A agent or an LLM upstream, what an A2A request or response contains, or whether an LLM request is allowed, rewritten or denied before routing. It is loaded from a directory at startup, so shipping one is a file and a restart, not a gateway build; the Rust SDK targets `wasm32-wasip2`. `gateway/wit/plugin.wit` fixes the function signatures; this page is the reference for writing a plugin and for the host that runs it.

Built-ins are native code inside the gateway, reported as plugins so the control plane and the UI handle them the same way.

## Kinds and capabilities

| `kind` | World | Directory | Capability | Built-ins |
| --- | --- | --- | --- | --- |
| `router-strategy` | `lumewarp:plugin/router@1.0.0` | `LUMEWARP_ROUTER_PLUGIN_DIR` | `strategy:<name>` | `weighted`, `least_in_flight`, `lowest_latency`, `vllm_load` |
| `upstream-auth` | `lumewarp:plugin/auth@1.0.0` | `LUMEWARP_AUTH_PLUGIN_DIR` | `auth:<name>` | `none`, `static_bearer`, `passthrough` |
| `a2a-middleware` | `lumewarp:plugin/middleware@1.0.0` | `LUMEWARP_A2A_MIDDLEWARE_DIR` | `a2a_middleware:<name>` | none |
| `llm-middleware` | `lumewarp:plugin/llm@1.0.0` | `LUMEWARP_LLM_MIDDLEWARE_DIR` | `llm_middleware:<name>` | none |

For `upstream-auth`, the built-ins exist only for MCP servers and A2A agents. An LLM upstream accepts only a WASM plugin; a static bearer there is the upstream's API key field.

One file is one plugin: it implements exactly one world and exports `manifest()`. A name is configuration — a router stores it in `strategy`, an MCP server, A2A agent or LLM upstream in `auth.plugin`, an A2A agent also in `middleware.plugin`, and a guardrail in `GuardrailPolicy.plugin` — so renaming or repurposing one is a breaking change.

The gateway advertises `strategy:<name>`, `auth:<name>`, `a2a_middleware:<name>` or `llm_middleware:<name>` for every plugin it has, built-ins included. The gateway also advertises `mcp` and `a2a`: a snapshot that carries an MCP server requires `mcp`, and one that carries an A2A agent requires `a2a`. Requiring a capability the gateway does not advertise is NACKed `UNSUPPORTED_FEATURE`; using a field without its capability is `INVALID_CONFIG`. See "Routing capabilities" in [config-protocol.md](config-protocol.md).

A router strategy runs on the LLM request path, so the four built-in strategies are dispatched inline; an LLM request reaches WebAssembly when a guardrail (`llm-middleware`) is attached, when a router names a WASM strategy, or when its upstream has a WASM auth plugin whose result is not cached. Traffic splits, retries, fallbacks, stickiness and circuit breakers belong to the gateway, never to a strategy.

For the MCP and A2A wire protocols, session sealing, definition review and agent card rewriting, see [MCP and A2A protocol](./reference/mcp-a2a-protocol.md).

## Loading

The gateway reads the four directories during startup, before it applies any configuration (a persisted snapshot in control-plane mode, the YAML in standalone mode). Every file whose name ends in `.wasm` in a directory is loaded, its `manifest()` is called once, and the result is checked; other files are ignored, and a variable that is unset or empty loads nothing of its kind.

The gateway refuses to start when a file

- does not implement the world its directory expects, or declares a `kind` other than that directory's;
- declares a name that is already taken in that kind, by another file or by a built-in;
- declares an ABI the gateway does not host (it hosts 1);
- has a manifest that is not a JSON object with the fields below, or has an unknown field, an invalid `kind` or a `name` outside `^[a-z][a-z0-9_]{0,62}$`;
- has a `title` over 200 characters, a `description` over 2000, or a control character in either;
- has a schema over 16 KiB or outside the subset, router metadata on a kind that has none or missing on a router strategy, or an unknown `needs` signal;
- cannot be loaded as a component at all.

A configured directory that is missing or unreadable is fatal too. The error names the file and the reason; a gateway never skips one silently.

There is no hot reload. The files are read once, so replacing a plugin means writing the new file and restarting the process (the pod, under Kubernetes). A call never reads a directory.

`lumewarp plugins` prints the numeric proto kind, name and title of every plugin the process would have, built-ins included; `--json` prints the descriptor array it reports in `Hello`. It reads the directories without contacting the control plane, so it is the check to run against a candidate file set before deploying.

Standalone YAML and a snapshot name plugins by the same names: `routers[].strategy` for a router, and the plugin reference in an MCP server's auth, an A2A agent's middleware or an LLM upstream's auth. The same load-time checks apply in both modes.

## The manifest

`manifest()` returns one JSON object. A router strategy with settings:

```json
{
  "abi": 1,
  "kind": "router-strategy",
  "name": "cheapest_first",
  "title": "Cheapest first",
  "description": "Use the eligible member with the lowest declared input price.",
  "params_schema": {
    "type": "object",
    "properties": {
      "max_input_price_nano_usd_per_mtok": {
        "type": "integer",
        "title": "Max input price (nano-USD per Mtok)",
        "minimum": 1
      }
    },
    "additionalProperties": false
  },
  "router": {
    "uses_weight": false,
    "needs": [],
    "member_schema": {
      "type": "object",
      "properties": {
        "input_price_nano_usd_per_mtok": {
          "type": "integer",
          "title": "Input price (nano-USD per Mtok)"
        }
      },
      "additionalProperties": false
    }
  }
}
```

| Field | Meaning |
| --- | --- |
| `abi` | `1`: the plugin ABI, which is the major version of the WIT package. |
| `kind` | `router-strategy`, `upstream-auth`, `a2a-middleware` or `llm-middleware`. Must match the world the file implements and the directory it is in. |
| `name` | `^[a-z][a-z0-9_]{0,62}$`, unique within the kind, built-ins included. The suffix of the capability. |
| `title`, `description` | Shown in the UI, as plain text. `title` is at most 200 characters, `description` at most 2000, and neither may contain control characters; a manifest over either refuses to load. |
| `params_schema` | JSON Schema of the settings `configure` receives: `Router.params_json` for a router strategy, `PluginRef.params_json` for the other three kinds. At most 16 KiB, inside the subset below. |
| `needs_body` | `upstream-auth` only: whether `authorize` receives the LLM request body. Defaults to `false`, which sends an empty body for LLM traffic; MCP and A2A always carry it. |
| `router` | Router strategies only; absent for the other kinds. |
| `router.uses_weight` | Whether member weights matter. `false` hides them in the UI; the gateway keeps them either way. |
| `router.needs` | Gateway signals the strategy reads: `latency`, `vllm_load`. Static, so it is known without configuring anything. |
| `router.member_schema` | JSON Schema of `RouterMember.params_json`, same limits. |

The Rust SDK builds this object from `register!` and `schemars`, so a manifest cannot drift from the code that reads the settings; see [Writing a plugin](#writing-a-plugin).

### What the gateway reports

`Hello.plugins` carries a `PluginDescriptor` per plugin, built-ins included with `builtin: true` and an empty `wasm_sha256`. A router descriptor flattens the manifest (`params_schema_json`, `router.uses_weight`, `router.needs`, `router.member_schema_json`); the other kinds have no `router`. The descriptor adds the hex sha256 of the file and a `digest` that changes whenever any other field does. `Hello.plugin_abi` carries the ABI. `supported_capabilities` gains `strategy:<name>`, `auth:<name>`, `a2a_middleware:<name>` or `llm_middleware:<name>` for every plugin.

`digest` and `wasm_sha256` are diagnostic: nothing verifies them against the content, and nothing is trusted, cached or skipped because of them.

### Control-plane validation

A write is a router, an MCP server, an A2A agent, an LLM upstream or a guardrail that names a plugin. Every save path applies the same rule:

| Situation | What the write gets |
| --- | --- |
| No gateway reports it and it is not built in | 422. `force` does not help. |
| A connected gateway lacks it | 422 listing them. `force: true` saves and audits a forced save naming the missing gateways (`router.force_save`, `upstream.force_save`, `mcp_server.force_save`, `a2a_agent.force_save` or `guardrail.force_save`). Each such gateway NACKs `UNSUPPORTED_FEATURE` and skips every version that references the plugin, key revocations included, until it is upgraded or the reference goes away; the other gateways keep receiving them. |
| Gateways with different schemas (rolling upgrade) | The settings must pass every connected gateway's schema. Forms show the newest connected one. |
| No gateway connected | Built-ins validate against the descriptors committed with the control plane; other plugins against the most recent report from any gateway. |
| Stored settings fail a schema after an upgrade | For a router, MCP server or A2A agent, the entity reads `config_invalid: true` with `config_problems`; the data is not altered, and writes that do not touch the plugin or its settings still save. An LLM upstream has no such field: the gateway's `configure` refuses that version. |

A rollback re-checks restored routers, MCP servers and A2A agents; it restores an LLM upstream's plugin without re-checking it, so a gateway lacking the plugin NACKs that version.

Which gateways count: one gateway row represents one accepted config stream. The control
plane assigns its id in the stream's first `Welcome`; every reconnect gets a new id and row.
Any number of gateways may share the zone's fixed environment token. A disconnected row
remains for 24 hours and is then deleted with its plugin reports. A disconnected gateway
does not block a write, but its last descriptor may be used for validation when no gateway
is connected. A plugin or capability is available for writes only while every connected
gateway reports it. Plugin reports are scoped to their gateway row, not to the token value.

Each gateway counts for at most 128 plugins per kind: descriptors first, then that kind's capabilities, with the names above. The rest of a `Hello` is ignored, logged and counted by the control plane; the stream stays up.

Schemas are untrusted data from a gateway: capped at 16 KiB each, restricted to the subset before use — so there is no `$ref` to fetch and no regex to run — and rendered only as text. A bad schema in `Hello` never affects the stream.

### Compatible changes

Under one name, change a schema only by **adding optional fields**. Anything else — removing or renaming a field, making one required, narrowing a type or range — needs a **new plugin name**: stored settings under the old name would turn `config_invalid`, and gateways on the new build would NACK them.

A change that leaves the schema alone is free: rewrite the body, rebuild the file, and the descriptors differ only in `digest` and `wasm_sha256`. Gateways may run different versions of the same plugin while an upgrade rolls out; stored settings that pass every connected gateway's schema keep working.

## Schema subset

The SDK derives JSON Schema from the same structs `configure` deserializes, with `schemars`, and normalizes it. `Option<T>` is an optional `T`; an integer `format` becomes `minimum`/`maximum` bounds, intersected with any declared ones, so they match the Rust integer type; a nested struct is inlined; doc comments become `description`.

**Schema annotations create no runtime checks.** `#[schemars(range(min = 1))]` changes only the emitted schema: serde ignores it, and `configure` is called with whatever deserializes. A snapshot and standalone YAML both reach `configure` without passing the schema. `configure` must enforce every limit the schema states, and a boundary payload list through each path is how to prove it, as `gateway/plugins/router/priority-failover/testdata/boundaries.json` does.

| Allowed | |
| --- | --- |
| Types | `string`, `integer`, `number`, `boolean`, arrays of strings, one level of nested objects |
| Keywords | `title`, `description`, `default`, `required`, `enum` (string, integer, number), `minimum`, `maximum`, `additionalProperties: false`, `x-lumewarp-widget` on a string array |

Everything else is outside it: `HashMap`, `Vec<u32>`, enums with data, `regex`, `length`, two levels of nesting, any `format` other than the integer ones (`Ipv4Addr` emits `format: ipv4`, which the control plane would not check), a range the type cannot hold or `minimum` above `maximum` (`range(max = 1000)` on a `u8` narrows to 255; `range(min = 300)` on it has no valid value). The test `register!` generates fails `cargo test` in the plugin crate, naming the field. Add `assert_schema_subset::<T>()` yourself for a helper type.

An `Option<T>` deserializes `null` as absent, but its schema says only `T`, so the control plane refuses an explicit `null`: leave the field out.

If a schema outside the subset or above 16 KiB reaches the control plane, it is not used: the UI falls back to a JSON editor and only `configure` validates those settings. Properties are listed by name, not in declaration order, because JSON objects are stored sorted.

## Sandbox

Plugins run as wasmtime components. Instances are pooled: a call checks one out, and two calls never run in one instance at the same time. An instance is configured from the stored settings when it is created, not per request.

A request-path plugin call is cancelled by its configured timeout or when the request goes away. The timeout defaults to 60 s and is set per use; there is no fixed request-path limit in code other than that default. WASM calls run asynchronously and yield through the epoch mechanism, so a slow plugin delays only the request that called it and never occupies a tokio worker. An infinite loop therefore holds that request until the timeout expires or its client disconnects. Slowness is visible in `lumewarp_plugin_duration_seconds`, not as an error result.

The timeout is configured like an LLM route's: `Router.plugin_timeout_ms` for a WASM router strategy, `PluginRef.timeout_ms` for an MCP server's or A2A agent's `auth` and for an A2A agent's `middleware`, and `Upstream.auth.plugin.timeout_ms` for an LLM upstream; `0` means 60 s. Built-in plugins ignore it, and the UI exposes the field on each form. These are plugin call timeouts, not the MCP server's, A2A agent's or upstream's `timeout_ms` (the upstream HTTP request timeout). The async call is wrapped in a timeout; when it expires the in-flight call is dropped, that Store is discarded, and the call is counted `timeout`. Waiting for a pool instance counts towards the timeout. An auth plugin's `http-fetch` runs inside the auth call's timeout.

Each instance is capped at 32 MiB of memory. All plugin instances together share a process-wide budget, 1 GiB by default, set with `LUMEWARP_PLUGIN_MEMORY_LIMIT_BYTES`; the Store limits also bound table elements, tables and instances, and an over-limit `table.grow` returns -1. The number of idle instances is bounded, and one target's pool may run at most a quarter of the calls the budget admits, so a stuck plugin cannot take that gate from the others.

Instances are reused across requests and across keys. A guest's globals, statics and heap state persist for the life of the instance, so a plugin must not rely on them for correctness and must not keep a key's, team's or request's data in them: two calls in one instance can belong to different keys. Only configuration-derived values computed in `configure` belong in long-lived state; do not add request- or key-derived data to it.

No WASI implementation is linked. The host links every `wasi:*` import a component declares to a stub that traps when called, so a component built with the normal Rust `wasm32-wasip2` standard library still loads, but it has no filesystem, network, environment variables, clock or entropy: a call into one of those imports traps. The only other imports a component may declare are `lumewarp:plugin/types@1.0.0` and, for `upstream-auth` only, the `host` interface; any other unknown import refuses the plugin at startup. A component never touches a socket, a file or the process environment directly.

The guest also traps if it reaches WASI for entropy or time: `HashMap::new()` (its `RandomState` asks `wasi:random`), `println!` (stdout) and `Instant::now()` (clock) all trap. Use a fixed hasher (`BuildHasherDefault`) or `BTreeMap`; only an `upstream-auth` plugin has `host.now-unix-ms()` for time.

Failure behaves per kind:

| Kind | A trap | A timeout | An error |
| --- | --- | --- | --- |
| `router-strategy` | Treated as `pick` returning `none`: the request takes the gateway's fall-through paths. | Same fall-through as a trap. | A `pick` cannot return an error. |
| `upstream-auth` | 502 and an auth failure. An LLM upstream answers 502 `upstream_auth_failed`. | MCP/A2A: 504. An LLM upstream answers 502 `upstream_auth_failed`. | 502 and an auth failure; an LLM upstream uses `upstream_auth_failed`. |
| `a2a-middleware` | The client gets 502; when the response stream is already under way, its last event is a JSON-RPC error instead. | The client gets 504; when the response stream is already under way, its last event is a JSON-RPC error instead. | The hook's `rpc-error`, or a result the gateway refuses, is sent as a JSON-RPC error; on a stream already under way, as its last event. |
| `llm-middleware` | The guardrail's `on_error`: `fail_open` skips it, `fail_closed` answers 503 `guardrail_unavailable`. | Same as a trap. | A `deny` is a decision, not a failure: `enforce` answers 400 `content_policy_violation`, `monitor` records it and continues. |

A breaker pauses a plugin after consecutive trap, error or timeout results; while it is open, a router `pick` does not run and takes the fall-through paths.

Calls are counted and timed:

| Metric | |
| --- | --- |
| `lumewarp_plugin_calls_total{kind,plugin,result}` | Every request-path call into a plugin. `result` is `ok`, `error` (the plugin returned an error), `trap` or `timeout` (the call's configured timeout expired). A router `pick` returning `none` because it rejected every candidate is `ok`: it answered. |
| `lumewarp_plugin_duration_seconds{kind,plugin}` | Histogram of the same calls, in seconds; a slow plugin is visible here. |

`manifest` and `configure` run at startup or when a version is applied and are not counted in these metrics. Built-ins run inline and are not counted. No label carries a key, team or request, so cardinality is fixed by the loaded plugins. Request-path calls also appear under the request's span in a trace.

LLM upstream auth also has `lumewarp_upstream_auth_total{upstream,result}` (`ok`, `cached`, `plugin`, `timeout`, `trap`, `header` or `configure`) and the `upstream_auth` span with `upstream`, `plugin`, `method`, `result` and `cached`. `cached` is a cache hit that did not enter the sandbox; `ok` is a WASM call that answered. The plugin call and duration metrics cover the WASM calls.

## Router strategies

`configure` runs once per router when a snapshot is applied, and when standalone YAML is loaded. An error refuses the whole version — a NACK `INVALID_CONFIG` — and the plugin's text is never part of the NACK, because a plugin can put its settings in it. Parse and precompute here, not in `pick`. `configure` receives every member of the router through all its traffic splits (`router-info.members`), in declaration order. The value it returns lives as long as the router's settings and is dropped when the router changes or disappears.

`pick` runs on the request path, once per attempt: no I/O, deterministic given the candidates, the request and the RNG draws the gateway supplies for that call. Return a candidate's `index`, or `none` when none is acceptable; the gateway then takes its fall-through paths (another attempt, a fallback, or the error a request with nothing left gets). The candidates are the eligible models only. The `pick` timeout is `Router.plugin_timeout_ms` (0 = 60 s; built-in strategies ignore it); a timeout is treated like a trap and takes the same fall-through paths.

**`member-index`, not `index`, for member tables** (`member_index()` and `index` in the SDK). `index` is the position in the current pool, which differs per traffic split, and it is what `pick` returns. `member_index()` is the position in `router-info.members` and in the member list `configure` received; it counts through all splits in order, so a model listed in two splits is two members with their own settings.

`router.needs` decides what the gateway collects: `latency` fills `latency-ewma-us`, `vllm_load` fills `load`. A signal that is not declared is absent on every candidate, and an absent signal is the plugin's own case to handle.

Request headers are opt-in through a reserved field. `params.headers` lists the header names the strategy may read; it belongs to the platform, so the gateway reads it and removes it before `configure`, and a struct does not declare it — `deny_unknown_fields` does not reject it. `request-info.headers` holds those names only, lowercased. Credential headers (`authorization`, `proxy-authorization`, `cookie`, `set-cookie`, `x-api-key`, `x-lumewarp-key`) are refused by the control plane and the gateway whatever a schema says.

To give the UI a header picker for a field of your own, mark it:

```rust
#[schemars(extend("x-lumewarp-widget" = "header-list"))]
#[serde(default)]
pub copy_headers: Vec<String>,
```

The control plane applies the same credential rule to such a field. There is deliberately no prompt or body interface.

## Upstream auth

An upstream-auth plugin produces the headers the gateway sends to one MCP server (`McpServer.auth`), one A2A agent (`A2aAgent.auth`) or one LLM upstream (`Upstream.auth`). An LLM upstream accepts only a WASM plugin: `none`, `static_bearer` and `passthrough` are MCP/A2A-only there, and a static bearer stays `api_key_ref` or the sealed API key.

The WIT package remains `lumewarp:plugin@1.0.0`; `traffic` is `mcp`, `a2a` or `llm`. Rebuild a component against this WIT to serve LLM traffic, and restart the gateway after replacing the file.

Every outbound request is prepared by one header policy. The gateway removes the client's `X-Lumewarp-Key`, `Cookie` and `Proxy-Authorization`. It removes `Authorization` too, unless the selected built-in is `passthrough` (MCP/A2A only), which forwards it unchanged. A WASM plugin therefore starts from a request with no client credentials and returns headers that are added, replacing same-named ones. A returned header that is hop-by-hop, or is `Host`, `Content-Length`, `Cookie`, `Mcp-Session-Id`, `MCP-Protocol-Version`, `A2A-Version`, `Last-Event-ID` or starts with `X-Lumewarp-`, is refused: the call counts as an auth failure and the client gets 502.

| Built-in (MCP/A2A only) | Behaviour |
| --- | --- |
| `none` | Adds no credential header. |
| `static_bearer` | Sends `Authorization: Bearer <token>`, from `UpstreamAuth.secret_ref` (the name of a gateway environment variable) or `UpstreamAuth.secret_ciphertext` (sealed like `Upstream.api_key_ciphertext`, HKDF info `lumewarp/upstream-auth-secret/v1`). The ciphertext is opened when the snapshot is applied, never per request. |
| `passthrough` | Forwards the client's `Authorization` unchanged, so the upstream sees the user's own token. Its result is never cached. |

On an LLM upstream only a WASM plugin is allowed. Its `configure` receives the upstream's `base_url`; `authorize` is called for each attempt with the request's method, the actual endpoint URL, the request headers and, when the manifest sets `needs_body`, the exact body. Retries and fallbacks authorize the upstream each attempt targets. Upstream health checks, vLLM metric scrapes, a saved upstream Test now and the model list call it with `GET` and an empty body; a model `chat_check` or a model saved Test now passes its typed probe body when the manifest sets `needs_body`.

A WASM plugin is configured once per target, not once per request; a `configure` error refuses the version, as for a router strategy. `authorize` is called for a request whose headers are not cached. It returns the headers to add — replacing same-named ones — and `cache-ms`:

- The cache key is the traffic (`mcp`, `a2a` or `llm`), the target identity (`McpServer.id`, `A2aAgent.id`, or the LLM upstream's name; an upstream has no separate id) and the digest of the plugin's settings. Applying a snapshot with different settings is a new key; deleting the target drops its entries.
- `cache-ms` bounds how long the gateway reuses the result without calling `authorize` again. `0` means do not cache, and is required whenever the result depends on the request — a body signature, for instance. For LLM traffic the body is available only when the manifest sets `needs_body`. The gateway caps the value at one hour. Nothing renews an entry, so a rotation or a revocation upstream is not noticed until it expires: keep the value as short as the exchange costs.

The call timeout is `McpServer.auth.plugin.timeout_ms`, `A2aAgent.auth.plugin.timeout_ms` or `Upstream.auth.plugin.timeout_ms` (0 = 60 s; built-in auth plugins ignore it). It is not the server's, agent's or upstream's `timeout_ms`, which bounds the upstream HTTP request.

On an LLM upstream a configure failure, plugin error, trap, timeout or refused header fails that attempt without contacting the upstream. The router's retry and fallbacks then apply as for a connect error, but the failure gives the model no circuit-breaker verdict or latency sample: the plugin failed, not the model. When no attempt is left, the client gets the earlier attempt's response if one was kept, otherwise 502 `upstream_auth_failed`, and the request is recorded in usage and the request log as a 502 `upstream_error`. Health checks and metric scrapes treat the same failure as a failed probe.

The plugin's headers are sent to every URL the gateway calls for the upstream: `base_url`, and also `health_check.url` and `metrics_url` when they point elsewhere. A static API key or bearer is sent only to the origin of `base_url`. Do not point those at a host that must not see the credential.

The `host` interface, for this kind only:

| Function | |
| --- | --- |
| `http-fetch(request)` | One HTTP request for a token exchange or a verification call. The URL must be under an origin listed in the reserved `params.allowed_origins` (absolute, no path); anything else fails without a connection. Redirects are not followed, and response bodies are truncated at 1 MiB. It runs inside the auth call's timeout. |
| `secret(name)` | The value of the environment variable `LUMEWARP_PLUGIN_SECRET_<NAME>`, or `none` when it is unset or not allowed. `NAME` matches `^[A-Z0-9_]+$`, and only variables with the `LUMEWARP_PLUGIN_SECRET_` prefix are visible; the host does not scope them per plugin, so put the plugin's name in the name, as in `LUMEWARP_PLUGIN_SECRET_HMAC_SIGNATURE_KEY`. |
| `now-unix-ms()` | The current time, for a signed timestamp. |

`params.allowed_origins` is reserved in the same way as `params.headers`: the gateway reads it and removes it before `configure`, so a struct does not declare it. Without it a plugin cannot fetch anything.

**No secrets in params.** Settings go into the snapshot, the API and the audit trail, and every gateway persists them to disk. Never put a credential there: `static_bearer` takes its token from `secret_ref` or `secret_ciphertext`, a WASM plugin reads `LUMEWARP_PLUGIN_SECRET_*` through `secret()`. `allowed_origins` names origins, not credentials.

A plugin never sees the client's credentials: `authorization`, `x-lumewarp-key`, `cookie` and `proxy-authorization` are absent from `outbound-request`. `passthrough` is a built-in, so no plugin is involved in it.

## A2A middleware

At most one per agent: `A2aAgent.middleware`, which requires `a2a_middleware:<name>`. `configure` runs once per agent when a configuration is applied, and the value is dropped when the agent changes or disappears. An error refuses the version, as for a router strategy. The call timeout is `A2aAgent.middleware.timeout_ms` (0 = 60 s).

The pipeline for one request is fixed: authenticate the key, check the agent grant, parse the JSON-RPC request and require A2A v1.0 (`A2A-Version: 1.0`; missing or other gets `-32009`), unwrap task and context ids, run `on-request`, re-check its result, remove the client's credential headers, run the outbound auth, and send. The re-check refuses, as a JSON-RPC error, a result that

- changes the method (the body's method must equal the `method` argument);
- adds or removes a task or context id field;
- adds push-notification configuration;
- is not a JSON-RPC message of the same shape; or
- exceeds the body bound (4 MiB for a request, 16 MiB for a non-streaming response, 1 MiB per SSE event).

Hooks see upstream ids: the gateway unwraps ids before `on-request` and wraps them after `on-response` and `on-stream-event`, so a hook never sees an `lwt.` id. Id fields are the A2A `taskId`, `contextId`, `referenceTaskIds` and the `id` a task request names; the check does not rewrite arbitrary JSON values. On a response, the output's set of task and context ids must be a subset of the input's: removing an id is allowed, adding one is refused. Each SSE event is handled on its own.

| Hook | |
| --- | --- |
| `on-request(method, body)` | The JSON-RPC request body before it goes upstream, with upstream ids. Return the body to send. |
| `on-response(method, body)` | A whole, non-streaming JSON-RPC response body, with upstream ids. Return the body to send back. |
| `on-stream-event(method, data)` | One SSE event's `data`: a JSON-RPC response object of a streaming method, with upstream ids. Return the data to send, or `none` to drop the event. |

`method` is the v1.0 JSON-RPC method name (`SendMessage`, `SendStreamingMessage`, `GetTask`, `ListTasks`, `CancelTask`, `SubscribeToTask`, `GetExtendedAgentCard`).

A hook returns an `rpc-error` instead of a body: the client receives a JSON-RPC error with that `code` and `message`, and an `on-request` error stops the call before it goes upstream. When the stream is already under way, the error is sent as its last event. A trap or a timeout fails as [Sandbox](#sandbox) describes.

Dropping an event is how a middleware removes content — an artifact part of a given MIME type, for example — without rewriting the ones around it. Only a `TaskArtifactUpdateEvent` may be dropped; returning `none` for any other event type is an error, because the task and status events around it carry the stream's state.

A middleware sees the method and the bodies, and nothing else: no headers, no settings beyond its own params, no I/O.

## LLM middleware

A guardrail is a WASM component that inspects the LLM request body before routing and allows it, replaces it or denies the request. At most four run for one request: the key's bindings (org, then team, then key) followed by the bindings of the called name (model, alias or router), deduplicated; `GuardrailPolicy` carries the plugin, its settings, `mode` and `on_error`. A snapshot that carries a guardrail requires `guardrail` and `llm_middleware:<name>`; a gateway without the plugin NACKs that version for itself only. `configure` runs once per guardrail when a version is applied and the value is dropped when the policy changes or disappears; an error refuses the version. The call timeout is `GuardrailPolicy.plugin.timeout_ms` (0 = 60 s). Standalone YAML has no guardrails.

The gateway parses the request body and resolves the called name before the call, so `request-info` names the called name and the endpoint; `served-model` is `none` because routing has not run yet. For `POST /v1/messages` the endpoint is `messages` and the body is the client's original Anthropic Messages body, where `system` is a top-level string or text blocks and prompt text is also in `messages[].content`; a plugin that handles both shapes must look in both places. A body larger than the guardrail's `max_body_bytes` (default 4 MiB, at most 32 MiB) fails without entering the sandbox. `on-request` returns `allow`, a replacement body or a `deny`. The gateway re-parses a replacement body and treats a changed `model` or `stream` field, or a changed `stream_options.include_usage` request, as a failed call; the original name's grants, type check and rate-limit decision still apply. The host bounds a `deny`: `category` is `[a-z0-9_-]`, truncated to 64 bytes, otherwise `other`; `message` is truncated to 1 KiB and is what the client sees in `enforce` mode (`400 content_policy_violation`). A `monitor` guardrail records the decision and continues unchanged, and its `rewrite` is not applied. A host failure (trap, timeout, open breaker, oversized body or rewrite) follows `on_error`: `fail_open` skips the guardrail, `fail_closed` answers 503 `guardrail_unavailable`. A deny is a decision, not a failure, and does not trip the breaker.

| Hook | |
| --- | --- |
| `on-request(request-info, body)` | The request body before routing, with the called name, the optional served model, team and key ids (empty when anonymous), the endpoint and whether the client asked for a stream. |

The decision is recorded in the usage event (`guardrail_action`, `guardrail_name`), in the `guardrail` span and in the plugin call metrics; the body is never logged. A guardrail sees the body and its own settings, and nothing else: no headers, no credentials, no I/O.

The world is `llm` and the exported interface is `llm-middleware`: `manifest`, `policy-info`, `request-info`, the `request-action` variant (`allow` or `rewrite(list<u8>)`), the `deny` record and the `policy` resource (`configure`, `on-request`). The WIT field is written `%stream` because `stream` is a keyword in the current WIT grammar; the ABI name and the generated field are `stream`. There is no host import.

The example `pii-redact` finds email addresses and phone numbers with small hand-written ASCII scanners rather than the `regex` crate: `regex` builds a `std::collections::HashMap` whose seed asks WASI for entropy, which traps inside the sandbox like any other `HashMap::new()` (see [Sandbox](#sandbox)). A plugin that needs a real regex should enable a fixed-seed hasher or use a matcher that does not allocate one.

## Writing a plugin

`gateway/crates/lumewarp-plugin-sdk` has the WIT bindings, `register!`, the schema helpers and the subset assertion. A router strategy:

```rust
use lumewarp_plugin_sdk::{
    Candidates, ConfigError, Configure, Needs, RequestInfo, RngCore, RouterInfo, Strategy,
};
use schemars::JsonSchema;
use serde::Deserialize;

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Params {
    /// Skip members with more requests in flight than this.
    #[schemars(title = "Max in flight", range(min = 1))]
    pub max_in_flight: Option<u32>,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct MemberParams {
    /// Lower numbers are used first.
    #[schemars(title = "Priority", range(min = 1))]
    pub priority: u32,
}

pub struct PriorityFailover {
    max_in_flight: usize,
    /// By `Candidate::member_index`: stable across traffic-split pools.
    priorities: Box<[u32]>,
}

impl Configure<Params, MemberParams> for PriorityFailover {
    fn configure(
        _: &RouterInfo<'_>,
        params: Params,
        members: &[MemberParams],
    ) -> Result<Self, ConfigError> {
        // The annotation above creates no runtime check: standalone YAML skips the schema.
        if params.max_in_flight == Some(0) {
            return Err(ConfigError("max_in_flight must be at least 1".into()));
        }
        if members.iter().any(|m| m.priority == 0) {
            return Err(ConfigError("priority must be at least 1".into()));
        }
        Ok(Self {
            max_in_flight: params.max_in_flight.map_or(usize::MAX, |max| max as usize),
            priorities: members.iter().map(|m| m.priority).collect(),
        })
    }
}

impl Strategy for PriorityFailover {
    fn pick(
        &self,
        _: &RequestInfo<'_>,
        candidates: &Candidates<'_>,
        _: &mut dyn RngCore,
    ) -> Option<usize> {
        candidates
            .iter()
            .filter(|c| c.in_flight() <= self.max_in_flight)
            .min_by_key(|c| self.priorities[c.member_index()])
            .map(|c| c.index)
    }
}

lumewarp_plugin_sdk::register! {
    kind: "router-strategy",
    name: "priority_failover",
    title: "Priority failover",
    description: "Use the lowest priority number that is healthy.",
    uses_weight: false,
    needs: Needs::default(),
    params: Params,
    member_params: MemberParams,
    strategy: PriorityFailover,
}
```

The SDK's router traits are the gateway's read-only policy views, so a policy can be unit-tested natively; the generated component glue converts to and from the WIT records. `Candidate::index` is the pool position `pick` returns, and `Candidate::member_index()` indexes the per-member settings `configure` received.

Each kind has one configuration trait and one behaviour trait:

| Kind | Traits |
| --- | --- |
| `router-strategy` | `Configure<Params, MemberParams>` and `Strategy` |
| `upstream-auth` | `ConfigureAuth<Params>` and `Authenticator` |
| `a2a-middleware` | `ConfigureMiddleware<Params>` and `Middleware` |
| `llm-middleware` | `ConfigureLlmMiddleware<Params>` and `LlmMiddleware` |

`Strategy::pick` takes `&RequestInfo`, `&Candidates` and `&mut dyn RngCore` and returns `Option<usize>`; `Configure::configure` takes `&RouterInfo`, the params and one member-params value per member. `Authenticator::authorize` takes an owned `OutboundRequest` and returns `Result<AuthResult, String>`; `ConfigureAuth::configure` takes `&TargetInfo` and the params. `Middleware`'s hooks take the method as a `String` and the body as `Vec<u8>` and return `Result<Vec<u8>, RpcError>`, or `Result<Option<Vec<u8>>, RpcError>` for the stream event; `ConfigureMiddleware::configure` takes `&AgentInfo` and the params. `LlmMiddleware::on_request` takes `llm_types::RequestInfo` and the body as `Vec<u8>` and returns `Result<llm_types::RequestAction, llm_types::Deny>`; `ConfigureLlmMiddleware::configure` takes `&llm_types::PolicyInfo` and the params.

| `register!` field | Meaning |
| --- | --- |
| `kind` | Which world the crate implements (`"router-strategy"`, `"upstream-auth"`, `"a2a-middleware"` or `"llm-middleware"`), and therefore which directory its file belongs in. |
| `name`, `title`, `description` | The manifest fields, with the name rules above. |
| `uses_weight`, `needs` | Router strategies only: the manifest's `router` metadata. Both may be omitted, which means `false` and `Needs::default()`. |
| `params` | The type `configure` receives, and what `params_schema` comes from. `lumewarp_plugin_sdk::NoParams` when there are none. |
| `needs_body` | `upstream-auth` only: the manifest's `needs_body`; true when `authorize` reads the LLM request body. Omitted means false. |
| `member_params` | Router strategies only: the per-member type, and what `member_schema` comes from. |
| `strategy` / `authenticator` / `middleware` | The type implementing the kind's trait (`a2a-middleware` and `llm-middleware` both use `middleware:`). |

The other three kinds use the same fields, without `member_params`, `uses_weight` or `needs`. Each has its own `Params` type and a type implementing the kind's traits:

```rust
lumewarp_plugin_sdk::register! {
    kind: "upstream-auth",
    name: "hmac_signature",
    title: "HMAC signature",
    description: "Sign each upstream request with a shared secret (x-hmac-signature).",
    needs_body: true,
    params: Params,
    authenticator: HmacSignature,
}

lumewarp_plugin_sdk::register! {
    kind: "a2a-middleware",
    name: "strip_artifacts",
    title: "Strip artifacts",
    description: "Drop stream events that carry an artifact of a chosen MIME type.",
    params: Params,
    middleware: StripArtifacts,
}

lumewarp_plugin_sdk::register! {
    kind: "llm-middleware",
    name: "pii_redact",
    title: "PII redact",
    description: "Redact or deny email addresses and phone numbers in LLM requests.",
    params: Params,
    middleware: PiiRedact,
}
```

`register!` generates the component's `manifest()` and its world exports from these fields and `schemars`, and a `cargo test` test that fails when a schema leaves the subset. Use at most one `register!` per crate: one crate is one component and has one manifest.

### Example and test components

The examples and test fixtures are the `gateway/plugins` submodule, from
[`lumewarp/lumewarp-plugins`](https://github.com/lumewarp/lumewarp-plugins); a clone without
`--recurse-submodules` needs `git submodule update --init` first. The paths below are inside it.

| Path | Kind |
| --- | --- |
| `gateway/plugins/router/priority-failover` | `router-strategy`; unit tests and boundary payloads |
| `gateway/plugins/router/cheapest-first` | `router-strategy`; Python-derived pick table |
| `gateway/plugins/router/loop-test` | `router-strategy`; always loops, for the timeout test |
| `gateway/plugins/router/misbehave-test` | `router-strategy`; answers an ineligible index or hangs in `configure`, for host tests |
| `gateway/plugins/auth/hmac-signature` | `upstream-auth`; signs each request with `x-hmac-signature`, secret from `secret()`, `needs_body: true`; serves MCP, A2A and LLM upstreams |
| `gateway/plugins/auth/noop-test` | `upstream-auth`; returns no headers |
| `gateway/plugins/auth/fixture` | `upstream-auth`; cache, `http-fetch`, `secret`, error and timeout modes |
| `gateway/plugins/a2a-middleware/noop-test` | `a2a-middleware`; passes bodies through |
| `gateway/plugins/a2a-middleware/strip-artifacts/fixtures/misbehave` | `a2a-middleware`; method, id, push, drop and slow modes |
| `gateway/plugins/llm-middleware/pii-redact` | `llm-middleware`; redacts or denies email addresses and phone numbers in request text with hand-written scanners (no regex crate: its hash map traps in the sandbox) |
| `gateway/plugins/llm-middleware/pii-redact/fixtures/misbehave` | `llm-middleware`; pass, deny, trap, spin and stuck-`configure` modes |

`loop-test`, `misbehave-test`, `noop-test`, `fixture` and the `misbehave` fixtures are test
fixtures, built only with `--tests`; the two router strategies, `hmac-signature`,
`strip-artifacts` and `pii-redact` are examples built by default.

`cheapest-first` is also the worked example of `.claude/skills/port-router-to-rust/SKILL.md`, which turns a policy that already runs in Python into a plugin crate.

### Build and test

```sh
cd gateway
cargo test --manifest-path plugins/router/priority-failover/Cargo.toml

rustup target add wasm32-wasip2      # once per machine
cargo build --release --target wasm32-wasip2 \
  --manifest-path plugins/router/priority-failover/Cargo.toml
```

`cargo test` runs the schema test and the crate's unit tests: the router examples test `pick` against a table in `testdata/`, and `configure` against boundary payloads, because the schema enforces nothing at runtime.

The example crates are their own Cargo workspace (`[workspace]` in `Cargo.toml`), so the build writes the component to the crate's target directory: `plugins/router/priority-failover/target/wasm32-wasip2/release/lumewarp_plugin_priority_failover.wasm` (the crate name with underscores). Copy it into the directory for its kind and restart the gateway; `lumewarp plugins --json` then shows the descriptor the gateway reports in `Hello`.

`bash gateway/plugins/build.sh` builds the example components it lists (the two router strategies, `hmac-signature`, `strip-artifacts` and `pii-redact`) and copies them to `gateway/target/plugins/<kind>/<name>.wasm`; `--tests` also builds the seven test fixtures into `gateway/target/plugins-test/<kind>/`. A new crate is built with the `cargo build` command above.

To install the examples without building them, use the `ghcr.io/lumewarp/lumewarp-plugins:<version>` image: it holds the five examples at `/plugins/<kind>/<name>.wasm`, and its entrypoint copies them into `/mnt/plugins`. Helm runs it as an init container when `gateway.plugins.image.repository` is set ([Gateway plugins](./operations/helm.md#gateway-plugins-wasm)).

Deploy the plugin to every gateway first. A gateway without it NACKs every version that references it, and the control plane refuses a write that names it unless the write is forced; see [Control-plane validation](#control-plane-validation).

`bench/` compares Lumewarp with LiteLLM running the same routing policy and reports the difference; it sets no plugin performance budget. The A6 scope-overhead workload shows what a WASM strategy costs on the request path.
