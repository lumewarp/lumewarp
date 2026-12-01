# Concepts

## Gateway, control plane, snapshot

Clients call the **gateway**. People configure Lumewarp in the **control plane**. Between
them travels the **snapshot**: one immutable, versioned copy of everything a gateway needs
to enforce (keys as hashes, effective limits, models, routers).

A change in the control plane becomes a new config version, normally within a second. Each
gateway applies it, writes it to disk and acknowledges it. A gateway that restarts while
the control plane is down boots from the version on its disk.

## Zones

An installation can have several **zones**, each with its own gateways, fixed gateway token,
upstreams, model deployments, MCP servers, A2A agents, API keys, limits, budgets and usage.
Orgs, teams, users, roles, grants, and model/alias/router definitions are shared. A model
may be deployed in only some zones. A key belongs to one zone, and the zone switcher in the
Admin UI changes the zone-aware view. See [Zones](../admin/zones.md).

Two consequences are worth knowing:

- **Changes are eventually enforced.** A revoked key stops working when the gateways have
  applied the next version, not at the instant you click.
- **Budgets are close to exact, not exact.** Each gateway counts the spend it sees on top of
  the remaining budget in its snapshot, even while the control plane is down, and the control
  plane adds up usage reports for the rest. A key may be refused slightly early, or overshoot
  by what other gateways spent before they learned the total.

## Names: models, aliases and routers

A client puts a **name** in the `model` field. A name is one of three things, and all
three share one namespace:

| Kind | What it is |
| --- | --- |
| **Model** | A global definition with a price and model type; each zone that serves it has its own upstream deployment. |
| **Alias** | Another name for a model or a router. |
| **Router** | A strategy over several models, with retries, fallbacks and traffic splits. |

An **upstream** is an OpenAI-compatible endpoint: its base URL and how to authenticate to
it. Upstreams belong to a zone; a model's deployment binds the global model name to an
upstream in that same zone. Clients never name an upstream.

Clients may also call the Anthropic Messages API at `/v1/messages`. A `vllm` upstream
receives it natively; every other kind gets it translated to chat completions inside the
gateway. The upstream itself stays OpenAI-compatible.

Every name has a **model type** that decides which endpoints may call it: `llm`,
`embedding`, `transcription`, `decision` or `passthrough`. A `passthrough` name serves
vLLM's root rerank, score, pooling, classify, tokenize and detokenize endpoints and can be
deployed only on a `vllm` or `openai_compatible` upstream.

Names can be renamed without breaking anything, because grants, aliases and routers refer
to them by id. The response's `model` field is always the name the client called, whatever
served it; usage records both.

## Tenancy

```
installation
└── org                  caps what its teams may use
    └── team             owns members, service accounts and keys
        ├── member       a person; owns their own keys
        ├── service account   a non-human key owner
        └── API key      the credential a client sends
```

- An **org** groups teams and sets the outer model-grant policy for all of them. Its limits
  and budget are configured separately in each zone.
- A **team** is where work happens: its global policy says which names its keys may call;
  its effective limits and budget are set per zone.
- A **member** is a user with role `admin` or `member` in a team.
- A **service account** owns keys for an application, so they do not disappear when a
  person leaves.
- An **API key** (`lw-…`) belongs to one team and one owner.

## Policy, limits and budgets

Each level can narrow what the level above allows:

- **Models**: the names a key may call are the intersection down the chain.
- **Limits**: requests per minute and tokens per minute; the lowest
  value along the chain wins.
- **Budget**: nano-USD per UTC calendar month, checked at the org, the team and the owner.

A key's **effective policy** is the result of the whole chain. Members see their own
effective policy; they do not see the team's full policy.

Rate limits are counted in each gateway unless the gateways share a Redis and
namespace (`--shared-limits-redis-url`); then one window is shared and the gateways may
over-admit by about their count, plus up to five sync intervals of traffic when a gateway
first joins a limit bucket. A gateway that loses Redis falls back to counting for itself,
which is the N-times behaviour again.

## Credentials

| Credential | Looks like | Used for |
| --- | --- | --- |
| API key | `lw-…` | Clients calling the gateway. |
| Personal access token | `lwp-…` | A person or script calling the management API. |
| Gateway zone token | `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` | A fixed environment secret shared by gateways in one zone; `<ID>` is the uppercase zone ID with `-` replaced by `_`. |
| Session | cookie | The Admin UI after signing in. |

PAT and API key secrets are shown once, when created or rotated, and only their SHA-256
hashes are stored in Postgres. The control plane reads each gateway zone token at startup
and keeps only its SHA-256 hash in memory; the same secret is supplied to the gateway
through the variable named by `--gateway-token-env`.

## Roles

`proxy_admin` → `admin` → org admin → team admin → member, each inheriting the
administration of the level below. See [Roles](../admin/index.md).
