# Troubleshooting

Start with the request id. Every gateway response carries `x-lumewarp-request-id`; usage
events, the request log and traces are stored under it
([Looking up a request](./observability.md#looking-up-a-request)).

## A client gets an error

| Symptom | Likely cause | Check |
| --- | --- | --- |
| 401 `invalid_api_key` on every request | The key is expired, suspended or revoked, or the gateway has not received the config that contains it. | The key's state in the Admin UI; the gateway's acknowledged version on the Gateways page. |
| 401 right after creating a key | The new config version has not reached the gateway yet. | Normally under a second. If it persists, see "A gateway does not pick up changes". |
| 403 `model_not_allowed` | The key's effective policy does not include the name. Grants follow the called name: a key granted a router may not call its members by name. | The owner's effective models (**My keys**), and the team and org policy above it. |
| 400 `model_type_mismatch` | The name's model type does not match the endpoint. | The name's type in `GET /v1/models`. |
| 429 `rate_limit_exceeded` | A limit at org, team, owner or key level. | `lumewarp_requests_total` with status 429 for the team; the limits along the chain in the Admin UI. |
| 429 `insufficient_quota` | A monthly budget is spent. | Usage against the org, team and owner budgets. |
| 502 `upstream_error` / 504 `upstream_timeout` | The upstream failed after retries and fallbacks. | **Test now** on the upstream and the model; `lumewarp_upstream_errors_total`. |
| 502 `upstream_auth_failed` | The upstream's WASM auth plugin failed, timed out or returned a refused header. | `lumewarp_upstream_auth_total{upstream,result}` and the `upstream_auth` span; the plugin's secrets (`LUMEWARP_PLUGIN_SECRET_*`) and whether every gateway loaded it. |
| 503 `not_ready` | The gateway has no snapshot. | See below. |
| 503 `upstream_credential_missing` | Every upstream that could serve the call (or the MCP server or A2A agent) lacks its credential on this gateway. | The upstream's or target's **Credential missing** badge and the gateway's warnings on the Gateways page; set the environment variable named by `api_key_ref` or `secret_ref` on every gateway of the zone ([behaviour](./gateway.md#a-missing-credential-degrades-one-upstream)). |
| A response stops mid-stream | The upstream sent no frame for longer than the stream idle timeout. | The request log's `stream_idle_timeout` error code and `lumewarp_upstream_errors_total{kind="stream"}`; the upstream's health, or raise `server.stream_idle_timeout_ms`. |
| MCP or A2A answers 503 | `LUMEWARP_GATEWAY_ID_KEY` (and, for A2A, `LUMEWARP_GATEWAY_PUBLIC_URL`) is not set on the gateway. | The gateway's environment. |

## A gateway is not ready

In control-plane mode a gateway serves only after it has a config version. `/readyz` on its
admin listener answers 503 until then.

- **First start, control plane unreachable**: there is no cached snapshot to boot from.
  Check the `--control-plane` URL, and that the token in the named environment variable is
  unrevoked and belongs to the zone selected by `--zone`.
- **Zone mismatch**: the gateway's `--zone` / `LUMEWARP_ZONE` must match the zone of its gateway token and cached snapshot.
- **Cached snapshot rejected**: a corrupt or wrong-zone file in `--state-dir` is never
  served; the next full snapshot replaces it.

## A gateway does not pick up changes

- The Gateways page shows each gateway's acknowledged version and its last NACK.
- `UNSUPPORTED_FEATURE`: the config uses something this gateway does not have, usually a
  plugin missing from its plugin directory. Only this gateway skips the version; the others
  may apply it. Install the plugin and restart the gateway, or remove the setting.
- `INVALID_CONFIG` with a sealed upstream key: the gateway lacks `LUMEWARP_ENCRYPTION_KEY`,
  or its value differs from the control plane's.
- `lumewarp_config_stream_connected` is 0: the gateway cannot reach the control plane's
  gRPC port, or its token was revoked.

## Test now for an upstream with a plugin

- 409 `no_gateway_for_plugin`: no connected gateway on the control-plane process advertises
  `upstream_probe` and the upstream's plugin. Connect one, or check `Hello.plugins`.
- 504 `probe_timeout`: the gateway did not answer in time; check the upstream and the plugin.
- 502 `probe_gateway_gone`: the gateway disconnected while probing.
- `not_found` or `not_found_model` right after a save: the gateway has not applied the new
  version yet; retry in a moment.

## The control plane is not ready

`GET /readyz` lists each check. The common ones:

- `database: unreachable`: check `LUMEWARP_DATABASE_URL`.
- `migrations: at X, head is Y`: run `lumewarp-control-plane migrate`.
- A background task `stopped`: the log has the reason; restart the process.

## People cannot sign in or lose access

- **Nobody is an admin yet**: set `LUMEWARP_INITIAL_ADMIN_EMAIL` and sign in with that
  email, or use the emergency login.
- **The identity provider is down**: the emergency login works without it.
- **`authz_unavailable` (503)**: the authorization backend did not answer in time. Lumewarp
  never treats that as a denial, and never suspends keys because of it.
- **A user's keys were suspended (`owner_removed`)**: they were removed from the team or
  from the backend. Restoring membership does not resume keys; the owner or a team admin
  resumes them.

## Usage is missing

- Usage arrives about a second after a request. A gateway that cannot reach the control
  plane keeps the events in its disk spool and sends them when reporting works again, so a
  backlog (`lumewarp_usage_spool_bytes`) is delayed usage, not lost usage. Events are lost only when
  the spool is full (`lumewarp_usage_spool_dropped_total{reason="full"}`; raise
  `--usage-spool-max-bytes` and the volume), when the state directory is not persistent and
  the pod was replaced, or in the last ~100 ms before a crash
  ([Usage spool](./gateway.md#usage-spool)).
- Events older than `LUMEWARP_USAGE_RETENTION_DAYS` are discarded on arrival
  (`lumewarp_cp_usage_partitions_late_events_dropped_total`); the Requests page only has what
  retention keeps, while the Usage page keeps its hourly totals.
- MCP and A2A requests are recorded but have no tokens or cost.
