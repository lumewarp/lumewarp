# Errors, limits and retries

## Two kinds of error

1. **The gateway refused or could not complete the request.** On every endpoint except
   `/v1/messages`, the body is OpenAI-shaped and `error.code` is one of the codes below:

   ```json
   {"error": {"message": "Model not found", "type": "invalid_request_error", "param": null, "code": "model_not_found"}}
   ```

2. **The upstream answered with an error.** Its status and body are passed through
   unchanged, so they look like that upstream's errors, not like the table below.

Every response, of either kind, carries `x-lumewarp-request-id`.

On `/v1/messages` the first kind is Anthropic-shaped instead:
`{"type":"error","error":{"type":"not_found_error","message":"Model not found","lumewarp_code":"model_not_found"}}`.
The status and the gateway code are the same as below; the code is in
`error.lumewarp_code`. A vLLM upstream's error is passed through unchanged, and an OpenAI
upstream's error is wrapped in that envelope with its message kept.

## Codes

<!--@include: ../reference/generated/gateway-errors.md-->

## What to do about each

| You get | Meaning | Client action |
| --- | --- | --- |
| 400 | The request is malformed, the name is of another model type than the endpoint, or the body breaks the model's body rules (`max_output_tokens`, `reasoning_effort`, `invalid_body`). | Fix the request. |
| 400 `content_policy_violation` | A guardrail in `enforce` mode denied the request; its message is the guardrail's text. | Do not retry the same request. Change it, or ask the operator which content it refuses. |
| 401 `invalid_api_key` | The key is missing, unknown, expired, suspended or revoked. | Check the key in **My keys** on Home. Do not retry. |
| 403 `model_not_allowed` | The name exists but your key is not granted it. | Ask a team admin. `GET /v1/models` lists what you may call. |
| 404 `model_not_found` | Nothing has that name. | Check the spelling against `GET /v1/models`. |
| 429 `rate_limit_exceeded` | A requests-per-minute or tokens-per-minute limit is used up. | Wait `Retry-After` seconds, then retry. |
| 429 `insufficient_quota` | The month's budget is spent. | Do not retry; ask for a higher budget. |
| 502 `upstream_auth_failed` | The upstream's outbound auth plugin failed, timed out or returned a header the gateway refuses, on the last attempt left after retries and fallbacks. | Not a client error; retrying usually does not help. Give the operator the `x-lumewarp-request-id`. |
| 502, 504 | The upstream failed or timed out after the gateway's own retries. | Retry with backoff. |
| 503 | The gateway has no configuration yet, or the model is recovering from failures. | Retry with backoff. |
| 503 `upstream_credential_missing` | Every upstream that could serve the call is missing its credential on this gateway (or the MCP server or A2A agent you called is). | Not a client error; retrying does not help until an operator fixes it. Give the operator the `x-lumewarp-request-id`. |
| 503 `guardrail_unavailable` | A guardrail failed (timeout, trap, open breaker, oversized body, or a rewrite that changes `model` or `stream`) under `fail_closed`. | Retry with backoff; if it persists, give the operator the request id. |

## Limits

A key can be limited in requests per minute and tokens per minute, at four levels: its
org, its team, its owner and the key itself. The lowest value applies in the key's zone,
and the same org or team can have different limits in another zone. **Home** shows your
effective limits for the selected zone. See [Keys, limits and
budgets](../admin/keys-and-limits.md#the-quota-hierarchy) for how the values are resolved.

Limits are counted in each gateway. Without a shared Redis, several gateways each allow
the full limit, so the total you can reach is higher than the configured number.
[Shared rate limits](../operations/gateway.md#shared-rate-limits) explains the Redis mode.

## Budgets

A budget is an amount per UTC calendar month, checked at the org, the team and the key's
owner within the key's zone. Spend is added up from usage reports a few seconds after each
request, and the gateway also counts the requests it completes itself, so the cut-off is
close but not exact: a key can be refused slightly early or overshoot slightly, and a
request already streaming is never cut. The gateway keeps enforcing the budget while the
control plane is unreachable. See [Keys, limits and
budgets](../admin/keys-and-limits.md#org-budgets) for the per-zone accounting.

## Retries

When a router has a retry policy, the gateway retries a failed attempt on another member or
a fallback, but only **before any byte of the response reached you**. A stream that has
started is never restarted. So a client-side retry is still useful for errors you receive,
and should honor `Retry-After` on a 429.

## Next

- See every status and its body: [Gateway API](../reference/gateway-api.md).
- Use Claude Code, which has its own retry choices: [Claude Code](./claude-code.md).
- Read what a guardrail can do: [Guardrails](../admin/guardrails.md).
