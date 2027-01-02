# Control plane settings

One Python process serves everything: FastAPI (API + Admin UI), `grpc.aio`
(`ConfigService`, `UsageService`, gRPC health), the compiler loop, the background
schedulers and the Prometheus metrics listener all start and stop in the FastAPI lifespan. Running more than one process per
installation is not supported.

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/) (the repo has `uv.lock`).
- PostgreSQL 16+. The dev compose file runs one on `127.0.0.1:55432`.
- Node.js/pnpm only to build the Admin UI; the control plane serves static files and never
  runs Node at runtime.

## Ports and endpoints

| Listener | Default | Serves |
| --- | --- | --- |
| HTTP | `127.0.0.1:8091` | Admin UI at `/`, REST at `/api/v1`, the user-facing MCP endpoint at `/mcp`, `/docs` and `/openapi.json`, `/healthz` and `/readyz` |
| gRPC | `127.0.0.1:50051` | `lumewarp.config.v1.ConfigService`, `lumewarp.usage.v1.UsageService`, `grpc.health.v1.Health`. Every gateway holds one stream; any number of gateways may connect with the same token ([protocol](../config-protocol.md#gateway-sessions)). |
| Metrics | `127.0.0.1:9465` | Prometheus text format on any path (`/metrics`); see [Metrics](../reference/metrics.md). `LUMEWARP_METRICS_BIND=""` disables it. |

All listeners are plaintext unless `LUMEWARP_GRPC_TLS_CERT_FILE` and
`LUMEWARP_GRPC_TLS_KEY_FILE` configure TLS for the gRPC listener. The HTTP listener has no
TLS; terminate it outside the process. Set the binds to `0.0.0.0:...` in a container. The
metrics listener is separate from the HTTP port on purpose: it is unauthenticated, so keep
it off the public admin ingress.

### Readiness and lifecycle

- `GET /readyz` returns 200 only when the database is reachable, migrations are at head,
  and the gRPC server, compiler loop, rollover scheduler and (with a metrics listener) the
  metrics gauge refresher are alive. It
  returns 503 with `{"status":"not_ready","checks":{...}}` otherwise.
- `GET /healthz` is liveness only: the HTTP process is answering.
- The gRPC server is the critical background service. If it stops unexpectedly the process
  logs a critical error and sends itself SIGTERM so Kubernetes restarts it; other loops
  failing make readiness fail without exiting.
- SIGTERM stops accepting gRPC streams, signals the loops and waits up to 5 s
  (`SHUTDOWN_GRACE_SECONDS`) before cancelling what is left.
- `serve --workers` must be 1. The CLI refuses any other value: there is exactly one
  compiler/scheduler instance per installation.

## CLI

`serve` creates the default zone named by `LUMEWARP_ZONE` and a zone for every configured
gateway token at startup if each row is missing. The insert is idempotent and leaves an
existing row alone, including an archived row. One compiler task iterates all live zones;
each zone has its own source revision, outbox and config version stream.

| Command | What it does |
| --- | --- |
| `serve` | HTTP API + Admin UI (uvicorn, one worker), gRPC servers and background loops. `--http-bind` / `--grpc-bind` override the env settings; `--workers` must be 1. This is also the default when no subcommand is given. |
| `migrate [REV]` | Apply Alembic migrations up to `REV` (default `head`). `--downgrade REV` exists but downgrades are not supported; restore a database backup instead. |
| `openapi [-o FILE]` | Print the OpenAPI document; builds the app without connecting to the database. |
| `openfga init` | Create the store if it is missing, write Lumewarp's model if the store has none, then check it. An existing model is never replaced. |
| `openfga check` | Check the store and model without writing anything. |
| `hash-password` | Read a password from stdin (or prompt for it) and print its argon2id hash for `LUMEWARP_BREAK_GLASS_PASSWORD_HASH`. |
| `seed-dev` | Development only: requires `LUMEWARP_DEV_MODE=true`, a loopback database and `LUMEWARP_BREAK_GLASS_PASSWORD`. Seed a catalog and usage history into a running control plane; `--days`, `--seed` and `--no-usage` control what is written. |

The console script is `lumewarp-control-plane`; `python -m lumewarp_control_plane` is
equivalent.

## Settings

`pydantic-settings` reads these from the environment with the `LUMEWARP_` prefix; names are
case-insensitive. Values marked unset have no default and leave the feature off or to the
authorization backend. The tables below are the complete environment contract.

### Process and listeners

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_DATABASE_URL` | `postgresql+asyncpg://lumewarp:lumewarp@127.0.0.1:55432/lumewarp` | SQLAlchemy async URL used by the API, gRPC services, workers and Alembic. |
| `LUMEWARP_DB_POOL_SIZE` | `10` | SQLAlchemy connection pool size per process. |
| `LUMEWARP_HTTP_BIND` | `127.0.0.1:8091` | HTTP API/UI bind address (`host:port`, IPv6 hosts in brackets). |
| `LUMEWARP_GRPC_BIND` | `127.0.0.1:50051` | Gateway-facing gRPC bind address. |
| `LUMEWARP_METRICS_BIND` | `127.0.0.1:9465` | Prometheus metrics listener started by `serve` (`host:port`); empty string disables it. Not the admin API port, and not 9464 (the gateway admin listener's default). A bind failure aborts startup. |
| `LUMEWARP_GRPC_TLS_CERT_FILE` / `LUMEWARP_GRPC_TLS_KEY_FILE` | unset | PEM certificate chain and key. Both or neither; setting only one aborts startup, and unset means plaintext gRPC. |
| `LUMEWARP_BACKGROUND_ENABLED` | `true` | Start gRPC and the loops in `serve`. Tests set `false`; keep it true in production. |
| `LUMEWARP_ZONE` | `default` | Default config zone created at startup. |
| `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` | unset | One fixed token per zone, at least 32 characters; `<ID>` is the uppercase zone ID with `-` replaced by `_`. Declares the zone at startup and keeps only its SHA-256 hash in memory. See [Zone tokens](./gateway.md#zone-tokens). |

### Admin access and sessions

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_INITIAL_ADMIN_EMAIL` | unset | Email that becomes `proxy_admin` on its first verified OIDC login while no proxy_admin exists. Unset leaves break-glass as the only way to create the first one. Changing the setting afterwards never moves the role. |
| `LUMEWARP_BREAK_GLASS_PASSWORD_HASH` | unset | Argon2id hash of the emergency password (`lumewarp-control-plane hash-password`); an invalid hash aborts startup. See [Emergency access](./identity.md#emergency-access-break-glass). |
| `LUMEWARP_BREAK_GLASS_PASSWORD` | unset | Plaintext emergency password; refused unless `LUMEWARP_DEV_MODE=true`. The hash wins if both are set. |
| `LUMEWARP_DEV_MODE` | `false` | Development only: allows the plaintext password and `seed-dev`. |
| `LUMEWARP_BREAK_GLASS_SESSION_TTL_SECONDS` | `3600` | Emergency session lifetime, 60–14400. |
| `LUMEWARP_BREAK_GLASS_ALLOWED_CIDRS` | empty (any) | Client networks allowed to use the emergency login; others get 404. |
| `LUMEWARP_TRUSTED_PROXIES` | empty | Proxy networks whose `X-Forwarded-For` is followed to find the client address for the break-glass rate limit and allowed networks. |
| `LUMEWARP_SECRET_KEY` | unset | At least 32 characters; required with `LUMEWARP_OIDC_ISSUER`. Derives the AES-256-GCM key for the login-state cookie. Changing it invalidates pending logins only. |
| `LUMEWARP_ENCRYPTION_KEY` | unset | At least 32 characters. Seals upstream API keys stored by the control plane; every gateway needs the same value. Changing it makes stored keys unreadable until they are entered again. |
| `LUMEWARP_PUBLIC_URL` | unset | External base URL of the control plane, used for the OIDC redirect URI (`<url>/api/v1/session/oidc/callback`); unset derives it from the request. |
| `LUMEWARP_SESSION_TTL_SECONDS` | `43200` (12 h) | Absolute session lifetime, at least 60 s. |
| `LUMEWARP_SESSION_COOKIE_SECURE` | `true` | `Secure` flag on the session cookie; turn off only for plain-HTTP development on a non-localhost name. |
| `LUMEWARP_SSO_DISPLAY_NAME` | unset | The IdP's name on the login button (`Sign in with <name>`); unset shows `Sign in with SSO`. With SSO the break-glass password is folded under "Emergency sign-in". |

### SSO (OIDC)

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_OIDC_ISSUER` | unset | Issuer URL; unset disables SSO. |
| `LUMEWARP_OIDC_CLIENT_ID` | unset | Client ID registered at the IdP. |
| `LUMEWARP_OIDC_CLIENT_SECRET` | unset | Client secret; leave unset for a public PKCE client. |
| `LUMEWARP_OIDC_SCOPES` | `openid email profile` | Scopes requested from the IdP. |
| `LUMEWARP_OIDC_JIT_USERS` | `true` | Create a user with no grants on first login; `false` admits only users that already exist by email. |
| `LUMEWARP_OIDC_REQUIRE_EMAIL_VERIFIED` | `true` | Require `email_verified: true` before an OIDC email links an existing account, creates a user or bootstraps the initial admin. `false` trusts the claim and startup logs a warning; see [Sign-in and authorization](./identity.md#sso-login-oidc). |

### The user-facing MCP server

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_API_MCP_ENABLED` | `true` | Serve the user-facing MCP endpoint at `/mcp`, authenticated by personal access tokens. `false` makes `/mcp` and its protected-resource metadata 404. See [Use Lumewarp from an MCP client](../self-service/mcp-client.md). |
| `LUMEWARP_API_MCP_ALLOWED_ORIGINS` | empty | Comma-separated browser origins allowed to call `/mcp`, for example `https://app.example`. Empty allows only the origin of `LUMEWARP_PUBLIC_URL`, or no browser origin when that is unset; a request without an `Origin` header is always accepted. |

### Authorization (org and team relations)

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_AUTHZ_BACKEND` | `builtin` | Authorization backend for direct org/team relations: `builtin` (`org_admins` + `team_members`), `openfga`, `http` or a `lumewarp.authz` entry-point name. See [Authorization](../admin/index.md). |
| `LUMEWARP_AUTHZ_TIMEOUT_SECONDS` | `2` | Bound on every authorization backend call; a timeout is an error (503), never a deny. |
| `LUMEWARP_AUTHZ_HTTP_URL` | unset | `http` backend endpoint for a single check. |
| `LUMEWARP_AUTHZ_HTTP_TOKEN` | unset | Optional bearer token for the three `http` endpoints. |
| `LUMEWARP_AUTHZ_HTTP_LIST_URL` | unset | Optional list endpoint; without it Lumewarp checks candidates one by one. |
| `LUMEWARP_AUTHZ_HTTP_CHANGES_URL` | unset | Optional changes feed for the key reconciler; without it the reconciler only rescans. |
| `LUMEWARP_OPENFGA_URL` | unset | OpenFGA HTTP API. |
| `LUMEWARP_OPENFGA_STORE` | unset | Store by name, looked up once; set exactly one of this and `LUMEWARP_OPENFGA_STORE_ID`. Two stores with the name are an error. |
| `LUMEWARP_OPENFGA_STORE_ID` | unset | Store by id instead of name. |
| `LUMEWARP_OPENFGA_MODEL_ID` | unset | Pin one model; unset, every request uses the store's latest model, so writing a new model needs no restart. |
| `LUMEWARP_OPENFGA_API_TOKEN` | unset | Optional bearer token for OpenFGA's API. |
| `LUMEWARP_OPENFGA_OBJECT_TYPES` | `{}` | JSON map renaming Lumewarp's types to an existing store's, for example `{"team": "llm_team", "org": "llm_org"}`. |
| `LUMEWARP_OPENFGA_RELATIONS` | `{}` | JSON map renaming Lumewarp's relations, for example `{"team.admin": "owner"}`. |

The `http` wire contract and the OpenFGA model are described in
[Sign-in and authorization](./identity.md#authorization-backends).

### Key reconciler

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_KEY_RECONCILE_ENABLED` | `true` | Run the loop that suspends a user's keys after their team membership is removed in an external backend. |
| `LUMEWARP_KEY_RECONCILE_POLL_SECONDS` | `2` | Poll interval for a backend with a changes feed (OpenFGA). |
| `LUMEWARP_KEY_RECONCILE_FULL_SECONDS` | `300` | Full rescan interval, also used when the backend has no changes feed. |

### Alertmanager receiver

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_ALERTMANAGER_TOKEN` | unset | Bearer token of the Alertmanager webhook receiver, at least 32 characters. Unset, `POST /api/v1/alerts/alertmanager` answers 404; an empty or short value aborts startup. See [Alerts and incidents](./alerts-and-incidents.md). |

### Config compilation and stream

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_MAX_SNAPSHOT_BYTES` | `67108864` (64 MiB) | Compilation fails above this serialized size. |
| `LUMEWARP_MAX_SNAPSHOT_KEYS` | `200000` | Compilation fails above this key count. |
| `LUMEWARP_GRPC_MAX_MESSAGE_BYTES` | `67108864` (64 MiB) | gRPC send/receive limit, additionally capped by grpcio's hard limit. |
| `LUMEWARP_ACK_TIMEOUT_SECONDS` | `30` | Close a config session that has not ACKed/NACKed within this time. |
| `LUMEWARP_GRPC_HEARTBEAT_SECONDS` | `15` | Interval between `ConfigUpdate.heartbeat` messages on a config stream whose gateway advertises `stream_heartbeat`; `0` disables heartbeats, at most `3600`. Keep three intervals at or above `LUMEWARP_ACK_TIMEOUT_SECONDS`: a gateway reconnects after three silent intervals and a snapshot still in transfer counts as silence, so a shorter interval can cut a slow transfer again on every reconnect. `Welcome.heartbeat_interval_ms` carries the interval to the gateway ([protocol](../config-protocol.md#heartbeats-and-stream-liveness)). |
| `LUMEWARP_CONFIG_VERSIONS_RETAINED` | `50` | Versions whose payloads compaction keeps (the latest is always kept; session-pinned bases are kept too). |

### Usage

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_MAX_USAGE_BATCH_EVENTS` | `10000` | Maximum events per `UsageService.Report` (1–10000; keeps asyncpg's parameter count in range). |
| `LUMEWARP_USAGE_RETENTION_DAYS` | `0` (keep everything) | Days of per-request usage events kept besides the current UTC day. Older daily partitions of `usage_events` are detached and dropped once a day at 00:00 UTC, each drop audited; the hourly rollup behind the Usage page is never dropped. Events for a day older than this are discarded on arrival. See [Usage retention](#usage-retention). |
| `LUMEWARP_USAGE_CATALOG_GRACE_SECONDS` | `300` | When an event's start matches no catalog-name interval, attribute it to a unique same-kind owner within this window; `0` disables the fallback. |

### Playground

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `LUMEWARP_PLAYGROUND_GATEWAY_URL` | unset | Playground gateway URL seeded into the default zone when that zone is first created; a zone that already exists keeps its value. The control plane, not the browser, sends requests to it, so it must be reachable from the control plane. Other zones set their URL on the Zones page; see [Zones](../admin/zones.md#declare-and-configure-a-zone). |

Gateway token rotation is covered with the rest of the contract in
[Zone tokens](./gateway.md#zone-tokens); sign-in behaviour is in
[Sign-in and authorization](./identity.md).

## Usage retention

`usage_events` is a table partitioned by UTC day. Before the usage service starts, the control
plane makes sure the partitions from seven days ago to seven days ahead exist, and a daily
task at 00:00 UTC keeps that window rolling, takes a lock so only one replica works, and
applies `LUMEWARP_USAGE_RETENTION_DAYS`: the current day and that many previous days are kept
and older partitions are dropped whole, which is instant and returns the disk (a plain
`DETACH` takes a brief exclusive lock on the table). An event for a day with no partition,
such as a gateway replaying its spool after a long outage, gets that day's partition created on
demand when the day is still inside retention, and is dropped otherwise.

Retention only bounds the per-request detail. Usage totals, budgets and the
[Usage](../admin/usage-and-audit.md#how-usage-is-stored) page come from tables it does not touch.
A failed maintenance pass is retried every few minutes and counted in
`lumewarp_cp_usage_partitions_errors_total`; the `LumewarpCPUsagePartitionMaintenanceFailing`
alert watches it. There is no `DEFAULT` partition on purpose.

## Admin UI

The UI is a Vite SPA compiled to static files, not a Node runtime:

```sh
cd ../ui
pnpm install
pnpm build:cp    # builds the UI and copies it into the control plane's static directory
```

Set `LUMEWARP_DOCS_URL` before `pnpm build:cp` to point Home's manual links at another site;
the default is `https://lumewarp.github.io/lumewarp/`; the control-plane image takes the same
value as `--build-arg LUMEWARP_DOCS_URL=…`. The Login page and
the account menu show the running control-plane version, linked to its GitHub release.

The static mount serves the build at `/`: hashed `assets/*` are immutable, other files are
revalidated, and unknown paths without a file extension fall back to `index.html` for
client-side routing. `/api/*`, `/healthz`, `/readyz`, `/mcp`, `/.well-known/*` and `/docs` are
never answered with the SPA; missing assets are JSON 404s. Without a build the control plane still serves the API
and docs, and logs a warning at startup. Restart the process after copying a new build. The
wheel build includes the static directory as package data.

## Deployment

[Deploy with Helm](./helm.md) runs this service with `/readyz` and `/healthz` probes, the
HTTP/gRPC/metrics Service (plus an optional ServiceMonitor for the metrics port), the
database URL Secret and a migration hook Job. [Deploy with Docker](./docker.md) runs it with
Compose next to Postgres and a gateway. Either way the control plane stays at one replica.
