# MCP and A2A protocol

> [!NOTE]
> The gateway's MCP and A2A proxies are **Beta**.

Wire protocol, session sealing, definition review and agent card rules for the gateway's
MCP and A2A endpoints. For client usage see [MCP](../using/mcp.md) and [A2A](../using/a2a.md);
for WASM auth and middleware plugins see [Gateway plugins](../plugins.md).

## MCP and A2A endpoints

### MCP (Streamable HTTP)

The gateway speaks MCP revision 2025-11-25 over Streamable HTTP, and proxies an upstream
that negotiates 2025-06-18 without converting fields. `POST /mcp` is one virtual server for
the key: tool and prompt names are `<server>__<name>`, split at the first `__`, and the
answer is filtered by the key's grants. `POST /mcp/servers/<name>` is a single upstream with
unprefixed names. Server and agent names match `^[a-z][a-z0-9_-]{0,62}$` and contain no `__`;
they are unique within their kind, so the prefix is unambiguous.

The aggregate endpoint answers `initialize` itself and returns an opaque gateway
`Mcp-Session-Id`: an AES-GCM token sealed under a key derived with HKDF from
`LUMEWARP_GATEWAY_ID_KEY`, carrying the key id, each upstream's session id and negotiated
version, and the issue time. It expires after 24 hours, and any gateway with the same id key
can serve it, so sessions need no stickiness. `DELETE` is forwarded to every upstream; an
upstream that answers 404 for its session makes the gateway answer 404, so the client
initializes again. An upstream's request to the client gets the JSON-RPC id
`"lw:<server>:<original id JSON>"`, and aggregate list cursors are sealed
`(server position, upstream cursor)` values. `GET /mcp` answers 405;
`GET /mcp/servers/<name>` is forwarded, so `list_changed` notifications arrive only on the
single-server endpoint and an aggregate client re-lists.

### A2A (JSON-RPC and SSE)

The A2A endpoints use A2A v1.0 over JSON-RPC and SSE: `POST /a2a/<agent>` (including
`SendStreamingMessage` and `SubscribeToTask`), `GET /a2a/<agent>/.well-known/agent-card.json`,
and `GET /a2a` for the agents this key may use. Every JSON-RPC request must carry
`A2A-Version: 1.0`; a missing or different version gets `VersionNotSupportedError`
(`-32009`). Push-notification configuration is refused.

The card the gateway serves is its own rewrite: `supportedInterfaces` keeps exactly one
JSON-RPC 1.0 entry whose URL is `LUMEWARP_GATEWAY_PUBLIC_URL` plus `/a2a/<agent>` (the `Host`
header is not trusted); `securitySchemes` and `securityRequirements` are replaced by an
`apiKey` scheme in `X-Lumewarp-Key`; `signatures` are removed; and
`capabilities.pushNotifications` is `false`. The `GetExtendedAgentCard` response is
rewritten the same way.

