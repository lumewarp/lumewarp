# Deploy

Lumewarp is two programs. The **gateway** (Rust) is what clients call; it serves from an
in-memory config snapshot and keeps the last good one on disk. The **control plane**
(Python, with PostgreSQL) owns the configuration, serves the Admin UI and the management
API, and streams config to gateways over gRPC. Clients never talk to the control plane, and
a gateway keeps serving while the control plane is down.

## Choose a way to deploy

| Option | Run it when | You get | Trade-offs | Page |
| --- | --- | --- | --- | --- |
| `lumewarp` Helm chart | Production Kubernetes with a database you operate. | Control plane, one or more gateways, migration hook, optional ServiceMonitors, alerts and dashboards. | You provide PostgreSQL, TLS, an ingress and (for several gateways) Redis. | [Deploy with Helm](./helm.md) |
| `lumewarp-stack` Helm chart | Evaluation or a small install on Kubernetes. | The `lumewarp` chart plus a single-pod PostgreSQL and optional OpenFGA. | The bundled database has no replication and no backups; not for production. | [Full stack](./helm-stack.md) |
| Plain manifests | A Kubernetes cluster without Helm. | PostgreSQL, OpenFGA, the control plane and one gateway; both migrations as Jobs, one file per component. | No Valkey, persistent gateway state, autoscaling or monitoring objects. | [Deploy with plain manifests](./kubernetes.md) |
| Docker Compose | One Docker host. | PostgreSQL, the control plane and one gateway from the published images. | One host, no HA, no built-in TLS. | [Deploy with Docker](./docker.md) |
| Standalone gateway | One gateway with no control plane. | The gateway reads one YAML file; useful behind an existing platform. | No Admin UI, database, usage history, self-service or config stream. | [Deploy with Docker](./docker.md#a-standalone-gateway), [Quick start](../guide/quickstart-standalone.md) |

<Figure name="deployment-topology" caption="The control plane compiles configuration from PostgreSQL and streams it to gateways over gRPC; clients call the gateway, and administrators use the control plane's UI and API." />

## Production checklist

- **Database.** PostgreSQL 16+ that you back up (point-in-time recovery preferred). The bundled
  stack database is for evaluation only.
- **One control plane.** Run exactly one control-plane process per installation; the compiler
  and monthly rollover scheduler are not replicated. Use `/readyz` and restart the pod on
  failure.
- **Gateways.** Use at least two gateway pods behind a Service or load balancer for
  availability, enable a persistent state volume (`gateway.persistence.enabled`) and size it
  above `gateway.usageSpool.maxBytes`. Finish a gateway rollout before publishing config that
  older builds do not support.
- **Shared limits.** With more than one gateway, deploy Valkey/Redis (`valkey.enabled`) or
  point every gateway at one Redis and the same namespace; otherwise rpm and tpm are counted
  per pod.
- **Secrets.** Keep the per-zone gateway tokens, `LUMEWARP_ENCRYPTION_KEY` (identical on the
  control plane and every gateway), `LUMEWARP_SECRET_KEY` and `LUMEWARP_GATEWAY_ID_KEY` in
  Secrets. Back up the encryption key separately: without it, stored upstream keys cannot be
  opened. Plan token rotation as a restart ([Zone tokens](./gateway.md#zone-tokens)).
- **TLS and exposure.** Terminate TLS in front of the control-plane HTTP port and the gateway
  client port. Keep the gateway admin port, the control-plane metrics port and the gRPC port
  on a private network.
- **Observability.** Scrape the gateway admin port and the control-plane metrics port, load the
  shipped alert rules, and point Alertmanager at the control plane (`LUMEWARP_ALERTMANAGER_TOKEN`).
  Add an OTLP collector if you need per-attempt traces.
- **Usage.** Choose `LUMEWARP_USAGE_RETENTION_DAYS`, size the database for the hourly rollup,
  and remember that the gateway spool keeps usage across a control-plane outage only while
  its state volume exists.
- **Upgrades.** Back up the database before migrating; downgrades are not supported ([Upgrade
  runbook](./upgrades.md#upgrade-runbook)).

## Images and chart

Each release publishes the images below; `<version>` is that release (the latest is v0.5.0):

- `ghcr.io/lumewarp/lumewarp-gateway:<version>` and
  `ghcr.io/lumewarp/lumewarp-control-plane:<version>` (stable releases also `X.Y` and
  `latest`);
- `ghcr.io/lumewarp/lumewarp-plugins:<version>`: the five example WASM plugins under
  `/plugins/<kind>/`, for Helm's `gateway.plugins.image` init container;
- the Helm chart at `oci://ghcr.io/lumewarp/charts/lumewarp` (`lumewarp-stack` is not
  published: install it from a checkout of the release tag);
- on the GitHub release: `lumewarp-<version>.yaml`, the plain Kubernetes manifests;
- on the GitHub release: the example WASM plugins with their `SHA256SUMS`, and both OpenAPI
  documents (`openapi-control-plane.json`, `openapi-gateway.json`).

| Image | Runs | User | Writable path |
| --- | --- | --- | --- |
| `lumewarp-gateway` | `lumewarp` (distroless). Arguments are the gateway's [flags](./gateway.md#flags). | 65532 | `/var/lib/lumewarp`, for the cached snapshot |
| `lumewarp-control-plane` | `python -m lumewarp_control_plane serve` (Python 3.12, with the Admin UI built in). The command is a [CLI command](./control-plane.md#cli): `migrate`, `hash-password`, ... | 10001 | none |
| `lumewarp-plugins` | `cp -R /plugins/. /mnt/plugins/` (busybox), for Helm's `gateway.plugins.image`: the five example plugins under `/plugins/<kind>/` | 65532 | none |

v0.3.0 rebuilt the database baseline for zones: a v0.2.x database is not upgraded, so
v0.3.0 starts on a new database ([Upgrades](./upgrades.md)).

### Building images

Both Dockerfiles use the repository root as build context, so the gateway can read `proto/`
and the control-plane image can build `ui/`. The gateway Dockerfile's `plugins` target builds
the example WASM plugins from the `gateway/plugins` submodule (clone it with
`--recurse-submodules`):

```sh
docker build -f gateway/Dockerfile -t registry.example/lumewarp-gateway:dev .
docker build -f gateway/Dockerfile --target plugins -t registry.example/lumewarp-plugins:dev .
docker build -f control-plane/Dockerfile -t registry.example/lumewarp-control-plane:dev .
```

## Ports

| Component | Port | What | Expose to |
| --- | --- | --- | --- |
| Gateway | 4000 | `/v1/*`, `/mcp`, `/a2a`: the API clients call | Clients |
| Gateway | 9464 | Admin: `/metrics`, `/readyz`, `/healthz`. **No authentication.** | Prometheus and probes only |
| Control plane | 8091 | Admin UI, `/api/v1`, `/healthz`, `/readyz`, `/docs` | Administrators and members (through HTTPS) |
| Control plane | 50051 | gRPC config stream and usage reports | Gateways only |
| Control plane | 9465 | Prometheus metrics (`lumewarp_cp_*`) | Prometheus only |

The gateway's client listener binds `0.0.0.0:4000` by default; its admin listener and both
control-plane listeners bind loopback (`127.0.0.1`). The chart and Compose bind the
containers to all interfaces and expose only the ports above. Terminate TLS in front of the
gateway client port and the control plane's HTTP port: both speak plain HTTP (the gRPC
listener can use TLS, [settings](./control-plane.md#settings)).

## What every deployment needs

A zone separates gateway configuration and traffic, not teams or identity. See [Zones](../admin/zones.md).

| Setting | Where | Why |
| --- | --- | --- |
| `LUMEWARP_DATABASE_URL` | Control plane | PostgreSQL 16+, as a SQLAlchemy async URL. |
| `migrate` | Control plane CLI, once | Creates the schema. `serve` creates the default zone and every zone declared by a gateway-token environment variable. A v0.2.x database is not upgraded to v0.3.0. |
| `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` | Control plane | One fixed token per zone, at least 32 characters; `<ID>` is the uppercase zone ID with `-` replaced by `_`. See [Zone tokens](./gateway.md#zone-tokens). |
| Same zone token | Gateway | Supply it through the variable named by `--gateway-token-env`. Any number of gateway processes may share it. |
| A persistent `--state-dir` | Gateway | The last good snapshot, so a restart while the control plane is down still serves. |
| `LUMEWARP_BREAK_GLASS_PASSWORD_HASH` | Control plane | Emergency login, and the way to sign in before SSO is set up. An argon2id hash from `hash-password`. |
| `LUMEWARP_ENCRYPTION_KEY` | Control plane **and every gateway**, same value | Seals upstream API keys entered in the Admin UI. |
| OIDC settings and `LUMEWARP_SECRET_KEY` | Control plane | Sign-in for everyone else ([Sign-in and authorization](./identity.md)). |
| `LUMEWARP_GATEWAY_ID_KEY`, `LUMEWARP_GATEWAY_PUBLIC_URL` | Gateway | Only for MCP and A2A. MCP needs the ID key; A2A needs both; a missing setting makes that endpoint answer 503. |

Optional, for a status banner and an incident history driven by your Prometheus alerts:
`LUMEWARP_ALERTMANAGER_TOKEN` on the control plane, see [Alerts and incidents](./alerts-and-incidents.md).

Run exactly one control-plane process per installation.
