# Endpoints

The complete, generated list is the [Gateway API reference](../reference/gateway-api.md).
This page explains how the endpoints behave.

## Endpoints served

| Endpoint | Serves names of type |
| --- | --- |
| `POST /v1/chat/completions` | `llm` |
| `POST /v1/completions` | `llm` |
| `POST /v1/responses` | `llm` |
| `POST /v1/messages` | `llm` |
| `POST /v1/messages/count_tokens` | Always 404 (see [Token counting](./anthropic-messages.md#token-counting)) |
| `POST /v1/embeddings` | `embedding` |
| `POST /v1/audio/transcriptions` | `transcription` |
| `POST /v1/audio/translations` | `transcription` |
| `POST /v1/decisions` | `decision` |
| `POST /v1/systemone` | `decision` |
| `POST /vllm/rerank` | `passthrough` |
| `POST /vllm/v1/rerank` | `passthrough` |
| `POST /vllm/v2/rerank` | `passthrough` |
| `POST /vllm/score` | `passthrough` |
| `POST /vllm/v1/score` | `passthrough` |
| `POST /vllm/pooling` | `passthrough` |
| `POST /vllm/classify` | `passthrough` |
| `POST /vllm/tokenize` | `passthrough` |
| `POST /vllm/detokenize` | `passthrough` |
| `GET /v1/models` | The names your key may call |

A `passthrough` name is served only by the `/vllm/*` endpoints; see [vLLM root
endpoints](#vllm-root-endpoints).

Calling a name on an endpoint of another type answers 400 `model_type_mismatch`.

The rest of this page describes the OpenAI-shaped endpoints. `/v1/messages` speaks the
Anthropic Messages API and has its own contract, under
[Anthropic Messages](./anthropic-messages.md); the `/vllm/*` endpoints have their own
[contract](#vllm-root-endpoints).

## What the gateway changes

The request must be a JSON object with exactly one string `model` field (for audio, a
multipart form with a `model` part). The gateway replaces `model` with the upstream's
model name and forwards **every other byte unchanged**: field order, whitespace and
fields it has never heard of. Whatever the upstream accepts works, including vLLM's
`extra_body` parameters and guided decoding.

The response is forwarded as it arrives. The one field the gateway rewrites is the
top-level `model`, which is always the name you called, even when a router or a fallback
chose another model.

A request body may be at most 32 MiB.

## Forwarding details

- **Request body.** Collected in full; an oversized `Content-Length` can be refused
  before reading. `stream` may be a boolean, null or absent (null and absent mean false).
  A duplicate `model` or `stream` field is refused, and error messages never echo the
  body.
- **What is rewritten in the request.** Only the raw value of the top-level `model`, and
  `stream_options.include_usage` on a stream the gateway meters when the client did not
  ask for usage. Every other byte is preserved: field order, whitespace, unknown fields,
  nested objects and string escapes.
- **Headers in both directions.** `connection` and the headers it names, `keep-alive`,
  `te`, `trailer`, `transfer-encoding`, `upgrade`, every `proxy-*` and `content-length`
  are removed; framing is the gateway's own. Every response carries
  `x-lumewarp-request-id`; quote it when you ask about a request, because usage, the
  request log and traces are stored under it.
- **Sticky routers.** If a router's traffic split is sticky by header, send the header
  your administrator named to stay on the same split.
- **Request headers.** `expect`, `openai-organization` and `openai-project` are removed.
  `Host` becomes the upstream's authority. The client's `Authorization` is replaced by
  the upstream's credential, or removed when the upstream has none, so your key never
  reaches the upstream.
- **Response headers.** `set-cookie`, `openai-organization` and `openai-project` are
  removed; other end-to-end headers pass through. With tracing on, `traceparent` and
  `tracestate` carry the gateway's span; with it off they pass through.
- **Response body.** Not translated. Data is forwarded as it arrives; the only event
  removed from a stream is the usage chunk the gateway asked for on the client's behalf.
  HTTP chunk boundaries are not guaranteed to match the upstream's.
- **Errors.** Gateway errors have the shape in [Errors](./errors.md). An upstream's own
  HTTP error is passed through unchanged. A failure after the response headers were sent
  ends the response; it cannot become a new status.
- **Paths and methods.** A path the gateway does not serve answers 404 `not_found`. On
  `/mcp` and `/a2a`, a method the path does not serve answers 405: A2A carries
  `method_not_allowed` and `Allow`, and `GET /mcp` on the aggregate endpoint is 405.

## Streaming

Set `"stream": true` as usual. Events are forwarded one by one as the upstream sends them.

To meter streamed requests the gateway may ask the upstream to include usage in the stream.
If you did not ask for it yourself (`stream_options.include_usage`), the extra usage event
is removed before it reaches you, so the stream looks exactly as you requested it.

## vLLM root endpoints

`/vllm/rerank`, `/vllm/v1/rerank`, `/vllm/v2/rerank`, `/vllm/score`, `/vllm/v1/score`,
`/vllm/pooling`, `/vllm/classify`, `/vllm/tokenize` and `/vllm/detokenize` serve names
of type `passthrough`. Each forwards to the same path at the upstream's server root: the
deployment's base URL with one trailing `/v1` removed, followed by the path. A base URL
`http://vllm:8000/v1` therefore maps `/vllm/rerank` to `http://vllm:8000/rerank`,
`/vllm/v1/score` to `http://vllm:8000/v1/score`, and `/vllm/tokenize` to
`http://vllm:8000/tokenize`.

The gateway replaces only the top-level `model` with the deployment's `upstream_model`
and forwards every other byte unchanged. It does not inject `stream_options`, apply
default-body, output-limit or reasoning settings, or run guardrails. The response's
top-level `model`, when present, is the name you called. Unknown paths under `/vllm/`
(for example `load_lora_adapter` or `sleep`) answer 404 before authentication and are
not proxied.

Grants, rpm/tpm limits, budgets, retries, fallbacks and request logging apply as on the
other endpoints. `tokenize` and `detokenize` are free; the other seven can carry a
per-request price plus an input-token price, with the per-request part charged only for a
completed 2xx response. Input tokens are read from the response's `usage`; a `usage`
that has only `total_tokens` (as vLLM's rerank reports it) counts all of them as input.
The Playground does not list these names.

## Settings an administrator may have put on a name

These are configured per model and explain behavior that differs between names; none of
them apply to `passthrough` names:

- **Default body.** Fields merged under your request; your own fields win.
- **Output limit.** A request asking for more output tokens than the model allows is
  refused with 400 before it reaches the upstream.
- **Reasoning effort.** `reasoning_effort` may be forwarded, removed, or replaced by the
  request fields the upstream needs for that level. A router may also supply a default
  level when you send none; your own value wins.

## Anthropic Messages

`POST /v1/messages` accepts Anthropic Messages requests. Its credentials, request and
response translation, streaming events, errors and token counting are on [Anthropic
Messages](./anthropic-messages.md).

## Next

- Handle a refusal: [Errors, limits and retries](./errors.md).
- Use Claude Code against either upstream kind: [Claude Code](./claude-code.md).
- Reach MCP servers and A2A agents: [MCP](./mcp.md) and [A2A](./a2a.md).
