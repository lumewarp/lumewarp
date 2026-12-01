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
`{"type":"error","error":{"type":"invalid_request_error","message":"…","lumewarp_code":"model_not_found"}}`.
The status and the gateway code are the same as below; the code is in
`error.lumewarp_code`. A vLLM upstream's error is passed through unchanged, and an OpenAI
upstream's error is wrapped in that envelope with its message kept.

## Codes

<!--@include: ../reference/generated/gateway-errors.md-->

## What to do about each

| You get | Meaning | Client action |
| --- | --- | --- |
| 400 | The request is malformed, or the name is of another model type than the endpoint. | Fix the request. |
| 401 `invalid_api_key` | The key is missing, unknown, expired, suspended or revoked. | Check the key under **My keys**. Do not retry. |
| 403 `model_not_allowed` | The name exists but your key is not granted it. | Ask a team admin. `GET /v1/models` lists what you may call. |
| 404 `model_not_found` | Nothing has that name. | Check the spelling against `GET /v1/models`. |
| 429 `rate_limit_exceeded` | A requests-per-minute or tokens-per-minute limit is used up. | Wait `Retry-After` seconds, then retry. |
| 429 `insufficient_quota` | The month's budget is spent. | Do not retry; ask for a higher budget. |
| 502 `upstream_auth_failed` | The upstream's outbound auth plugin failed, timed out or returned a header the gateway refuses, on the last attempt left after retries and fallbacks. | Not a client error; retrying usually does not help. Give the operator the `x-lumewarp-request-id`. |
| 502, 504 | The upstream failed or timed out after the gateway's own retries. | Retry with backoff. |
| 503 | The gateway has no configuration yet, or the model is recovering from failures. | Retry with backoff. |
| 503 `upstream_credential_missing` | Every upstream that could serve the call is missing its credential on this gateway (or the MCP server or A2A agent you called is). | Not a client error; retrying does not help until an operator fixes it. Give the operator the `x-lumewarp-request-id`. |

## Limits

A key can be limited in requests per minute and tokens per minute, at
four levels: its org, its team, its owner and the key itself. The lowest value applies in
the key's zone; the same org or team can have different limits in another zone. The Admin
UI's **My keys** page shows your effective limits for the selected zone.

Limits are counted in each gateway. If the installation runs several gateways without a
shared Redis, the total you can reach is higher than the configured number.

## Budgets

A budget is an amount per UTC calendar month, checked at the org, the team and the key's
owner within the key's zone. Budgets in other zones are separate. Spend is added up from usage reports a few seconds after each request, and the gateway
also counts the requests it completes itself, so the cut-off is close but not exact to the
request: a key can be refused slightly early or overshoot slightly, and a request already
streaming is never cut. The gateway keeps enforcing the budget while the control plane is
unreachable.
