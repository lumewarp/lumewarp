# Error codes

## Gateway

On every endpoint except `/v1/messages`, an error the gateway produces has an OpenAI-shaped
body; `code` is stable:

```json
{"error": {"message": "Model not found", "type": "invalid_request_error", "param": null, "code": "model_not_found"}}
```

`type` is `authentication_error` for 401, `permission_error` for 403, `insufficient_quota`
and `rate_limit_error` for the two 429 codes, `upstream_error` for 502 and 504, `api_error`
for 408 and every other 5xx (500, 503 and so on: a fault or a state of the gateway, not of
the request), and `invalid_request_error` otherwise.

On `/v1/messages` the envelope is Anthropic-shaped instead:
`{"type":"error","error":{"type":"…","message":"…","lumewarp_code":"…"}}`. The status
and the code are the same as for the OpenAI shape, with the code in `error.lumewarp_code`;
`error.type` follows Anthropic's table (`invalid_request_error`, `authentication_error`,
`permission_error`, `not_found_error`, `timeout_error`, `request_too_large`,
`rate_limit_error`, `overloaded_error`, `api_error`).

Each code also has a **source**, recorded as `error_source` on
[`lumewarp_requests_total`](./metrics.md#gateway) and with the code in the request log:
`upstream` for the `upstream_*` codes, `policy` for the 403 and 429 codes, `guardrail` for
`content_policy_violation` and `guardrail_unavailable`, `client` for
every other 4xx and `gateway` for 5xx. The code itself is the metric's `code` label and the
usage event's `error_code`. A status that an upstream answered and the gateway passed through
unchanged has no code of the table above; it is recorded as `upstream_<status>`
(`upstream_503`), and a request the client dropped before any response as `client_cancelled`.
A response that an upstream started and then left silent for longer than
`server.stream_idle_timeout_ms` is cut by the gateway and recorded as `stream_idle_timeout`; it
is not an HTTP error code, since the status line was already sent.

<!--@include: ./generated/gateway-errors.md-->

An HTTP error the upstream answers with is passed through unchanged and uses none of these
codes. MCP and A2A report protocol errors as JSON-RPC errors inside a 200 response. A
malformed HTTP request, or a header that takes too long to arrive, is answered by the HTTP
layer and need not have this shape. A failure after the response has started ends the
response; it cannot be turned into an error body.

What a client should do about each is in
[Errors, limits and retries](../using/errors.md).

## Control plane

Every non-2xx response of the management API is:

```json
{"error": {"code": "not_found", "message": "team not found"}}
```

| Status | `code` | When |
| --- | --- | --- |
| 400 | `bad_request` | The request cannot apply to this caller or state. |
| 400 | `model_type_mismatch` | The Playground was asked for a name that is not `llm`. |
| 400 | `upstream_kind_incompatible` | A `passthrough` model was deployed on or paired with an `openai` upstream instead of `vllm` or `openai_compatible`. |
| 401 | `invalid_credentials` | Wrong break-glass password. |
| 401 | `unauthorized` | Missing or invalid credentials. |
| 403 | `csrf_failed` | A cookie-authenticated write without a valid `X-Lumewarp-CSRF`. |
| 403 | `forbidden` | The caller may read the resource but not do this. |
| 403 | `playground_not_allowed` | The key's zone is unavailable or does not allow the Playground. |
| 403 | `routing_detail_forbidden` | Usage or requests asked for served-model, upstream, alias or router detail; only an installation admin sees it. |
| 404 | `not_found` | The resource does not exist, or the caller may not read it. |
| 404 | `user_not_found` | No user has the email given when adding a member. |
| 409 | `conflict` | The current state does not allow the change. |
| 409 | `gateway_config_pending` | A saved Test now or model list waited 5 s, but the saved configuration of the zone was not published, or no capable gateway had applied it. |
| 409 | `guardrail_limit` | Attaching the guardrail would exceed the four-guardrail per-request limit for a key or team in that zone. |
| 409 | `managed_externally` | Memberships belong to the authorization backend. |
| 409 | `model_type_in_use` | A model's type cannot change while a router uses it. |
| 409 | `no_gateway_for_probe` | A saved Test now or model list found no connected gateway on this control-plane process in the upstream's zone that can run it: the gateway must advertise `upstream_probe`, plus `auth:<plugin>` for a plugin upstream and `upstream_models` for a model list (a same-zone gateway that answers probes but lacks `upstream_models` is too old for the model list). |
| 413 | `payload_too_large` | An Alertmanager webhook body exceeds 1 MiB. |
| 422 | `invalid_next` | The login's `next` is not a same-site relative path. |
| 422 | `invalid_payload` | An Alertmanager webhook body is not a valid Alertmanager v4 payload. |
| 422 | `validation_error` | A field is invalid; the message names it. |
| 429 | `rate_limited` | Too many key writes or login attempts; see `Retry-After`. |
| 502 | `playground_gateway_unreachable` | The Playground could not reach the gateway. |
| 502 | `playground_misconfigured` | The Playground gateway rejected the control plane's signed token (for example, mismatched `LUMEWARP_ENCRYPTION_KEY`). |
| 502 | `probe_gateway_gone` | The gateway running a saved Test now or model list disconnected before it answered. |
| 502 | `upstream_unavailable` | A model list failed (the gateway probe failed, the gateway has not applied the upstream's saved configuration or cannot use its credential, or the body is not an OpenAI model list), an unsaved Test now could not open the saved key, or an MCP Discover now failed. |
| 503 | `authz_unavailable` | The authorization backend did not answer. Never treated as a denial. |
| 503 | `playground_disabled` | No gateway URL or encryption key is configured for the Playground in that zone. |
| 503 | `sso_unconfigured` | OIDC login was requested but no issuer is configured. |
| 504 | `probe_timeout` | A gateway did not answer a saved Test now or model list within the upstream timeout, capped at 15 s, plus a 2 s allowance. |

The [control plane API](./control-plane-api.md) lists the statuses of each operation.
