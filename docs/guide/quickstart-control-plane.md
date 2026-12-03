# Quick start: with the control plane

The control plane owns the config; the gateway follows it over gRPC and keeps the
last ACKed snapshot on disk so it can keep serving (and restart) while the control
plane is down.

## Fastest path: the development stack

With Docker and `make`, one command starts every piece: Postgres, Valkey, Keycloak,
the mock upstream and example MCP/A2A servers, the control plane, the Vite Admin UI
and four gateways (two per zone). Inside herdr it opens a `lumewarp-dev` tab with one
pane per service; elsewhere it runs everything in the terminal with prefixed logs
(`make dev-all`). Every start also runs the seed, so there is a working catalog, team,
keys and 30 days of usage to click through.

```sh
make dev
```

Open <http://127.0.0.1:5173/> and sign in as `alice@example.com` with the password
`lumewarp`. The first verified login for `LUMEWARP_INITIAL_ADMIN_EMAIL` becomes
`proxy_admin`. Call the seeded demo router with the seeded key:

```sh
curl -sS -H "Authorization: Bearer $(cat .dev/demo-key)" \
  -H 'Content-Type: application/json' \
  http://127.0.0.1:4000/v1/chat/completions \
  --data-binary '{"model":"demo","messages":[{"role":"user","content":"Hello"}]}'
```

