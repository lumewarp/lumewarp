# Plugins

**Plugins** (Data plane) is a read-only inventory of the gateway plugins known to the
installation. A plugin is either a built-in of the gateway or a `.wasm` file the gateway
loaded from its plugin directory at startup; there is nothing to upload or edit here. The
page requires an installation admin and follows the zone selected in the header; each zone's
gateways report their own set, and the page refreshes every ten seconds.

## What the page shows

Plugins are grouped into four sections by kind:

- **Router strategies**: the built-ins `weighted`, `least_in_flight`, `lowest_latency` and
  `vllm_load`, plus any WASM strategy a gateway reports.
- **Upstream auth**: the MCP/A2A built-ins `none`, `static_bearer` and `passthrough`, plus a
  WASM `upstream-auth` plugin.
- **A2A middleware**: WASM components that inspect or change A2A messages.
- **LLM middleware**: WASM guardrails that inspect an LLM request before routing.

| Column | What it shows |
| --- | --- |
| Plugin | The plugin's title and its name. Both are gateway data and are rendered as plain text. |
| Description | The plugin's own description, or "—". |
| Source | **Built-in**, or **WASM** with the first 12 hex characters of the file's SHA-256. |
| Settings | The titles of the settings the plugin's schema declares, plus **Weight** when the strategy reads a member weight. A schema the control plane cannot use is listed with the reason (`schema_problems`): only the gateway's own configuration check then validates those settings. |
| Gateways | How many connected gateways report the plugin, their ids, and the ids of connected gateways that lack it. A connected gateway that lacks a plugin rejects every config that uses it, so a forced save saves past exactly those gateways. |

Built-ins come from a manifest committed with the control plane, so they appear with no
gateway connected. A plugin is listed once per name even when several gateways report it;
the gateways that lack it are what a save checks. The name is what a router's `strategy`, an
upstream's `auth.plugin`, an A2A agent's `middleware.plugin`, or a guardrail's `plugin` names.

## The API

`GET /api/v1/plugins` (`listPlugins`) needs `ROUTING_READ` and returns `Page[PluginOut]`. It
takes an optional `kind` (`router-strategy`, `upstream-auth`, `a2a-middleware` or
`llm-middleware`) and `zone`; the zone defaults to the configured default zone. Each item
carries:

- `zone`, `kind`, `name`, `title`, `description`;
- `builtin`, `uses_weight`, `needs`, `wasm_sha256`;
- `params_schema`, `member_schema` and `schema_problems`;
- `gateways` (id, connected, digest, seen_at, connected first) and `missing_gateways`
  (connected gateways that do not have it).

The endpoint is read-only. Writing a router, upstream, A2A agent or guardrail that names a
plugin validates its params and reports a missing plugin as 422 unless the write has `force`;
the same rule is described in [Routers](./routers.md#strategies-and-plugins),
[Upstreams, models and aliases](./catalog.md#credentials) and
[Guardrails](./guardrails.md#binding-and-permissions).

## Loading a plugin

The gateway reads its plugin directories once at startup: a replaced file needs a restart.
A gateway that needs a plugin does not have to be restarted for the control plane to notice
a config that uses it; it rejects that version with `UNSUPPORTED_FEATURE` instead. The
directories, the manifest fields, the schema subset and the sandbox are described in
[Gateway plugins](../plugins.md).
