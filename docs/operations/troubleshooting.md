# Troubleshooting

Start with the request id. Every gateway response carries `x-lumewarp-request-id`; usage
events, the request log and traces are stored under it
([Looking up a request](./observability.md#looking-up-a-request)).

## A client gets an error

| Symptom | Likely cause | Check |
| --- | --- | --- |
| 401 `invalid_api_key` on every request | The key is expired, suspended or revoked, or the gateway has not received the config that contains it. | The key's state in the Admin UI; the gateway's acknowledged version on the Gateways page. |
| 401 right after creating a key | The new config version has not reached the gateway yet. | Normally under a second. If it persists, see "A gateway does not pick up changes". |
| 403 `model_not_allowed` | The key's effective policy does not include the name. Grants follow the called name: a key granted a router may not call its members by name. | The owner's effective models in **Teams** on **Home**, and the team and org policy above it. |
| 400 `model_type_mismatch` | The name's model type does not match the endpoint. | The name's type in `GET /v1/models`. |
| 429 `rate_limit_exceeded` | A limit at org, team, owner or key level. | `lumewarp_requests_total` with status 429 for the team; the limits along the chain in the Admin UI. |
| 429 `insufficient_quota` | A monthly budget is spent. | Usage against the org, team and owner budgets; `lumewarp_budget_guard_rejections_total`. |
| 502 `upstream_error` / 504 `upstream_timeout` | The upstream failed after retries and fallbacks. | **Test now** on the upstream and the model; `lumewarp_upstream_errors_total`. |
| 502 `upstream_auth_failed` | The upstream's WASM auth plugin failed, timed out or returned a refused header. | `lumewarp_upstream_auth_total{upstream,result}` and the `upstream_auth` span; the plugin's secrets (`LUMEWARP_PLUGIN_SECRET_*`) and whether every gateway loaded it. |
| 503 `not_ready` | The gateway has no snapshot. | See below. |
| 503 `upstream_credential_missing` | Every upstream that could serve the call (or the MCP server or A2A agent) lacks its credential on this gateway. | The upstream's or target's **Credential missing** badge and the gateway's warnings on the Gateways page; set the variable named by `api_key_ref` or `secret_ref` on every gateway of the zone ([behaviour](./gateway.md#a-missing-credential-degrades-one-upstream)). |
| 400 `content_policy_violation` | A guardrail in `enforce` mode denied the request. | See [Guardrails](#guardrails). |
| 503 `guardrail_unavailable` | A guardrail failed and its policy is `fail_closed`. | See [Guardrails](#guardrails). |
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

The Gateways page shows each gateway's acknowledged version and its last NACK. The same
state is in `lumewarp_config_version`, `lumewarp_config_apply_failures_total{code}` and
`lumewarp_config_stream_connected`.

- **`UNSUPPORTED_FEATURE`**: the config uses something this gateway does not have, usually a
  plugin missing from its plugin directory. Only this gateway skips the version; the others
  may apply it. Install the plugin and restart the gateway, or remove the setting.
- **`INVALID_CONFIG`**: the version is invalid for every gateway of the zone; see
  [Config versions are quarantined](#config-versions-are-quarantined).
- **`PERSIST_FAILED`**: the gateway could not write the snapshot. Check the state volume's
  free space, permissions (UID/GID 65532) and filesystem; the gateway retries with backoff.
- **`lumewarp_config_stream_connected` is 0**: the gateway cannot reach the control plane's
  gRPC port, or its token was revoked.

### New keys stay missing while the stream looks connected

A half-open stream through an L7 proxy can look connected while no message from the control
plane reaches the gateway. The control plane sends a heartbeat on streams whose gateway
advertises `stream_heartbeat`; when none arrives for three intervals the gateway closes the
stream and reconnects ([Config stream liveness](./gateway.md#config-stream-liveness)).

1. Check `lumewarp_config_stream_last_message_timestamp_seconds` on the gateway: it is the
   Unix time of the last control-plane message. It not advancing while config versions are
   published means nothing is arriving; `LumewarpConfigStreamStale` fires after two minutes.
   The series is absent when the control plane sends no heartbeats, so upgrade the control
   plane too.
2. Check the L7 proxy or load balancer path to the control-plane gRPC port: idle stream
   timeouts, response buffering and HTTP/2 settings can hold or drop the stream. A proxy
   that answers HTTP/2 PINGs keeps a half-open stream looking connected; only the
   application-level heartbeat proves the control plane is reachable end to end.
3. Check the control-plane gRPC service itself: its log and `lumewarp_cp_gateway_sessions`
   show whether the session is alive there.
4. If the zone has no connected gateway at all, the Gateways page warns
   `No gateway is connected to zone <name>.`. A gateway that is behind may also be on an old
   build without the watchdog: upgrade it.

### A stored upstream key does not open

A missing or different `LUMEWARP_ENCRYPTION_KEY` does **not** NACK the version. The gateway
ACKs it, applies everything else, and degrades only the upstream, MCP server or A2A agent
whose sealed key or `secret_ref` cannot be resolved. The Gateways page shows a
`credential_missing` warning, `lumewarp_upstream_credential_missing{upstream}` or
`lumewarp_target_credential_missing{kind,target}` is `1`, and calls that need it answer 503
`upstream_credential_missing` (A2A: `CREDENTIAL_MISSING`). Set the same key on every gateway
of the zone, or re-enter the stored upstream key. A standalone YAML gateway still refuses to
start on the same fault.

## Guardrails

A guardrail is an `llm-middleware` component bound to an org, team, key or catalog name; at
most four run per LLM request (`enforce` or `monitor`).

- **400 `content_policy_violation`**: the component returned `deny` in `enforce` mode. Check
  the binding that applies to the caller and name (Admin UI **Guardrails**), the component's
  settings, and `lumewarp_guardrail_decisions_total{guardrail,action="denied"}`.
- **503 `guardrail_unavailable`**: the component trapped, timed out, or the body exceeded
  `max_body_bytes`, and the policy is `fail_closed`. The request is refused before routing.
  Check `lumewarp_guardrail_decisions_total{action=~"error_closed|error_open"}` and
  `lumewarp_plugin_calls_total{kind="llm-middleware",result=~"trap|timeout"}`. A body over
  the bound never enters the sandbox, so it counts as an error too. Verify the `.wasm` file
  is in `LUMEWARP_LLM_MIDDLEWARE_DIR` on every gateway and restart the pods after adding it.
- **The request was not checked**: the binding is on another org, team, key or name; the
  binding is in `monitor` mode (the request continues, and usage records
  `guardrail_action=monitor_denied`); or the request is not an LLM call (guardrails cover
  LLM requests only).
- **A rewrite did not apply**: a rewrite may not change `model`, `stream` or the
  `include_usage` request. Such a rewrite counts as a failed call: `error_open` continues
  with the original body, `error_closed` answers 503.

Useful commands:

```sh
kubectl -n lumewarp port-forward svc/lumewarp-gateway 9464:9464
curl -s http://127.0.0.1:9464/metrics | grep '^lumewarp_guardrail_'
curl -s http://127.0.0.1:9464/metrics | grep 'lumewarp_plugin_calls_total{kind="llm-middleware"'
kubectl -n lumewarp logs deploy/lumewarp-gateway | grep -i guardrail
```

## Shared limits fall back to per-gateway counting

`lumewarp_shared_limits_fallback` is `1` after a second without a successful Redis sync, and
`LumewarpSharedLimitsFallback` fires after two minutes. The gateway keeps serving; each
gateway now enforces the full limit itself, so N gateways allow up to N times the configured
rate until a sync recovers. `/readyz` is unaffected.

1. Check reachability and the URL: `redis-cli -u "$LUMEWARP_SHARED_LIMITS_REDIS_URL" ping`.
2. Check `lumewarp_shared_limits_sync_errors_total{reason="connect|timeout|script"}` and
   `lumewarp_shared_limits_last_sync_age_seconds`.
3. A timeout usually means the round trip plus the script exceeds
   `--shared-limits-sync-ms` (10–1000 ms; it doubles itself up to 1 s, but the base must fit
   the deployment's Redis). Measure with `redis-cli -u "$URL" --latency`.
4. Gateways share counters only when both the Redis endpoint and the namespace match. One
   Redis or Valkey 6.2+ is supported; Cluster and Sentinel are not. `rediss://` needs a
   certificate the gateway trusts.
5. A failed sync whose write did reach Redis is harmless; the next retry overwrites the same
   absolute counts.

## Config versions are quarantined

An `INVALID_CONFIG` NACK quarantines that version for the whole zone, including gateways
that connect later; the gateway keeps serving its previous version. The quarantine is
persisted, so restarting does not clear it.

1. Read the last NACK code and reason on the Gateways page, and the gateway log:
   `kubectl -n lumewarp logs deploy/lumewarp-gateway | grep -iE 'nack|invalid config|apply'`.
2. Fix the source: an invalid URL, a router parameter the strategy rejects, a plugin that
   refuses `configure`, or a snapshot over `LUMEWARP_MAX_SNAPSHOT_BYTES`/`_KEYS`.
3. Publish a newer version by saving the corrected resource, or roll back to the last good
   version in **Config versions**. Either creates a new version, which supersedes the
   quarantined one for every gateway.
4. Recheck that `lumewarp_config_version` advances and the Gateways page shows no NACK.

`UNSUPPORTED_FEATURE` is not a zone quarantine: only the gateway that lacks the plugin or
capability skips that version, so fix that gateway and restart it.

## Alerts or incidents do not show up

Walk the chain from the metric to the banner; the first missing stage is the one to fix.

1. **The metric exists.** On a gateway: `curl -s http://127.0.0.1:9464/metrics | grep
   lumewarp_upstream_healthy` (or the circuit, TTFT or 5xx series). If it is absent, the
   upstream has no health check, chat check or circuit breaker configured.
2. **The zone join exists.** `lumewarp_gateway_info{zone}` must be present on every gateway;
   the shipped rules join it and produce no alert without it. Upgrade gateways older than
   that metric.
3. **Prometheus fires.** `curl -s http://prometheus:9090/api/v1/alerts | jq '.data.alerts[] |
   {alert: .labels.alertname, state}'`. If it is not firing, the `for` has not elapsed, the
   rules file is not loaded, or the scrape job does not match.
4. **Alertmanager received it.** `curl -s http://alertmanager:9093/api/v2/alerts | jq '.[]
   | .labels.alertname'`; the Prometheus `alerting` section must point at Alertmanager.
5. **The receiver accepted it.** Check the control-plane log for `POST
   /api/v1/alerts/alertmanager`: `404` means `LUMEWARP_ALERTMANAGER_TOKEN` is unset, `401`
   means the tokens differ, and `422` means the payload is not Alertmanager webhook version
   4. The route must send the alert to the Lumewarp receiver.
6. **The incident has targets and the banner shows it.** The `model`, `requested` or
   `upstream` label must name a catalog entry in the alert's zone (otherwise only
   administrators see the alert). The banner also needs `lumewarp_status`, a firing alert,
   and a name the user may call in a zone where it is deployed.

The full chain, with a rehearsal on the development stack, is in [Incident flow, end to
end](./incident-flow.md). The label contract and the receiver's limits are in [Alerts and
incidents](./alerts-and-incidents.md).

## Saved Test now and model list

Saved Test now (`POST /api/v1/upstreams/{id}/test`,
`POST /api/v1/models/{model_id}/deployments/{zone}/test`, `POST /api/v1/models/{id}/test`)
and `GET /api/v1/upstreams/{id}/models` run on a gateway of the upstream's zone.

- 409 `no_gateway_for_probe`: no connected gateway on the control-plane process can run it:
  the gateway must advertise `upstream_probe`, plus `auth:<plugin>` for a plugin upstream and
  `upstream_models` for the model list. Connect one, or check `Hello.plugins` and the
  gateway's capabilities. A same-zone gateway that answers probes but lacks `upstream_models`
  is too old for the model list: upgrade it.
- 409 `gateway_config_pending`: the saved configuration was not published, or no capable
  gateway applied it, within 5 s. Test again; if it persists, look for a failed compile in the
  control plane's log or a rejected version on the Gateways page.
- 504 `probe_timeout`: the gateway did not answer within the upstream's timeout, capped at
  15 s, plus 2 s; check the upstream, the gateway's network and the auth plugin.
- 502 `probe_gateway_gone`: the gateway disconnected while probing.
- 502 `upstream_unavailable` for the model list: the probe failed, the gateway has not applied
  this upstream's saved configuration or cannot use its credential, or the body is not an
  OpenAI model list. Check the gateway's `LUMEWARP_ENCRYPTION_KEY` or `api_key_ref` variable
  for a credential problem.
- `not_found`, `not_found_model` or `config`: the gateway's snapshot does not hold a usable
  configuration for it, and the result is shown but not stored. `config` usually means the gateway cannot use the upstream's credential (a stored key without
  `LUMEWARP_ENCRYPTION_KEY`, or an unset `api_key_ref`).
- 422 `validation_error` for an unsaved form (`POST /api/v1/upstreams/test`,
  `POST /api/v1/models/test`): the form is for a zone other than the control plane's own
  (`LUMEWARP_ZONE`), where only a gateway can reach the upstream. Save it and use the saved
  Test now. A form with a WASM auth plugin must also be saved first, in every zone.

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
