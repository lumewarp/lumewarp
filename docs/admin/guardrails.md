# Guardrails

A guardrail inspects an LLM request before the gateway routes it, and allows it,
replaces its body or refuses it. The check is an [`llm-middleware`
plugin](../plugins.md#llm-middleware) plus its settings: an administrator binds
the same guardrail to an org, a team, a key or a catalog name, and every request
those bindings reach runs it. Guardrails apply only to `llm` models — the
chat-completions, completions, responses and messages endpoints. Embedding,
transcription, decision and passthrough requests never run one.

On `POST /v1/messages` the guardrail receives the client's original Anthropic body, not a
translated chat body: `system` is a top-level string or text blocks, and prompt text is
also in `messages[].content`. The endpoint in the request record is `messages`; a plugin
that serves both shapes must handle both.

Guardrails is an installation-admin page in the Admin UI (under **Routing**). It defines,
edits and deletes guardrails; the definitions are readable by every signed-in caller so a
team admin can pick one for a key binding.

![The Guardrails page](/screenshots/guardrails.png)

## A guardrail

| Setting | |
| --- | --- |
| Name | Unique among guardrails, its own namespace (not shared with catalog names). It is the metric label and the name in the request log. |
| Plugin | A loaded `llm-middleware` plugin and its params. The plugin's schema renders the form; the control plane validates the params on write. |
| Mode | `enforce` applies the decision; `monitor` only records it (see [Outcomes](#outcomes)). |
| On error | What a failed call means: `fail_closed` (default) refuses the request, `fail_open` skips that guardrail. |
| Timeout | How long one call may run; `0` means 60 s. The plugin runs in the gateway's WASM sandbox. |
| Max body | The largest request body the plugin may see. Default 4 MiB, at most 32 MiB; a larger body is a failed call, not a truncated one. |

A guardrail sees the request body and a small request record: the name the
client called, the endpoint and whether the client asked for a stream, plus the
team and key ids (empty for an anonymous caller). It never sees headers,
credentials or the model's response, and it has no network, file or clock
access. Standalone gateway YAML has no guardrails: they are a control-plane
feature.

## Which guardrails a request runs

A key carries the guardrails bound to its org, its team and the key itself, in
that order (each level ordered by name). The called name — a model, an alias or
a router — carries its own list; an alias does not inherit its target's. The
request runs the key's list and then the name's list, deduplicated by guardrail
id (the first occurrence wins), so one guardrail bound twice runs once.

<Figure name="guardrail-pipeline" caption="The request runs the key's org, team and key guardrails, then the called name's, deduplicated by id and capped at four; enforce or monitor decides what a deny does, and fail_closed or fail_open what a failed call does." />

At most four run for one request. The control plane refuses a binding that would
take the longest key list plus the longest name list over four, with `409
guardrail_limit`, and rolls the binding back. The key list is counted per team,
keys or not: org and team bindings already fill the slots the team's next key
will get. A snapshot whose list is longer is
refused by the gateway (`INVALID_CONFIG`); nothing is silently dropped.

A request runs only the guardrails that existed when it arrived: changing a
binding publishes a new configuration version, and gateways apply it
asynchronously.

## Where it runs

Guardrails run on the gateway, after the request has been admitted against the
key's requests-per-minute limits and before routing chooses a model or a
fallback. A denied request therefore:

- counts against `rpm` — it is a request the key made;
- charges no tokens and no budget — that happens only after a response reports
  usage;
- never reaches an upstream, so it is not retried and cannot fail over.

A request that is already over its budget or its rpm limit is answered before
any guardrail runs. A pre-flight `tpm` check also runs before the guardrail, but
it only looks at tokens charged by earlier requests: tokens for this one are
charged after the response, and a denial never charges them.

## Outcomes

Each guardrail answers with one of these. The gateway applies the mode and
`on_error` of the guardrail that produced it.

| The plugin says | Enforce | Monitor |
| --- | --- | --- |
| `allow` | The request continues. | The request continues. |
| `rewrite` with a new body | The gateway re-parses the body and sends the new one (subsequent guardrails and the upstream see it). | The rewrite is ignored and not recorded. |
| `deny` with a category and message | The request stops: `400 content_policy_violation`, and the message is the client-visible `error.message`. | The request continues unchanged; the decision is recorded as `monitor_denied`. |
| Nothing — the call failed | `fail_closed`: the request stops with `503 guardrail_unavailable`. `fail_open`: that guardrail is skipped and the request continues, recorded as `error_open`. | Same as `fail_closed`/`fail_open`. |

A call fails when it exceeds its timeout, traps, is skipped because the plugin's
breaker is open after repeated failures, sees a body over `max_body`, or returns
a rewrite that is not a JSON object naming the same `model`, `stream` and
`stream_options.include_usage` request as the original. `fail_closed` records `error_closed`. A `deny` is a decision, not a
failure: it does not trip the breaker.

A rewrite may change anything in the body except `model`, `stream` and whether
`stream_options.include_usage` is true. On `/v1/messages` there is no
`stream_options`: the compared request fields are `model` and `stream`, and the
rewritten `max_tokens` must still be a positive integer. The gateway keeps the name it
resolved, the streaming mode and the usage metering it chose from the original body; a
rewritten body that changes any of them is a failed call. The
session id used by an affinity router is also the original body's.

When several guardrails act on one request, the request log records the most
severe action in this order: `denied`, `error_closed`, `monitor_denied`,
`error_open`, `rewritten`. The first guardrail in execution order wins a tie. A
request that only was allowed records neither an action nor a name.

## Client-visible errors

| Status and code | When |
| --- | --- |
| `400 content_policy_violation` | An enforcing guardrail denied the request. `error.message` is the guardrail's message; its category is on the gateway's span, not in the response. |
| `503 guardrail_unavailable` | A `fail_closed` guardrail failed, or a rewrite changed `model` or `stream`. The response does not include the plugin's error text. |

Both carry `error_source="guardrail"` on `lumewarp_requests_total` and the same
value in the request log's `error_code`. The full list is in [Error
codes](../reference/errors.md).

## Binding and permissions

Guardrails are global definitions; a binding belongs to one zone. The roles that
may bind follow the existing levels:

| Scope | Who |
| --- | --- |
| Org | The org's admins or an installation admin (`org.guardrails.set`). Anyone else gets `404` for the org. |
| Team | An org admin or an installation admin, never a team admin (`team.quota.set`). |
| Key | A team admin of the key's team (or the service account's team), or an org/installation admin. |
| Catalog name (model, alias or router) | An installation admin (`routing.manage`). |

Creating, editing and deleting a guardrail needs `routing.manage` (installation
admin). Reading the definitions is `catalog.read`, and reading the bindings of a
scope follows reading that scope, so a member sees the guardrails attached to
their own keys and an org admin those attached to the org.

A guardrail's plugin is checked against the gateways of every zone it is bound
in. Binding it in a zone for the first time checks that zone's gateways too; when
a connected gateway there lacks the plugin the binding is refused unless forced
(`force: true`, audited as `guardrail.force_save`), and that gateway then skips
every new version with `UNSUPPORTED_FEATURE` until it loads the plugin. A
snapshot carries only the guardrails some key or name in it runs.

Deleting an org, team, key or catalog name removes its bindings with it; only an
explicit detach or a guardrail delete writes a `guardrail.detach` audit row.

In the Admin UI: bind an org on its detail page, a team under its **Settings**
tab, a key in the key dialog, and a catalog name on its edit page. Each toggle
takes effect at once; the list shows how many of the four slots are used.

## Recording and metrics

Each request that a guardrail acted on records `guardrail_action` and
`guardrail_name` in its usage event, so the Requests page shows a **Guardrail**
column and filters by action (`?guardrail=denied`, `rewritten`, `monitor_denied`,
`error_open`, `error_closed`, or `any` for a request any guardrail decided). Requests that
no guardrail acted on have neither field.

The gateway also emits:

| Metric | |
| --- | --- |
| `lumewarp_guardrail_decisions_total{guardrail,action}` | One count per call and action: `allow`, `denied`, `rewritten`, `monitor_denied`, `error_open`, `error_closed`. |
| `lumewarp_guardrail_duration_seconds{guardrail}` | Histogram of one guardrail call. |

There is one `guardrail` span per call (name, action, and the deny category) and
a per-request summary on the request span. The plugin call metrics
(`lumewarp_plugin_calls_total{kind="llm-middleware"}`) come from the plugin host.
The body is never logged.

## Limits

- No I/O: a guardrail can match keywords, patterns and lengths on the text, but
  it cannot call a classifier service.
- Request only: there is no response or stream hook, so a guardrail cannot
  inspect or change what the model returns.
- A rewrite re-parses the body; the gateway does not enforce other fields beyond
  `model`, `stream` and the `include_usage` request.
- Deltas carry guardrail definitions and removals by id, but changes to the
  snapshot's guardrail set still reach a gateway only through the normal config
  stream (a delta when its base is retained, otherwise a full snapshot).

## See also

- [Gateway plugins](../plugins.md#llm-middleware) for the WIT contract, the
  example component and the sandbox.
- [Config stream protocol](../config-protocol.md#guardrails) for
  `Snapshot.guardrails`, `guardrail_ids`, the delta fields and the capabilities.
- [Requests](./requests.md), [Usage](./usage-and-audit.md) and [Audit](./audit.md) for the
  recorded fields.
