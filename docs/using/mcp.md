# MCP

::: warning Beta
The gateway's MCP proxy is in beta: its behaviour and API may change. It has no separate
rate limit or budget ([What you see](#what-you-see) covers how `tools/call` counts), and
MCP OAuth is not implemented: authenticate with `X-Lumewarp-Key`.
:::

The gateway proxies the MCP servers an administrator registered in the key's zone. A key
cannot reach a server registered only in another zone. It speaks MCP revision 2025-11-25
over Streamable HTTP, and passes through an upstream that negotiates 2025-06-18.

This page is about the gateway's proxy of upstream MCP servers. To manage Lumewarp itself
from an MCP client (your keys, usage, requests and incidents), see [Use Lumewarp from an MCP
client](../self-service/mcp-client.md); that endpoint is on the control plane and takes a
personal access token, not an `lw-` key.

## Two endpoints

| Endpoint | What it is |
| --- | --- |
| `POST /mcp` | One virtual server made of every MCP server your key is granted. Tools and prompts are named `<server>__<name>`. |
| `POST /mcp/servers/<server>` | One server, with its tool and prompt names unchanged. |

Configure an MCP client with either URL and this header:

```
X-Lumewarp-Key: lw-...
```

Send the key in exactly one `X-Lumewarp-Key` header. `Authorization: Bearer` does not
authenticate these endpoints.

## Call it with curl

MCP Streamable HTTP needs a client that accepts both JSON and SSE. Initialize a session:

```sh
curl -sS -i https://gateway.example.com/mcp \
  -H 'X-Lumewarp-Key: lw-...' \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data-binary '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

The response's `Mcp-Session-Id` header carries the session. Use it on every later request,
together with the negotiated protocol version:

```sh
curl -sS https://gateway.example.com/mcp \
  -H 'X-Lumewarp-Key: lw-...' \
  -H 'Mcp-Session-Id: <session>' \
  -H 'MCP-Protocol-Version: 2025-11-25' \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data-binary '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
```

Call a tool by the name the list returned (`<server>__<tool>` on the aggregate endpoint):

```sh
curl -sS https://gateway.example.com/mcp \
  -H 'X-Lumewarp-Key: lw-...' \
  -H 'Mcp-Session-Id: <session>' \
  -H 'MCP-Protocol-Version: 2025-11-25' \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data-binary '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"<server>__<tool>","arguments":{}}}'
```

## What you see

- A list (`tools/list`, `prompts/list`) contains only what your key is granted. A server or
  tool you are not granted is invisible, and calling it is refused.
- An administrator can require tool and prompt definitions to be reviewed. A definition
  that is new or has changed may be withheld until it is approved, so a tool can disappear
  from the list when its upstream changes its description or schema.
- `tools/call` counts as one request against your key's requests-per-minute limit. Tokens
  and budgets are not charged, and a key whose budget is exhausted still works
  here.

## Sessions

`initialize` returns an `Mcp-Session-Id`; send it on every later request, as MCP requires.
A session lasts 24 hours and works on any gateway in the key's zone. When the gateway
answers 404 for a session, initialize again.

The aggregate endpoint has no server-to-client stream (`GET /mcp` answers 405), so it sends
no `list_changed` notifications: list again when you need a fresh view. The single-server
endpoint forwards the upstream's stream.

## Limits and errors

- A request body over 4 MiB is refused with 413.
- A response over 16 MiB, or a single stream event over 1 MiB, fails with 502.
- Protocol errors are JSON-RPC errors in a 200 response. Transport errors (a missing
  header, an unknown server, an expired session) use HTTP statuses with the code `mcp_error`.
- A server whose credential is missing on the gateway answers 503 `upstream_credential_missing`
  (the aggregate endpoint leaves it out of the lists). Ask an operator; the other servers
  keep working.
- A server that stays silent for longer than the gateway's stream idle timeout (5 minutes by
  default) has its response cut.
- Not supported: resources and subscriptions, and MCP tasks.

## Next

- Call A2A agents the same way: [A2A](./a2a.md).
- Manage Lumewarp itself from an MCP client: [Control plane MCP](../self-service/mcp-client.md).
- Understand the transport errors: [Errors, limits and retries](./errors.md).
