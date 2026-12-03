# MCP servers and A2A agents

::: warning Beta
The gateway's MCP and A2A proxies are in beta: their behaviour and API may change. Neither
has rate limits or budgets of its own: an MCP `tools/call` counts against the key's
requests-per-minute limit, A2A is not rate limited, and MCP OAuth is not implemented
(clients send `X-Lumewarp-Key`).
:::

## Before you start

A server or agent is registered in a zone and reached through that zone's gateways, so the
gateways need:

- `LUMEWARP_GATEWAY_ID_KEY`: seals MCP sessions and A2A task/context ids. Without it MCP
  and A2A answer 503.
- `LUMEWARP_GATEWAY_PUBLIC_URL`: A2A only; it rewrites agent cards to the gateway URL. A2A
  answers 503 without it.

Both are described in [Deploy with Helm](../operations/helm.md#gateway-plugins-wasm) and
[Deploy with Docker](../operations/docker.md#operating-it). The upstream URL must be
reachable from the gateways, and outbound authentication is configured per server or agent.
An installation admin registers MCP servers and A2A agents in the selected zone; the same
server or agent name may exist in another zone. Team and org admins grant them through the
global policy that grants models, but a key can use only the resources compiled into its own
zone.

## MCP servers

A server belongs to one zone and has a name (used in `/mcp/servers/<name>` and as the
`<name>__` prefix of its tools), a URL, outbound authentication and a review mode. Its
upstream URL and gateway probes are specific to that zone.

**Outbound authentication** is one of:

| `auth.plugin` | The gateway sends |
| --- | --- |
| `none` | Nothing. |
| `static_bearer` | One bearer token: entered here and stored sealed, or read from a gateway environment variable. |
| `passthrough` | The caller's own `Authorization` header, unchanged. |
| a WASM plugin | Whatever the plugin computes; see [gateway plugins](../plugins.md). |

A server or agent whose `secret_ref` environment variable is missing on a gateway is degraded
on that gateway only: its calls answer 503 `upstream_credential_missing` (A2A:
`CREDENTIAL_MISSING`), the aggregate MCP endpoint leaves the server out and `GET /a2a` omits
the agent, and the list and edit pages show a **Credential missing** badge with the gateways
([behaviour](../operations/gateway.md#a-missing-credential-degrades-one-upstream)).

**Review mode** decides which tool and prompt definitions clients see:

| Mode | A definition seen for the first time | A known definition that changed |
| --- | --- | --- |
| `tofu` (default) | Served, and recorded as approved | Withheld until approved |
| `manual` | Withheld until approved | Withheld until approved |
| `off` | Served | Served |

Withheld definitions appear in the server's **Definitions** tab, where you approve or reject
them. **Discover now** calls the server once from the control plane (`POST
/api/v1/mcp-servers/discover`), without waiting for a gateway to see it; a server behind a
WASM upstream-auth plugin cannot be discovered this way. The full rules are in
[MCP definition review](../reference/mcp-a2a-protocol.md#mcp-definition-review).

## A2A agents

An agent belongs to one zone and has a name (used in `/a2a/<name>`), a URL, outbound
authentication, an optional card URL and an optional middleware plugin.

- Gateways fetch the agent's card every five minutes and report it, so the agent's page shows
  the card as clients receive it. For a `passthrough` agent the gateway has no credential to
  fetch with: paste the card instead.
- One [A2A middleware plugin](../plugins.md#a2a-middleware) per agent can inspect or change
  messages.

## Granting

A policy has three independent, installation-wide parts: models, MCP servers and A2A agents.
For each, a level either inherits its parent, allows everything the parent allows, or lists
exactly what it allows. The grant is shared across zones, but the key's zone determines which
server or agent can actually appear in its snapshot. An MCP grant covers a whole server or
named tools of it; a granted server exposes all its prompts.
