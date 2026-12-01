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
| `POST /v1/messages/count_tokens` | Always 404 (see [Anthropic Messages](#anthropic-messages)) |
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

The sections below describe the common request and response behaviour. `/v1/messages`
speaks the Anthropic Messages API and has its own contract, under [Anthropic
Messages](#anthropic-messages); the `/vllm/*` endpoints have their own
[contract](#vllm-root-endpoints).

## What the gateway changes, and what it leaves alone

The request must be a JSON object with exactly one string `model` field (for audio, a
multipart form with a `model` part). The gateway replaces `model` with the upstream's model
name and forwards **every other byte unchanged**: field order, whitespace and fields it has
never heard of. Whatever the upstream accepts works, including vLLM's `extra_body`
parameters and guided decoding.

The response is forwarded as it arrives. The one field the gateway rewrites is the
top-level `model`, which is always the name you called, even when a router or a fallback
chose another model.

A request body may be at most 32 MiB.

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

## Headers

- Send `Authorization: Bearer lw-…`. It is replaced by the upstream's own credential; your
  key never reaches the upstream.
- Every response carries **`x-lumewarp-request-id`**. Quote it when you ask about a request:
  usage, the request log and traces are stored under it.
- `openai-organization` and `openai-project` are removed in both directions, as are
  `set-cookie` on responses and hop-by-hop headers. Other headers pass through.
- If a router is sticky by header, send the header your administrator named to stay on the
  same traffic split.

## Exact forwarding rules

For operators and client authors who need the precise contract:

- **Request body.** Collected in full, at most 32 MiB (an oversized `Content-Length` can be
  refused before reading). It must be a JSON object with exactly one string `model`;
  `stream` may be a boolean, null or absent (null and absent mean false). A duplicate
  `model` or `stream` field is refused. Error messages never echo the body.
- **What is rewritten in the request.** Only the raw value of the top-level `model`, and
  `stream_options.include_usage` on a stream the gateway meters when the client did not ask
  for usage. Every other byte is preserved: field order, whitespace, unknown fields, nested
  objects and string escapes.
- **Headers in both directions.** `connection` and the headers it names, `keep-alive`, `te`,
  `trailer`, `transfer-encoding`, `upgrade`, every `proxy-*` and `content-length` are
  removed; framing is the gateway's own.
- **Request headers.** `expect`, `openai-organization` and `openai-project` are removed.
  `Host` becomes the upstream's authority. The client's `Authorization` is replaced by the
  upstream's credential, or removed when the upstream has none.
- **Response headers.** `set-cookie`, `openai-organization` and `openai-project` are
  removed; other end-to-end headers pass through. With tracing on, `traceparent` and
  `tracestate` carry the gateway's span; with it off they pass through.
- **Response body.** Not translated. Data is forwarded as it arrives; the only event removed
  from a stream is the usage chunk the gateway asked for on the client's behalf. HTTP chunk
  boundaries are not guaranteed to match the upstream's.
- **Errors.** Gateway errors have the shape in [Errors](./errors.md). An upstream's own HTTP
  error is passed through unchanged. A failure after the response headers were sent ends the
  response; it cannot become a new status.
- Paths and methods the gateway does not serve answer 404, not 405.

## Anthropic Messages

`POST /v1/messages` speaks the Anthropic Messages API, so Claude Code and other Anthropic
clients can call Lumewarp without an OpenAI adapter. It serves `llm` names; grants, the
model-type check, retries, fallbacks, rpm/tpm, budgets and guardrails behave as they do on
the chat-completions endpoint. A router may mix upstream kinds: the gateway chooses
passthrough or translation for each attempt, so two calls served by the same router can
differ in thinking blocks and cache usage.

### Credentials

Send the Lumewarp key either as `Authorization: Bearer lw-…` (as on every endpoint) or as
exactly one non-empty `x-api-key: lw-…` header. Both headers are accepted when they carry
the same key (Claude Code's `apiKeyHelper` sends both); two different keys, or two
`x-api-key` headers, answer 401. `x-api-key` is accepted only here,
is never forwarded upstream, and does not accept a Playground (`lwpg.…`) token, which is
verified only as a bearer.

### Request

The body must be an Anthropic Messages body: `model` is a string and `max_tokens` is a
required positive integer. `max_tokens` missing, zero or not an integer answers 400
`invalid_request_error` before grants, limits and routing; a value above the model's
output limit is refused with 400 `max_output_tokens`. The body may be at most 32 MiB.
`stream: true` streams.

### A vLLM upstream is passed through

When the member that serves the attempt is on a `vllm` upstream, the gateway sends the
body to `<base>/messages` natively. It replaces only the value of `model` with the
deployment's `upstream_model`, applies the output limit, forwards the query string
(`?beta=true` included) and the `anthropic-version` and `anthropic-beta` headers, removes
`x-api-key`, and authenticates with the upstream's credential. The response is passed
through unchanged apart from the model name: top-level `model` in a JSON body, and
`message.model` in a stream's `message_start`. Thinking blocks, signatures, cache usage
and errors are the upstream's. The model's `default_body` and reasoning settings are
OpenAI fields and are not applied. vLLM 0.12 and later serve this endpoint, and vLLM
accepts the bearer token the gateway sends.

### Any other upstream is translated

For `openai` and `openai_compatible` upstreams the gateway translates each attempt to
`<base>/chat/completions` and translates the response back, streaming included. The
`anthropic-*` headers and the query string are not forwarded; `Accept-Encoding` is removed
so the body can be read. The router's reasoning default and the member's `default_body`
and reasoning rules then apply to the translated chat body.

The request mapping:

| Anthropic | Chat completions |
| --- | --- |
| `system` (a string or text blocks) | a leading `system` message |
| `messages[].role: "system"` | a `system` message in place |
| `text` blocks | `content`; the text blocks of one message are joined by a blank line |
| `image` with a base64 or URL source | an `image_url` part; base64 becomes a `data:` URL |
| assistant `tool_use` | `tool_calls[]`, with `input` as a JSON-string `arguments` |
| `tool_result` | a `tool` message with its text, before the turn's text; its images move to the turn's `user` message |
| `tools[].input_schema` | `function.parameters`; `strict` is kept |
| `tool_choice` `auto`/`any`/`none`/`tool` | `auto`/`required`/`none`/a named function |
| `disable_parallel_tool_use: true` | `parallel_tool_calls: false` |
| `max_tokens` | `max_completion_tokens` on an `openai` upstream (its reasoning models refuse `max_tokens`), `max_tokens` on `openai_compatible` |
| `stop_sequences` | `stop` |
| `temperature`, `top_p` | the same field |
| `thinking` and `output_config.effort` | `reasoning_effort` |
| `output_config.format` | `response_format` with a JSON schema |
| `stream: true` | `stream_options.include_usage` forced |

`output_config.effort` wins; `minimal` becomes `low`, and `xhigh` and `max` become `high`.
Without it, an enabled thinking budget becomes `low` below 2048 tokens, `medium` at
2048–4095 and `high` from 4096; `thinking.disabled` sends no reasoning field. A tool name
longer than OpenAI's 64-byte limit is truncated with a hash and restored in the response.

Silently dropped: `cache_control` (top level and on blocks and tools), `metadata`,
`context_management`, `service_tier`, `speed`, `container`, `diagnostics`, `inference_geo`,
`top_k`, `is_error` on tool results, tool settings other than `name`, `description`,
`input_schema` and `strict` (such as `defer_loading`, `eager_input_streaming` and
`input_examples`), and history `thinking` and `redacted_thinking` blocks. The top-level
names are counted in `lumewarp_messages_dropped_fields_total`; any other unknown top-level
field is counted as `other`. The rest are dropped without a count.

Refused with 400 `invalid_request_error` naming the field: a non-object body, a bad
`max_tokens` or `stream`, a missing or non-array `messages`, an unknown `messages[].role`,
a `document` block, an `image` whose source is a file, a `tool_result` block other than
text or an image, a non-text `system` block, `search_result`, `tool_reference` or any other block
type not listed above, a tool whose `type` is a server tool, and a `tool_choice.type` or
`output_config` the translation does not know.

### What the response looks like

A translated non-streaming response is an Anthropic message. `stop_reason` maps `stop` to
`end_turn`, `length` to `max_tokens`, `tool_calls` to `tool_use` and `content_filter` to
`refusal` (`stop_sequence` is null). A reasoning field becomes a `thinking` block with an
empty `signature`; a tool call's `arguments` become its `input` object (`{}` when they are
not a JSON object). Usage is `input_tokens = prompt_tokens - cached_tokens`,
`cache_read_input_tokens = cached_tokens`, `cache_creation_input_tokens: 0` and
`output_tokens = completion_tokens`. The response `model` is the name you called; an id or
tool id the upstream did not supply is generated.

A translated stream is the Anthropic event sequence: `message_start` (with
`input_tokens: 0` and your called name), one `ping`, then
`content_block_start`/delta/`content_block_stop` events with one increasing block `index`
per block. Text uses `text_delta`, a tool call becomes a `tool_use` block whose arguments
arrive as `input_json_delta`, and thinking uses `thinking_delta` followed by a
`signature_delta` carrying an empty signature before the block closes. The final
`message_delta` carries the stop reason and the usage (input, cached input and output
tokens), followed by `message_stop`. Events are flushed as they are produced.

Because the signature is empty and history thinking blocks are dropped, thinking on a
translated upstream is informational only: it is not replayed to the upstream and cannot be
used for interleaved thinking. A vLLM passthrough keeps signatures and history intact.

### Errors

An error the gateway produces on this endpoint is Anthropic-shaped:
`{"type":"error","error":{"type":"…","message":"…","lumewarp_code":"…"}}`. The status
and `error.lumewarp_code` are the same as on the other LLM endpoints: 400
`invalid_request_error`, 401 `authentication_error`, 403 `permission_error`, 404
`not_found_error`, 408/504 `timeout_error`, 413 `request_too_large`, 429
`rate_limit_error`, 503 `overloaded_error` and `api_error` for other 5xx statuses. A budget
refusal is still a 429 with `insufficient_quota` in `error.lumewarp_code`.

A vLLM upstream's error is forwarded untouched, status, body and headers included,
because Claude Code chooses how to retry from the error text. An OpenAI upstream's error is
wrapped in the Anthropic envelope with the upstream's status, message and `Retry-After` and
without a `lumewarp_code`. A failure after a translated stream has started is an
`event: error` (`api_error`, or `timeout_error` when the stream idle timeout expires); the
stream then ends without `message_stop`.

### Token counting

`POST /v1/messages/count_tokens` always answers 404 `not_found_error`; it is not forwarded
and does not read the body. Claude Code falls back to estimating the count from the text,
so its `/context` display is approximate.

## Retries are the gateway's job

When a router has a retry policy, the gateway retries a failed attempt on another member or
a fallback, but only **before any byte of the response reached you**. A stream that has
started is never restarted. So a client-side retry is still useful for errors you receive,
and should honor `Retry-After` on a 429.
