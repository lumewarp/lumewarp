# Claude Code

Claude Code speaks the Anthropic Messages API, which Lumewarp serves at `POST /v1/messages`
([details](anthropic-messages.md)). Point it at a gateway and tool use, streaming
and multi-turn conversations work against either upstream kind.

## Point Claude Code at a gateway

Claude Code appends `/v1/messages` to `ANTHROPIC_BASE_URL`, so the value is the gateway's
base URL without `/v1`:

```bash
export ANTHROPIC_BASE_URL=https://gateway.example.com
export ANTHROPIC_AUTH_TOKEN=lw-...
export ANTHROPIC_MODEL=my-model
export ANTHROPIC_DEFAULT_OPUS_MODEL=my-opus
export ANTHROPIC_DEFAULT_SONNET_MODEL=my-sonnet
export ANTHROPIC_DEFAULT_HAIKU_MODEL=my-haiku
claude
```

`ANTHROPIC_AUTH_TOKEN` sends `Authorization: Bearer`; `ANTHROPIC_API_KEY` sends `x-api-key`
instead. Set one of them; `apiKeyHelper`, which sends the same key in both headers, works
too, while two different keys answer 401. The model
variables take any name your key can call — a model, an alias or a router. The Haiku
variable also serves Claude Code's background work such as titles and summaries.

```bash
# the x-api-key credential instead of a bearer token
export ANTHROPIC_API_KEY=lw-...
```

## Translated upstreams

On an `openai` or `openai_compatible` upstream the gateway translates Messages to chat
completions. Several fields Claude Code sends have no chat-completions equivalent, and a
tool-search result block is refused. Set this on those upstreams:

```bash
export CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1
```

It stops Claude Code from sending the pre-release fields and beta headers: context
management, deferred tool loading, MCP tool search and structured-output requests. Thinking
and `output_config.effort` are unaffected. The gateway drops the fields it does not know
anyway, but not sending them keeps each request smaller; the one mapped feature the flag
turns off is `output_config.format`.

Claude Code sends `output_config.effort`, which becomes `reasoning_effort`. An OpenAI model
without reasoning (such as `gpt-4.1`) refuses that field, so set the model's reasoning
effort mode to `strip` for such a model.

`/context` is approximate on every upstream: `POST /v1/messages/count_tokens` answers 404
and Claude Code estimates the count from the text.

## Which upstream kind

A `vllm` upstream of version 0.12 or later serves `/v1/messages` natively, and that is the
best match for Claude Code: thinking blocks keep their signatures, cache usage is the
upstream's own, and the gateway forwards `anthropic-version`, `anthropic-beta` and the
query string unchanged. An OpenAI or OpenAI-compatible upstream works through translation;
the trade-offs are the empty thinking signatures (thinking is informational and is not
replayed) and the fields listed above.

## Next

- Read the full Messages contract, including streaming events and errors: [Anthropic
  Messages](./anthropic-messages.md).
- Set a model's reasoning mode for a non-reasoning OpenAI model: [Upstreams and
  models](../admin/catalog.md).
- Diagnose a refusal: [Errors, limits and retries](./errors.md).