The key in `.dev/demo-key` belongs to zone `default`; `.dev/demo-key-prod` is its
`prod` counterpart. The stack runs zone `default` on <http://127.0.0.1:4000/> and
<http://127.0.0.1:4001/> (admin `127.0.0.1:9464` and `9466`), and zone `prod` on
<http://127.0.0.1:4002/> and <http://127.0.0.1:4003/> (admin `9468` and `9470`).
Each pair shares its zone token and rate limits through a
Valkey at `127.0.0.1:56379`, without persistence ([shared
limits](../operations/gateway.md#shared-rate-limits)). The control plane assigns each
stream's gateway id in its first `Welcome`; a reconnect gets a new id and row.

### Development accounts

The logins are defined in `deploy/dev/keycloak/realm.json`, `deploy/dev/compose.yaml`
and the `Makefile`.

| Login | Where | Username | Password | Access |
| --- | --- | --- | --- | --- |
| SSO | <http://127.0.0.1:5173/> | `alice@example.com` | `lumewarp` | Installation admin: first login becomes `proxy_admin` through `LUMEWARP_INITIAL_ADMIN_EMAIL` |
| SSO | <http://127.0.0.1:5173/> | `bob@example.com` | `lumewarp` | Plain user: no team and no grants until an admin adds them |
| SSO | <http://127.0.0.1:5173/> | `carol@example.com` | `lumewarp` | Plain user: no team and no grants until an admin adds them |
| Emergency | <http://127.0.0.1:5173/> | none | `dev-break-glass` | Emergency admin session; `LUMEWARP_BREAK_GLASS_PASSWORD` overrides the password |
| Keycloak console | <http://127.0.0.1:18080/> | `admin` | `lumewarp` | Administers the IdP, not Lumewarp |
| Open WebUI | <http://127.0.0.1:3000/> | none | none | Chat client with the demo key: the gateway's models, and its MCP tools as the `Lumewarp` tool server; only with `DEV_EXTRAS=1` |
| Grafana | <http://127.0.0.1:13000/> | none | none | Anonymous admin with the shipped dashboards in the `Lumewarp` folder; only with `DEV_EXTRAS=1` |

### What the seed creates

Every start runs `uv run lumewarp-control-plane seed-dev` against the running
control plane. It keeps the small demo and a larger catalog for the pages and
dashboards.

| Seeded | What it contains |
| --- | --- |
| Demo | The model `mock-local` deployed in both zones, the router `demo` over it, the alias `demo-latest`, and a team `demo` with one key per zone (`.dev/demo-key`, `.dev/demo-key-prod`). |
| Tenancy | The orgs `acme` and `research` (the existing `default` stays), the teams `search`, `platform` and `ml-research`, six users as members or team admins (one of them an org admin), and a service account with one key per zone in every team. |
| Catalog | Five priced models (`llama-3.1-8b`, `qwen2.5-32b`, `gpt-4o-mini`, `bge-m3`, `whisper-large-v3`) deployed on the mock upstream in both zones, the aliases `chat-default` and `embed`, the routers `chat` (with session affinity) and `chat-ab`, and a model group. |
| Policy | MCP/A2A grants for `example` and `helper`, and org, team, member and service-account limits and budgets above the seeded spend. |
| Usage | 30 UTC days ending now, in both zones: weekday/weekend and hour-of-day curves, calls through models, aliases and routers, streaming and non-streaming, embeddings, transcription, MCP `tools/call` and A2A requests, and about 3% 429/5xx with their outcomes and error codes. |
| Incidents | Seven demo alerts in six incidents with matching traffic: one is still firing, so the status banner shows, and one outage is reported by two gateways. |

It also health-checks the seeded mock upstreams every 5 seconds. Key secrets are in
`.dev/seed-keys`, not the database. The run deletes and re-ingests only the seed
teams' `usage_events` and rebuilds their monthly totals, so the window slides
forward and other teams' history is untouched. `seed-dev --days N --seed N
--no-usage` changes the window or seeds the catalog only; it refuses to run unless
`LUMEWARP_DEV_MODE` is on and the database is loopback.

Postgres is at `127.0.0.1:55432`, with database, user and password all `lumewarp`.
The control plane's HTTP API and UI listen on `127.0.0.1:8091`, its gRPC listener on
`127.0.0.1:50051`, and its metrics on `127.0.0.1:9465`.

### Extras and lifecycle

`DEV_EXTRAS=1 make dev` also starts Open WebUI, a Prometheus at `127.0.0.1:19090`
that scrapes the gateways and the control plane with the shipped rules
(`deploy/prometheus/rules.yaml`, label `namespace="dev"`), an Alertmanager at
`127.0.0.1:19093` that posts every alert to the control plane's receiver (which then
shows the status banner and Incidents), and a Grafana with the dashboards from
`deploy/grafana/dashboards`. [Incident flow, end to end](../operations/incident-flow.md#rehearse-it-on-the-development-stack)
shows how to break the mock upstream and follow an incident.

Ctrl+C or `make dev-stop` (for the herdr tab) stops the stack and removes the
containers; Postgres data and Open WebUI chats stay in their volumes, and
`make dev-reset` removes those too. `make dev-down` removes the containers alone and
`make dev-run-<service>` runs one service in the foreground; `make dev-seed` seeds
again. The `Makefile` header lists the services, ports and settings.

The stack uses the built-in authorization backend and does not start OpenFGA. Use
`DEV_AUTHZ=openfga make dev` to also start an OpenFGA at `127.0.0.1:18081`, create
its store and make it the authorization backend.

## Manual setup

Use this path to run the pieces yourself, or when you want to see how the snapshot is
built. You need Docker for the dev Postgres, `uv` for the control plane, and a Rust
toolchain for the gateway. The Admin UI build also needs Node 24 and pnpm; skip it
for an API-only setup.

1. Start the mock upstream as described in [Quick start: standalone
   gateway](./quickstart-standalone.md#start-the-mock-upstream).
2. Start Postgres, migrate and serve the control plane:

   ```sh
   ./scripts/dev-db.sh up
   cd control-plane
   uv sync

   # Builds the Admin UI once; the control plane serves it at /.
   (cd ../ui && pnpm install && pnpm build:cp)

   uv run lumewarp-control-plane migrate
   export LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN='replace-with-a-random-secret-at-least-32-characters'
   LUMEWARP_DEV_MODE=true LUMEWARP_BREAK_GLASS_PASSWORD=dev-break-glass \
     LUMEWARP_SESSION_COOKIE_SECURE=false \
     uv run lumewarp-control-plane serve
   ```

   The HTTP API/UI listens on `127.0.0.1:8091`; gateway-facing gRPC listens on
   `127.0.0.1:50051`. The dev Postgres from `scripts/dev-db.sh` listens on
   `127.0.0.1:55432`, so it does not collide with a local 5432.
3. Open <http://127.0.0.1:8091/> and use the emergency login with the password
   `dev-break-glass` (a plaintext password needs `LUMEWARP_DEV_MODE=true`; production
   uses an argon2id hash and OIDC, see [Sign-in and
   authorization](../operations/identity.md)). The control plane creates the default
   zone and reads its fixed gateway token from `LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN`
   at startup. The token must be at least 32 characters; the control plane keeps only
   its SHA-256 hash in memory. There is no token-creation UI, API or CLI.
4. Create an org, then a team. An installation admin creates an org on **Orgs** with
   **New org** (or `POST /api/v1/orgs`). **Teams** creates a team in that org with **New
   team**; with one org it is preselected, and `POST /api/v1/teams` takes an explicit
   `org_id`. There is no default org, and a key belongs to a team.
5. Start the gateway in another terminal with that token:

   ```sh
   cd gateway
   # Use exactly the value configured as LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN above.
   export LUMEWARP_GATEWAY_TOKEN='replace-with-a-random-secret-at-least-32-characters'
   cargo run --release -- --control-plane http://127.0.0.1:50051 \
     --gateway-token-env LUMEWARP_GATEWAY_TOKEN \
     --state-dir /tmp/lumewarp-state --zone default
   ```

   The gateway is not ready until it has a first config version (`/v1/*` and the
   admin `/readyz` return 503), and the process never falls back to an open router.
   The control plane publishes an empty version when it starts, so here the gateway
   is ready at once and answers 401 until a key exists.
6. Create the catalog in the default zone:
   - an upstream for `http://127.0.0.1:9100/v1` (kind `openai_compatible`),
   - a global model named `mock-local` deployed in the default zone using upstream
     model `mock`,
   - a router named `demo` with that model as its member (`mock-local` is callable by
     itself too; a router adds strategy, retries and fallbacks, and an alias is one
     more name),
   - a service account of the team and an API key for it (the `lw-...` secret is
     shown once).

Creating those resources publishes a snapshot; the gateway applies it and accepts
the key:

```sh
curl -sS -H "Authorization: Bearer lw-..." -H 'Content-Type: application/json' \
  http://127.0.0.1:4000/v1/chat/completions \
  --data-binary '{"model":"demo","messages":[{"role":"user","content":"Hello"}]}'
```

Usage lands in the UI after the next report batch (about one second); budgets are
enforced eventually. See [Zones](../admin/zones.md) for the header switcher and other
zones, [Control plane](../operations/control-plane.md) for settings, SSO,
authorization backends, the catalog, plugins and operations, and
[`docs/config-protocol.md`](../config-protocol.md) for the stream contract.

## Next

- Call it from an OpenAI client: [Authentication and keys](../using/index.md).
- Give the model a price, limits and a router strategy: [Models and
  aliases](../admin/catalog.md) and [Routers](../admin/routers.md).
- Follow an alert from rule to banner: [Incident flow, end to
  end](../operations/incident-flow.md).
