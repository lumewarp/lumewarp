# A2A

::: warning Beta
The gateway's A2A proxy is in beta: its behaviour and API may change. A2A is not rate
limited or billed ([Not supported](#not-supported)).
:::

The gateway proxies the A2A agents an administrator registered in the key's zone; a key
cannot reach an agent configured only in another zone. The gateway uses A2A 1.0 over
JSON-RPC and SSE.

## Endpoints

| Endpoint | What it is |
| --- | --- |
| `GET /a2a` | The agents your key is granted, each with the URL of its card. |
| `GET /a2a/<agent>/.well-known/agent-card.json` | The agent's card. |
| `POST /a2a/<agent>` | JSON-RPC calls to the agent, including `SendStreamingMessage` and `SubscribeToTask`. |

Every request carries the key in exactly one header, and every JSON-RPC request the
protocol version:

```
X-Lumewarp-Key: lw-...
A2A-Version: 1.0
```

A missing or different `A2A-Version` is the JSON-RPC error `-32009`.

## Call it with curl

List the agents your key is granted:

```sh
curl -sS https://gateway.example.com/a2a -H 'X-Lumewarp-Key: lw-...'
```

Fetch an agent's card and send it a blocking message:

```sh
curl -sS https://gateway.example.com/a2a/helper/.well-known/agent-card.json \
  -H 'X-Lumewarp-Key: lw-...'

curl -sS https://gateway.example.com/a2a/helper \
  -H 'X-Lumewarp-Key: lw-...' \
  -H 'A2A-Version: 1.0' \
  -H 'Content-Type: application/json' \
  --data-binary '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"msg-1","role":"ROLE_USER","parts":[{"text":"Hello","mediaType":"text/plain"}]}}}'
```

`SendStreamingMessage` and `SubscribeToTask` use the same URL and return SSE.

## The card is the gateway's

The card you fetch is rewritten so that a standard A2A client talks to the gateway, not to
the agent directly: it lists one JSON-RPC interface at the gateway's public URL, declares
the `X-Lumewarp-Key` security scheme, carries no signatures and states that push
notifications are unavailable.

## Tasks belong to the key

Task and context ids are opaque values starting with `lwt.`. They belong to the key that
received them: another key, even one of the same person, cannot use them.

## Errors worth knowing

- An agent whose credential is missing on the gateway answers 503 with the JSON-RPC reason
  `CREDENTIAL_MISSING` and is left out of `GET /a2a`; ask an operator.
- A response that the agent leaves silent for longer than the gateway's stream idle timeout
  (5 minutes by default) is cut.

## Not supported

- Push notification configuration is refused.
- `ListTasks` works only for agents the administrator set to forward your own
  `Authorization` header (`passthrough`); otherwise it is the JSON-RPC error `-32004`.
- A2A requests are not rate limited and not billed.

## Next

- Proxy MCP servers the same way: [MCP](./mcp.md).
- Understand the transport errors: [Errors, limits and retries](./errors.md).
- Register agents and grant them: [MCP servers and A2A agents](../admin/mcp-a2a.md).
