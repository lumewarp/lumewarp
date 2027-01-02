# Deploy with Docker

[`deploy/docker/`](https://github.com/lumewarp/lumewarp/tree/main/deploy/docker) runs
Lumewarp on one Docker host with Compose: PostgreSQL, the control plane and one gateway, from
the published images. For Kubernetes use [Helm](./helm.md); for what each part needs, see
[Deploy](./index.md).

| File | |
| --- | --- |
| `compose.yaml` | The services: `postgres`, a one-shot `migrate`, `control-plane`, and `gateway`. |
| `compose.plugins.yaml` | Opt-in override: copies the example WASM plugins from the plugins image into a volume and gives the gateway the four plugin directories. |
| `gateway.yaml` | The gateway's local settings: its two listeners. |
| `env.example` | Every setting the file reads; copy it to `.env`. |

What the host exposes:

| Port | Service | Bound to |
| --- | --- | --- |
| 4000 | Gateway API | all interfaces |
| 9464 | Gateway admin (`/metrics`, `/readyz`; no authentication) | `127.0.0.1` |
| 8091 | Control plane: Admin UI and API | `127.0.0.1` |
| 9465 | Control plane metrics | `127.0.0.1` |

The gRPC port (50051) and Postgres stay on the Compose network. Put a TLS reverse proxy in
front of 8091 (and of 4000 if clients are not on the same network) before exposing them.

## 1. Settings

```sh
cp -r deploy/docker /srv/lumewarp && cd /srv/lumewarp
cp env.example .env
```

In `.env`, set at least:

- `LUMEWARP_VERSION`: the release to run. The example file and the Compose files default to
  the release of the checkout they come from.
- `POSTGRES_PASSWORD`.
- `LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN`: at least 32 characters. This fixed token declares
  the default zone to the control plane and is also supplied to the gateway.
- `LUMEWARP_ENCRYPTION_KEY`: at least 32 random characters (`openssl rand -base64 48`). The
  gateway gets the same value.
- `LUMEWARP_BREAK_GLASS_PASSWORD_HASH`: the emergency login, used to sign in the first time.
  Create the hash with the image itself:

  ```sh
  docker compose run --rm -T control-plane hash-password <<< 'choose a long password'
  ```

  Paste it with every `$` doubled (`$$argon2id$$v=19$$…`): Compose reads `$` in `.env` as the
  start of a variable.

`LUMEWARP_SESSION_COOKIE_SECURE=true` keeps session cookies HTTPS-only, which is right
behind a TLS proxy. Browsers accept them on `http://localhost` too; set it to `false` only
to sign in over plain HTTP on another host name.

## 2. Start the control plane

```sh
docker compose up -d
curl -s http://127.0.0.1:8091/readyz
```

`migrate` runs first and exits; the control plane starts when it succeeded, and `/readyz`
answers `"status":"ready"` once the database, migrations and background tasks are up.
`migrate` runs again on every `up`, which is harmless at the same version. The control
plane creates the default zone at startup and reads its gateway token from
`LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN`.

## 3. Connect the gateway

The gateway uses the same secret as the control plane's
`LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN`; the Compose configuration passes it to both
processes. Another zone uses its own `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` on the control plane
and a gateway release with `--zone` set to that zone. The token contract and rotation are in
[Zone tokens](./gateway.md#zone-tokens).

```sh
docker compose ps                        # migrate exited 0; control-plane and gateway are up
curl -s http://127.0.0.1:9464/readyz     # "ready" once the first config version is applied
```

## 4. Create the routing config

In the Admin UI, create an upstream, a model, an org, a team and a key (the
[control-plane quick start](../guide/quickstart-control-plane.md) walks through it). Each
change publishes a config version that the gateway applies within seconds; then:

```sh
curl -sS -H "Authorization: Bearer lw-..." -H 'Content-Type: application/json' \
  http://127.0.0.1:4000/v1/chat/completions \
  --data-binary '{"model":"<model name>","messages":[{"role":"user","content":"Hello"}]}'
```

An upstream on the Docker host itself is not `127.0.0.1` from inside the gateway container:
use the host's address on the Compose network, or put the upstream on the same network.

For everyone else, set up SSO: add the `LUMEWARP_OIDC_*` settings and `LUMEWARP_SECRET_KEY`
from [Sign-in and authorization](./identity.md) to `.env`, with
`LUMEWARP_INITIAL_ADMIN_EMAIL` naming the person who becomes `proxy_admin` at first login.

## Example WASM plugins

Each release after v0.5.0 publishes the five example plugins as
`ghcr.io/lumewarp/lumewarp-plugins:<version>`; set `LUMEWARP_VERSION` in `.env` to such a release. The override file starts a one-shot `plugins`
service that copies them into a `gateway-plugins` volume, and points the gateway at the four
directories on it:

```sh
docker compose -f compose.yaml -f compose.plugins.yaml up -d
```

The one-shot runs as UID 65532, like the gateway, and the gateway mounts the volume
read-only. Keep both `-f` options on every `docker compose` command
for this deployment: `up` without the override recreates the gateway without the plugin
mount. Re-run `up -d` after changing `LUMEWARP_VERSION`. A release that drops a plugin leaves
its file in the volume; after `down`, `docker volume rm lumewarp_gateway-plugins` starts it
clean without touching the database. A plugin of your own goes into the same volume, under
`router/`, `auth/`, `a2a-middleware/` or `llm-middleware/`, copied as UID 65532:

```sh
docker run --rm -u 65532:65532 -v lumewarp_gateway-plugins:/p -v "$PWD":/s:ro busybox cp /s/my-strategy.wasm /p/router/
```

## Operating it

| Task | How |
| --- | --- |
| Logs | `docker compose logs -f gateway control-plane` |
| Another zone | Set `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` on the control plane and pass the same secret to its gateway; see [Zone tokens](./gateway.md#zone-tokens). |
| MCP and A2A | Set `LUMEWARP_GATEWAY_ID_KEY` (`openssl rand -base64 32`) and `LUMEWARP_GATEWAY_PUBLIC_URL` in `.env` |
| Alerts and incidents | Uncomment `LUMEWARP_ALERTMANAGER_TOKEN` in `.env`; the control plane reads `.env` through `env_file`, so `compose.yaml` does not change ([Alerts and incidents](./alerts-and-incidents.md)). Leave an unused variable commented out: an empty token is refused at startup |
| WASM plugins | Use `compose.plugins.yaml` for the published examples, or mount a directory into the gateway and set `LUMEWARP_ROUTER_PLUGIN_DIR`, `LUMEWARP_AUTH_PLUGIN_DIR`, `LUMEWARP_A2A_MIDDLEWARE_DIR` and `LUMEWARP_LLM_MIDDLEWARE_DIR` ([Gateway plugins](../plugins.md#loading)); plugin secrets are `LUMEWARP_PLUGIN_SECRET_*` variables |
| Metrics | Scrape `127.0.0.1:9464/metrics` and `127.0.0.1:9465/metrics` ([Metrics, alerts and tracing](./observability.md)) |
| Usage spool and retention | `LUMEWARP_USAGE_SPOOL_MAX_BYTES` (default 1 GiB) caps the gateway's disk spool, which lives in the `gateway-state` volume ([Usage spool](./gateway.md#usage-spool)); `LUMEWARP_STREAM_IDLE_TIMEOUT_MS` aborts upstream streams that go silent; `LUMEWARP_USAGE_RETENTION_DAYS` (uncomment it in `.env`) bounds the per-request usage table ([Usage retention](./control-plane.md#usage-retention)) |
| Backups | The `postgres` volume holds everything. The gateway's `gateway-state` volume is a cache of the config it rebuilds from the control plane, but it also holds usage events not yet delivered and the budget ledger: keep the volume across upgrades |
| A new release | Back up the `postgres` volume, set `LUMEWARP_VERSION`, and `docker compose up -d`: `migrate` upgrades the database in place before the control plane starts. There is no downgrade; to go back, restore the backup ([Upgrades](./upgrades.md)) |

The gateway keeps serving its last config while the control plane is stopped, and a
restarted gateway boots from the snapshot in its volume.

Compose does not restart a container because its health check fails. A gateway given
`LUMEWARP_CONFIG_STREAM_LIVENESS_TIMEOUT_MS` (add it to the gateway's `environment` in
`compose.yaml`) therefore only answers 503 `config_stream_stale` on its admin `/healthz`; it
keeps running, and nothing restarts it unless something outside Compose acts on that
status. On Kubernetes the kubelet restarts it
([Config stream liveness](./gateway.md#config-stream-liveness)).

Both containers run as non-root users without a shell in the gateway image (distroless), so
debug from the logs and the admin endpoints.

## A standalone gateway

Without a control plane, the gateway image serves from one YAML file
([Gateway YAML](../reference/gateway-yaml.md)). Listeners must bind all interfaces inside
the container:

```yaml
# lumewarp.yaml
server:
  listen: 0.0.0.0:4000
  admin_listen: 0.0.0.0:9464
  api_keys: ["<sha256 of the client key>"]
upstreams:
  - {name: vllm, kind: vllm, base_url: 'http://vllm.internal:8000/v1', api_key_env: VLLM_API_KEY}
models:
  - {name: llama-3.1-8b, upstream: vllm, upstream_model: meta-llama/Llama-3.1-8B-Instruct, type: llm}
```

```sh
docker run -d --name lumewarp-gateway --restart unless-stopped \
  -p 4000:4000 -p 127.0.0.1:9464:9464 \
  -v "$PWD/lumewarp.yaml:/etc/lumewarp/lumewarp.yaml:ro" \
  -e VLLM_API_KEY \
  ghcr.io/lumewarp/lumewarp-gateway:<version> --config /etc/lumewarp/lumewarp.yaml
```

`<version>` is the release to run; the latest release is v0.6.1.

The YAML is read once at startup: restart the container to apply a change. Generate the
client key and its hash as in [Gateway YAML](../reference/gateway-yaml.md#server).
