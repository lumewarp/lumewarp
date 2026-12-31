# Upstreams, models and aliases

![The model list](/screenshots/models.png)

![Editing an upstream](/screenshots/upstream-edit.png)

Catalog names and definitions are installation-wide. A client calls a *name*, and a callable
name is one of three kinds, unique across all three (`catalog_names`):

| Endpoint | What |
| --- | --- |
| `/api/v1/upstreams` | OpenAI-compatible endpoints, each belonging to a zone; names are unique within a zone. |
| `/api/v1/models` | Global model definitions with prices and settings. Zone-specific upstream mappings live in model deployments; one try per call. |
| `/api/v1/aliases` | Another name for a model or a router (`target`, its id). One level only; not for another alias. Authorized on its own. |
| `/api/v1/routers` | A name that spreads requests over models: `strategy`, `params`, `members [{model_id, weight, params}]`. Members and fallbacks are models only. |
| `/api/v1/plugins?kind=` | Read-only, all four plugin kinds: each descriptor with its schemas and the gateways that report it in the selected zone. See [Plugins](./plugins.md). |
| `/api/v1/catalog` | Read-only: every name and its kind, for permission pickers. |

`/api/v1/catalog` is readable by any authenticated principal; the other reads
(`/api/v1/upstreams`, `/api/v1/models`, `/api/v1/aliases`, `/api/v1/routers`,
`/api/v1/plugins`) need `ROUTING_READ`, which is installation-level. Writes need
`ROUTING_MANAGE`. Every write is audited. A zone-bound write recompiles that zone; changes to
global names and definitions are compiled in every live zone. A name that a router, alias or
fallback references cannot be deleted (409, listing who references it); deleting a name
deletes the grants on it, with an audit row. See [the architecture
notes](../architecture.md#模型目錄已實作) for the reasoning.

## Model deployments

A model definition does not itself choose an upstream. Create a deployment for each zone
that should serve the model, using `PUT /api/v1/models/{model_id}/deployments/{zone}` with
that zone's `upstream_id`, `upstream_model` and optional periodic `chat_check`. The upstream
must belong to the same zone. A model with no deployment in a zone is not served there.

Model lists and the edit page show deployments by zone; the edit page configures the current
zone's deployment and lists other zones' deployments separately. The catalog remains global:
renaming a model changes the shared name, but changing its deployment or probe affects only
that zone. Router members, split members and fallbacks that lack a deployment are dropped
from that zone's compiled snapshot with a warning that they are not available there. A
router with no remaining members and an alias whose target is unavailable are also omitted.

## Credentials

An upstream sends one credential, chosen when you create it:

- **API key**: `api_key_ref`, the name of a gateway environment variable, or `api_key`,
  entered in the API or UI and stored sealed. The two are alternatives.
- **Auth plugin**: `auth: {plugin, params, timeout_ms}`, a WASM `upstream-auth` plugin.
  Only a WASM plugin is accepted here; the built-ins `none`, `static_bearer` and
  `passthrough` are for MCP servers and A2A agents, and a static bearer on an LLM upstream
  is the API key fields. It cannot be combined with an API key.

If a connected gateway of the zone does not have the environment variable `api_key_ref`
names, or cannot open a sealed key, that gateway ACKs the version and treats this upstream as
unavailable instead of rejecting the configuration: models on it are skipped by routers,
fallbacks serve, and a request with no other candidate gets 503 `upstream_credential_missing`.
The upstream list and the upstream's page show a **Credential missing** badge naming the
gateways, and the **Variable name** field notes when no connected gateway in the zone sees the
variable. Set it on every gateway of the zone and the next version clears the badge.

`params` are validated against the schema the gateways report for the plugin and are stored
in the snapshot and the audit trail: never put a secret there; the plugin reads secrets from
the gateway's `LUMEWARP_PLUGIN_SECRET_*`. Saving with a connected gateway that does not
report the plugin is 422 unless the write has `force`; a forced save is audited as
`upstream.force_save`, and that gateway NACKs every version that uses the plugin. The plugin
needs capability `auth:<plugin>` on connected gateways in the upstream's zone that should
apply the version. It runs for every attempt (retries and fallbacks included), health checks,
vLLM metric scrapes, saved Test now and the model list; `cache-ms` keeps a cached result out
of the sandbox.
An attempt whose plugin fails moves on to the router's retry and fallbacks; with none left
the client gets 502 `upstream_auth_failed`, recorded in the request log as a 502. Full
contract: [gateway plugins](../plugins.md#upstream-auth).

## Renames

`PATCH` with `name` works on all three kinds and references are by id, so routers, aliases
and grants follow. The old name is a 404 at once, except that a model's
`keep_old_name_as_alias` (the UI's default) adds an alias under the old name, with a copy of
the model's grants. `catalog_name_history` keeps old names for usage attribution; audit has
`model.rename`, `router.rename` and `alias.rename`. Metric labels switch to the new name, so
the old name's time series ends there, as usual in Prometheus. Usage rows keep the spelling of
their time and are filtered and grouped by id.

## Grants

Grants (`policy_grants`, by id) follow the called name: a key allowed a router cannot call
its members by name, a key allowed an alias cannot call its target by name, and neither
direction is implied. A router's fallback is not re-checked. The API still reads and writes
`allowed_models` as names, which must exist; a member's or service account's list must be a
subset of its team's.

A grant is a name or a [model group](#model-groups): `allowed_groups` sits next to
`allowed_models` on an org, team, member, service account or key. A policy's effective models
are the intersection down the chain of its own names plus the current members of its groups,
so a group member the level above does not allow is simply left out. `PolicyOut` and `KeyOut`
return `granted_models` (names plus group members, before the parent narrows) next to the two
lists; orgs and teams also return `effective_models` (`null` means unrestricted), which is
what the pickers below them offer.

## Model groups

A model group is a named set of models, aliases and routers granted as one unit: an
installation admin creates it on **Model groups** (under Routing in the sidebar) or with
`POST /api/v1/model-groups` (`name`, `description`, `members` as catalog names). A group is
never callable and cannot contain another group, but it shares one namespace with models,
aliases and routers: a group name already used by one is refused with 409, and a catalog name
already used by a group with 422. Everyone signed in may read groups (`GET
/api/v1/model-groups`, `GET /api/v1/model-groups/{id}`) for the pickers; writes need an
installation admin.

A grant of a group stands for its members at the time, so `PATCH /api/v1/model-groups/{id}`
with a new `members` list changes every holder at the next compile. Holders are not
re-validated: a member the holder's parent does not allow drops out of that holder's effective
models, as when a parent narrows. The list shows each group's member count and grants.
Deleting a group removes every grant of it (each one audited as `grant.delete`, and
`model_group.delete` records the count), so its holders lose the members at the next compile.
Groups are not part of a rollback's catalog state. A rename with `keep_old_name_as_alias` puts
the alias in every group of the renamed entry, so holders who reached it through a group can
still call the old name.

## Model types

`POST /api/v1/models` requires `model_type`: `llm`, `embedding`, `transcription`, `decision`
or `passthrough`. Models, aliases, routers and catalog entries expose `model_type`; aliases
derive it from their target, routers from their members (null when empty). Every router
member, split member and fallback must share one type. Changing a referenced model's type
returns 409 `model_type_in_use`.

| Type | Endpoints | What it accepts |
| --- | --- | --- |
| `llm` | `/v1/chat/completions`, `/v1/completions`, `/v1/responses` (POST only, ids passed through), `/v1/messages` | both token prices or neither, reasoning, `max_output_tokens`, `default_body`; audio and per-request prices are refused |
| `embedding` | `/v1/embeddings` | input tokens, optionally with output set to zero; output-only or a per-request price is refused |
| `transcription` | `/v1/audio/transcriptions`, `/v1/audio/translations` | a token pair, an audio-second price, both, or neither; a partial token pair is refused; `default_body`, reasoning and `max_output_tokens` are refused |
| `decision` | `/v1/decisions`, `/v1/systemone` | both token prices or neither, and `default_body`; audio and per-request prices are refused |
| `passthrough` | `/vllm/rerank`, `/vllm/v1/rerank`, `/vllm/v2/rerank`, `/vllm/score`, `/vllm/v1/score`, `/vllm/pooling`, `/vllm/classify`, `/vllm/tokenize`, `/vllm/detokenize` | input tokens (output null or zero), optionally a per-request price; audio, reasoning, `max_output_tokens` and `default_body` are refused |

A `passthrough` model forwards to the same path at the upstream server root (the base URL
without one trailing `/v1`). Only a `vllm` or `openai_compatible` upstream can serve it: the
API answers 400 `upstream_kind_incompatible` for `openai`, and the compiler, gateway and
standalone YAML reject it as invalid config. Passthrough forwards the request body unchanged
except `model`; the response's top-level `model`, when present, is rewritten to the called
name. Guardrails do not run. The Playground does not list it.

## Test now

**Test now** on a saved upstream or deployment always runs on a gateway of that zone, whether
or not the upstream has an auth plugin. `POST /api/v1/upstreams/{id}/test`,
`POST /api/v1/models/{model_id}/deployments/{zone}/test` and `POST /api/v1/models/{id}/test`
(the default zone) send a probe over the zone's config stream to a connected gateway that
advertises `upstream_probe`, plus `auth:<plugin>` when the upstream has a WASM auth plugin.
The gateway runs it against the snapshot it currently serves, and the control plane does not
fall back to a direct call. The response reports `credential` from the saved row (`plugin`,
`stored`, `env` or `none`), `probe.gateway_id` (`null` for a direct unsaved probe), and no
reply text for a model probe.

The gateway resolves the credential in its own environment: a stored key needs
`LUMEWARP_ENCRYPTION_KEY`, an `api_key_ref` upstream needs that variable there, a WASM auth
plugin supplies its headers, and an upstream with no credential is called without
`Authorization`. A stored key that does not open or an unset `api_key_ref` variable on the
gateway makes the result `config`. A static bearer is sent only to the origin of `base_url`.
A saved upstream probe calls `health_url` only when the periodic `health_check` is enabled
and the URL is set; otherwise it calls `<base_url>/models`.

- No suitable gateway: 409 `no_gateway_for_probe`.
- No suitable gateway has applied the saved configuration: 409 `gateway_config_pending`.
- No answer within the upstream's timeout, capped at 15 s, plus 2 s: 504 `probe_timeout`.
- The gateway disconnects first: 502 `probe_gateway_gone`.

The gateway probes the snapshot it serves, so right after a save the control plane first waits,
at most 5 s, until the saved configuration is published and a capable gateway has applied it.
Otherwise the request is 409 `gateway_config_pending`, and nothing is probed; the same answer
means that the configuration does not compile or that the gateways refused it. A `not_found`,
`not_found_model` or `config` answer from the gateway is shown but not stored as the upstream's
or deployment's Test now result. The upstream's timeout bounds the upstream call and 15 s bounds
the whole probe, plugin call included; the control plane waits for the upstream's timeout,
capped at 15 s, plus 2 s. Only gateways connected to the control-plane process serving the request are
candidates, so with more than one replica a request can answer 409 even while another replica
holds a capable gateway.

An unsaved form is probed directly from the control plane: `POST /api/v1/upstreams/test` and
`POST /api/v1/models/test` work before you save, and a key typed into the form is used once
and not stored. This direct path exists only in the default zone (`LUMEWARP_ZONE`); a form
for another zone answers 422 `validation_error` and must be saved first, then tested with the
saved Test now of that zone. A WASM auth plugin cannot be probed directly in any zone, so an
upstream or model with a plugin must be saved first. A model test selects a zone deployment;
its saved probe result belongs to that deployment. In the Admin UI a new or modified form is
tested directly in the default zone (Test now is disabled elsewhere until the form is saved),
while a saved, unmodified form and the list actions use the saved test.

`GET /api/v1/upstreams/{id}/models` asks a gateway of the upstream's zone for the upstream's
`GET <base_url>/models`; it has the same gateway requirements as a saved Test now plus
`upstream_models`, and works with no credential or with a plugin the same way. The gateway
returns the raw body, at most 4 MiB, and the control plane parses the OpenAI model list;
there is no direct fallback. It waits for the saved configuration in the same way. No suitable gateway is 409 `no_gateway_for_probe`, including
when the zone's gateway answers probes but is too old to advertise `upstream_models`; no answer
in time is 504 `probe_timeout`; a disconnect is 502 `probe_gateway_gone`; a failed probe or a
body that is not an OpenAI model list is 502 `upstream_unavailable`.

Periodic `chat_check` and Test now probe each type's endpoint: LLM sends a chat completion,
embedding `input: "ping"`, decision a predicate question, transcription a generated silent WAV
multipart upload, and passthrough `POST <root>/tokenize` with `{"model": ..., "prompt":
"ping"}`. JSON probes apply `default_body` where the type allows it.

## Prices

Prices are integer nano-USD: `price_input_nano_usd_per_mtok`,
`price_output_nano_usd_per_mtok`, `price_nano_usd_per_audio_second` and
`price_nano_usd_per_request`. All null means unknown; only an explicitly all-zero price is
free. For a non-all-zero price, usage in a unit whose corresponding rates are all zero has
unknown cost: both input and output rates zero for tokens, or the audio rate zero for
duration. Transcription token rates of 0/0 alongside a nonzero audio rate therefore do not
make token usage free.

A passthrough model adds `price_nano_usd_per_request` to the token cost; it is charged only
for a completed 2xx response, and `tokenize`/`detokenize` are free (cost 0, known). Audio
pricing is transcription-only, and reasoning and `max_output_tokens` are LLM-only.

Usage stores `audio_ms` and supports `endpoint` and historical, endpoint-derived `model_type`
dimensions and filters (`messages` is the `/v1/messages` endpoint, type `llm`); MCP/A2A have
no model type. `/api/v1/users/me` retains `models: string[]` and adds `typed_models:
[{name, model_type}]` in each team. Playground lists and proxies only LLM names, including
LLM aliases and routers.
