# Authentication and keys

This section is for people and programs that call models through Lumewarp. You need the
base URL of a gateway in the zone you will use, and an API key (`lw-…`) created in that same
zone. You can usually create the key yourself ([Your keys](../self-service/index.md)). A key
works only with its own zone; zone selection is not part of the request URL or headers.

<Figure name="request-path" caption="One call: authenticate the key, check its grants and the model type, then the budget and rate limits, then guardrails, then the router picks an upstream. Each step answers with its own error." />

## Use any OpenAI client

Point the client at the gateway and use your Lumewarp key as the API key:

```python
from openai import OpenAI

client = OpenAI(base_url="https://gateway.example.com/v1", api_key="lw-...")

reply = client.chat.completions.create(
    model="demo",
    messages=[{"role": "user", "content": "Hello"}],
)
print(reply.choices[0].message.content)
```

```sh
curl -sS https://gateway.example.com/v1/chat/completions \
  -H "Authorization: Bearer lw-..." -H "Content-Type: application/json" \
  --data-binary '{"model":"demo","messages":[{"role":"user","content":"Hello"}]}'
```

`model` is a name your key is granted. It may be a model, an alias or a router; you do not
need to know which.

Anthropic clients use `POST /v1/messages` instead; see [Anthropic
Messages](./anthropic-messages.md).

## Which names can I call?

```sh
curl -sS https://gateway.example.com/v1/models -H "Authorization: Bearer lw-..."
```

The list contains exactly the names your key may call in its gateway's zone, each with its `type` (`llm`,
`embedding`, `transcription`, `decision` or `passthrough`). The Admin UI shows the same list on **My keys**,
with your limits and remaining budget.

## Key states

| State | The gateway answers | What to do |
| --- | --- | --- |
| Active | Serves the request | |
| Expired, suspended or revoked | 401 `invalid_api_key` | Resume it or create a new one under **My keys**; a revoked key cannot come back. |
| Budget exhausted | 429 `insufficient_quota` | Wait for the next month or ask a team admin to raise the budget. |

A change to a key reaches the gateways within a few seconds.

## Rotate without downtime

A rotation gives the key a new secret, and an optional grace period keeps the old secret
working while you roll the new one out. Both secrets are the same key: usage and limits
stay on it. See [Rotate](../self-service/index.md#rotate) for the steps and limits.

## MCP and A2A use another header

The MCP and A2A endpoints take the same key in `X-Lumewarp-Key` instead of
`Authorization`. See [MCP](./mcp.md) and [A2A](./a2a.md).

## Next

- See every endpoint and what the gateway rewrites: [Endpoints](./endpoints.md).
- Understand a refusal: [Errors, limits and retries](./errors.md).
- Use Claude Code: [Claude Code](./claude-code.md).