A2A task and context ids belong to the key that minted them, not to the member: another key
of the same user cannot use them. The gateway hands out opaque `lwt.` ids that bind the
upstream id to the agent and to the key. `ListTasks` is forwarded only for an agent whose
outbound auth is `passthrough` (the upstream then isolates by the user's own token), and the
task ids it returns are wrapped for the caller's key; for any other auth the gateway answers
`UnsupportedOperationError` (`-32004`).

### Authentication, limits and bounds

MCP and A2A accept exactly one `X-Lumewarp-Key`; zero or several is 401. These endpoints
authenticate only that header: an `Authorization: Bearer` or a Playground `lwpg.` token does
not authenticate. A revoked, suspended or expired key is refused; a key with
`KEY_STATUS_BUDGET_EXCEEDED` is accepted, because budget enforcement belongs to the LLM
path. Every request is authorized by the key's compiled grants: a server, tool or agent the
key does not have is invisible in a list and refused on a call.

MCP `tools/call` is charged as one request against the key's existing `requests_per_minute`
scopes; tokens and budgets are not charged, and A2A is not rate limited.

Bodies are bounded: an MCP or A2A request body over 4 MiB is refused with 413; a
non-streaming response over 16 MiB, or one SSE event over 1 MiB, fails with 502. Both are
counted in `lumewarp_mcp_requests_total` or `lumewarp_a2a_requests_total` with that status.

### Required gateway environment variables

| Variable | Meaning |
| --- | --- |
| `LUMEWARP_GATEWAY_ID_KEY` | Base64, at least 32 bytes, identical on every gateway. Key material for the A2A task and context id MAC and, through HKDF, for the key that seals MCP sessions; never in a snapshot. A malformed value is logged and treated as unset. When unset, MCP and A2A endpoints answer 503 (`mcp_not_configured` / `a2a_not_configured`); LLM traffic is unaffected. |
| `LUMEWARP_GATEWAY_PUBLIC_URL` | External base URL for agent cards, for example `https://gateway.example.com`; an absolute http(s) URL without a query or userinfo. Agent card URLs are built from it, never from the `Host` header. A malformed value is logged and treated as unset; A2A endpoints answer 503 (`a2a_not_configured`) when unset, and MCP and LLM traffic are unaffected. |

## MCP definition review

The gateway learns a server's tools and prompts from the upstream, and decides which of them
to serve. A snapshot carries each known definition's name, hash and state — approved,
pending or rejected; an unspecified state counts as pending — never the definition itself.
Under `tofu` and `manual` the gateway serves only what the upstream sent, and it drops a
definition whose hash the snapshot does not approve — except a TOFU first sight.

### Definition hash

The hash is `sha256` over RFC 8785 (JCS) canonical JSON of a projection of the definition
object:

| Definition | Keys kept |
| --- | --- |
| Tool | `name`, `title`, `description`, `inputSchema`, `outputSchema`, `annotations` |
| Prompt | `name`, `title`, `description`, `arguments` |

A key the upstream omitted is omitted from the projection; every other key it sent — `_meta`
and anything vendor-specific — is dropped before hashing. The result is 32 bytes, stored in
`McpDefinition.hash` and `ObservedDefinition.hash`. The server name is not part of it:
`(server, kind, name, hash)` identifies a definition. The control plane recomputes the hash
from the reported definition; it does not trust the hash a gateway supplies.

### Review modes

`McpServer.review_mode` decides what a list response shows. `MCP_REVIEW_MODE_UNSPECIFIED`
means `tofu`. `MCP_DEFINITION_STATE_UNSPECIFIED` counts as pending: the name is known and
its hash is not approved.

| Mode | A name absent from the snapshot | A known name with a new hash |
| --- | --- | --- |
| `tofu` (default) | Served and reported as auto-approved | Withheld until approved |
| `manual` | Withheld until approved | Withheld until approved |
| `off` | Served | Served |

A withheld definition is removed from the `tools/list` or `prompts/list` response.

A call (`tools/call`, `prompts/get`) is gated separately, and hiding a changed definition
from a list is not enough to pass it. Under `tofu` and `manual`, a call is allowed only when
the last hash the gateway observed for that `(server, kind, name)` is approved. If the
gateway has never observed the name, the snapshot decides: an approved definition allows the
call; a name the snapshot knows only as pending (including unspecified) or rejected is
refused; a name the snapshot does not know is a first sight under `tofu` and served, and
refused under `manual`. `off` never refuses. The gateway keeps the last observed hash in
memory per `(server, kind, name)` and drops it when the server leaves the snapshot. A
definition the control plane does not approve stays withheld while the upstream keeps
sending it.

TOFU is a local decision: a gateway serves a first sight at once and reports it, so two
gateways can briefly serve different definitions of the same new name before the first
report reaches the control plane and a snapshot reaches the others. The control plane
records the first report for a name (first writer wins) and treats any different hash that
arrives after that as pending. This detects a changed definition; it does not attest what
the upstream executes, and a definition that never changes can still behave differently.

### Catalog reports

The control plane cannot fetch definitions itself when a server uses a WASM auth plugin or a
user's token, so the gateway reports what it observed in `CatalogReport`, on the same config
stream as `HealthReport` ([Config stream protocol](../config-protocol.md#catalog-reports)):

- every definition it withheld, and
- every definition `tofu` approved on first sight, once, so the control plane has the tool
  list that grants are written against.

Each report adds to what was reported before; unlike `HealthReport` it does not replace it.
A definition report carries the server name and id, the kind, the upstream name, the
canonical definition JSON and its hash, the observation time, `auto_approved`, and the
config version the gateway was serving. A card report carries the agent name and id, the
card, the fetch time or error, and the same config version. The control plane discards a
report whose id no longer matches the name, whose `config_version` it never published, or
whose version was compiled before the target's last write; it honours `auto_approved` only
when the name is also new to it and the server is not `MANUAL`.

The bounds: a definition is at most 64 KiB, a gateway holds at most 200 unreported
definitions per server, and the same `(server, hash)` is reported at most once per gateway
per 10 minutes. Anything beyond that is dropped and counted in
`lumewarp_mcp_catalog_reports_dropped_total`. Reports are untrusted data and are shown only
as text.

### Discover now

For a server whose auth the control plane can reproduce — `none`, `static_bearer` or
`passthrough` — the edit page can fetch `tools/list` and `prompts/list` once. `none` needs
no token; `static_bearer` uses the server's stored secret (an environment reference or the
sealed ciphertext) or a token an administrator pastes for that call; `passthrough` needs the
administrator to paste the user's token. A pasted token is used once, not stored, not
audited and not returned. The results are recorded like observed definitions, with the same
hashes, so they can be approved before traffic has seen them, but only when the URL and the
saved configuration are unchanged while the call runs; otherwise the answer is a preview and
nothing is recorded.

A server behind a WASM auth plugin shows "observable from traffic only": the control plane
does not run WASM, so those definitions arrive only in `CatalogReport`.

## Agent cards

The gateway fetches an A2A agent's card from `A2aAgent.card_url` (empty means the origin of
`url` plus `/.well-known/agent-card.json`) with the agent's outbound auth, every 5 minutes
by default, and reports it in `CatalogReport.cards` with the fetch time or the error. The
credential is attached only when `card_url` is on the same origin as `url`; a card URL on
another origin is fetched without it. The report carries the card as the gateway serves it
(the rewrite), so the control plane displays what clients receive; a failed fetch keeps the
last card that arrived.

A `passthrough` agent has no token of its own, so its fetch usually fails: an administrator
pastes the card, which is stored as `A2aAgent.card_json` and used when the gateway has no
fetched card. The card the gateway serves to clients is its own rewrite, as described in
[A2A (JSON-RPC and SSE)](#a2a-json-rpc-and-sse).
