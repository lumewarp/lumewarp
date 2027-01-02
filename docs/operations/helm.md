# Deploy with Helm

The chart in [`deploy/helm/lumewarp`](https://github.com/lumewarp/lumewarp/tree/main/deploy/helm/lumewarp)
deploys the control plane and a gateway (one replica or many) on Kubernetes. Each release
also publishes it as `oci://ghcr.io/lumewarp/charts/lumewarp`, versioned like the images.
For one host without Kubernetes, see [Deploy with Docker](./docker.md); for a cluster
without Helm, [Deploy with plain manifests](./kubernetes.md); for a database and OpenFGA
in the same install, [Deploy with Helm: full stack](./helm-stack.md). For what the
parts are, see [Deploy](./index.md).

## Prerequisites

- Kubernetes 1.25+ and Helm 3.
- A reachable PostgreSQL 16+ database and a Secret containing its SQLAlchemy async URL
  (`postgresql+asyncpg://user:password@host:5432/db`).
- Container images for both components: the published ones (the default; an empty tag
  means the chart's app version) or your own built from `gateway/Dockerfile` and
  `control-plane/Dockerfile` ([Building images](./index.md#building-images)); set the
  repositories and tags in `values.yaml` (`global.imageTag` sets both tags at once).
  - Gateway image: the `lumewarp` binary on `PATH`.
  - Control-plane image: the `lumewarp_control_plane` Python package installed for
    `python -m lumewarp_control_plane`; include the built Admin UI
    (`cd ui && pnpm build:cp`) if the UI should be served at `/`.

## Install

Create the database Secret and, if upstream keys will be stored in the Admin UI, the
encryption Secret:

```sh
kubectl create namespace lumewarp
kubectl -n lumewarp create secret generic lumewarp-control-plane \
  --from-literal=database-url='postgresql+asyncpg://lumewarp:secret@postgres.example:5432/lumewarp'
kubectl -n lumewarp create secret generic lumewarp-encryption \
  --from-literal=encryption-key="$(openssl rand -base64 48)"
```

The chart creates `<release>-gateway-tokens` with one random 48-character token per zone:
`global.zone`, plus every zone in `global.gatewayTokens.zones`. Set
`global.gatewayTokens.secretName` to use an existing Secret with
`LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` keys instead. The chart creates this Secret only when the
control plane is in the same release: a gateway-only release (`controlPlane.enabled=false`)
must set `global.gatewayTokens.secretName` to a Secret holding its zone's token, and each
zone's gateways are their own release (the gateway uses only `global.zone`'s token). Read
the generated token with:

```sh
kubectl -n lumewarp get secret lumewarp-gateway-tokens \
  -o jsonpath='{.data.LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN}' | base64 -d
```

The token contract, including rotation, is in [Zone tokens](./gateway.md#zone-tokens).
The commands below install the published chart; from a checkout, use the path
`deploy/helm/lumewarp` instead of `$CHART` and drop `--version`. `VERSION` is the release
to install; the latest release is v0.6.1.

```sh
CHART=oci://ghcr.io/lumewarp/charts/lumewarp
VERSION=<version>
```

```sh
helm install lumewarp "$CHART" --version "$VERSION" -n lumewarp \
  --set controlPlane.databaseUrl.secretName=lumewarp-control-plane \
  --set global.encryptionKey.secretName=lumewarp-encryption
```

The control plane creates the default zone and any zone declared by a token environment
variable at startup. The gateway runs one replica by default. `gateway.replicaCount` raises
that: every replica uses the zone's token and is its own gateway
([Gateway replicas](#gateway-replicas)).

### Check the install

```sh
kubectl -n lumewarp wait --for=condition=available deploy/lumewarp-control-plane --timeout=5m
kubectl -n lumewarp rollout status deploy/lumewarp-gateway --timeout=5m
# with gateway.persistence.enabled the gateway is a StatefulSet:
# kubectl -n lumewarp rollout status statefulset/lumewarp-gateway --timeout=5m
kubectl -n lumewarp port-forward svc/lumewarp-control-plane 8091:8091
curl -s http://127.0.0.1:8091/readyz
```

The control plane's `/readyz` answers `ready` only when the database is reachable,
migrations are at head and its loops are alive. The gateway's `/readyz` is on its admin
port; forward `svc/lumewarp-gateway 9464:9464` and expect `ready` once the first snapshot
is applied.

### First sign-in

Installation admins are stored in Postgres: the first verified login whose email matches
`controlPlane.initialAdminEmail` becomes the proxy_admin, who can then assign other admins (and
every admin can assign more). Break-glass can create the first proxy_admin too when the setting
is empty, and is the recovery path when the proxy_admin leaves. A user must sign in through OIDC
once before receiving an installation role (assign/transfer return 409 otherwise), because a new
identity cannot be linked to an already privileged account. Set
`controlPlane.breakGlass.passwordHashSecret.name` to an existing Secret holding an argon2id hash
(`lumewarp-control-plane hash-password`).

`controlPlane.databaseUrl.secretName` defaults to `lumewarp-control-plane`.
`global.zone` (default `default`) is the config zone the control plane
publishes and the gateway follows.

## What gets deployed

| Object | Notes |
| --- | --- |
| Control-plane Deployment | One replica. Runs the HTTP API + UI, gRPC ConfigService/UsageService, compiler loop and monthly rollover. `strategy: Recreate`. |
| Control-plane Service | `http` (8091), `grpc` (50051) and `metrics` (9465, Prometheus `/metrics`; only with `controlPlane.metrics.enabled`) ports. |
| Migration Job | Helm `pre-install,pre-upgrade` hook running `python -m lumewarp_control_plane migrate` with the database Secret. |
| Gateway Deployment | One replica by default. Each pod is a gateway with an id assigned by the control plane for its stream; all pods use the zone token. Boots from its state volume, then follows the config stream; `/readyz` stays 503 until a snapshot is loaded. |
| Gateway StatefulSet | Instead of the Deployment when `gateway.persistence.enabled`: same pod, one ReadWriteOnce claim per pod from a `volumeClaimTemplate`. |
| Gateway Service | `http` (4000) and `admin` (9464, `/metrics` + `/readyz`) ports. |
| Gateway headless Service | Only with persistence: the governing Service of the StatefulSet (`clusterIP: None`). |
| Gateway PodDisruptionBudget / HorizontalPodAutoscaler | Optional, `gateway.podDisruptionBudget` and `gateway.autoscaling`; see [Gateway replicas](#gateway-replicas). |
| Valkey Deployment, Service and Secret | Only when `valkey.enabled`: shared rate limits across gateways; see [Shared rate limits](#shared-rate-limits). |
| ServiceMonitors, PrometheusRule, Grafana dashboards | Optional, `monitoring.*`: ServiceMonitors for the gateway admin port and the control-plane `metrics` port, the alert rules, and a ConfigMap with the dashboards. The first two require the Prometheus Operator CRDs; see [Observability](./observability.md#alert-rules-and-grafana-dashboards). |

Readiness/liveness:

- Control plane: `/readyz` requires a reachable database, migrations at head and live
  gRPC/compiler/rollover tasks; `/healthz` is liveness.
- Gateway: `/readyz` on the admin port requires a loaded snapshot; `/healthz` stays
  healthy during a control-plane outage so Kubernetes does not restart a gateway that is
  correctly serving its cached config. With `gateway.configStreamLivenessTimeoutMs` set,
  `/healthz` answers 503 `config_stream_stale` after that long without proof of a live
  config stream, and the kubelet restarts the pod
  ([Config stream liveness](./gateway.md#config-stream-liveness)).

## Day 2: operate

### Upgrade

Set `VERSION` to the new release and upgrade the release; the `pre-upgrade` migration Job
runs before the new control-plane pod, so the database is at head first:

```sh
helm upgrade lumewarp "$CHART" --version "$VERSION" -n lumewarp --reuse-values
kubectl -n lumewarp rollout status deploy/lumewarp-control-plane
kubectl -n lumewarp rollout status deploy/lumewarp-gateway
# or statefulset/lumewarp-gateway with gateway.persistence.enabled
```

`--reuse-values` keeps the values set at install, including any `global.imageTag`; add
`--set global.imageTag=<version>` to move both images, or set a component's own
`image.tag`. Gateway pods are replaced by a rolling update; each new pod boots from its
state volume and follows the config stream.

`helm rollback lumewarp <revision>` restores the Kubernetes objects, not the database.
There is no schema downgrade: restore the database backup taken before the upgrade. The
full runbook, including the migration window for large releases, is in [Upgrades and
limits](./upgrades.md#upgrade-runbook).

### Rotate credentials

- **Gateway zone token:** change the Secret value for the zone and restart the control
  plane and its gateways; there is no grace period. See [Zone tokens](./gateway.md#zone-tokens).
- **Encryption key:** a new value makes every stored upstream key unreadable; re-enter
  each one after the rollout, or keep the old value.
- **OIDC secret key:** rotating it invalidates pending logins only.
- **Gateway id key:** rotating it invalidates MCP sessions and every A2A task and context
  id already handed out; set `gateway.idKey.secretName` and restart the gateway pods.

### Gateway replicas

`gateway.replicaCount` sets how many gateway processes serve the deployment; with
autoscaling the HorizontalPodAutoscaler chooses the number. Every pod is its own gateway.
The control plane assigns each config stream a gateway id in its first `Welcome`
(`<hostname>-<8 hex>`), so the Admin UI's Gateways page has one row per stream, connected
first. A reconnect or pod restart gets a new id and row; the old row stays listed for 24
hours after it disconnects. The Service load balances across the live pods, and a rolling
update adds new gateways. See [Gateway settings](./gateway.md) for the token environment
contract and handshake.

Three consequences:

- **Rate limits count per gateway by default.** Without a shared Redis a key's rpm and tpm
  apply to each pod, so three gateways admit up to three times the limit.
  Configure [shared rate limits](#shared-rate-limits) to count them once.
- **A fresh pod may be unready.** With the default state directory a new pod has no cached
  snapshot and `/readyz` answers 503 until the control plane sends one, while the other
  gateways keep serving.
- **Rejections differ in blast radius.** A gateway that NACKs `INVALID_CONFIG` quarantines the
  version for the whole zone, including gateways that start later; one that NACKs
  `UNSUPPORTED_FEATURE` skips only that version, while the others apply it. A gateway that
  already applied a version keeps it until the next one. During a rolling upgrade the
  old-build pods can keep an older config and NACK every version that needs the new build,
  so finish the rollout before publishing such a config.

#### State volume

`gateway.persistence.enabled=false` (the default) renders the gateway as a Deployment
whose state directory (`/var/lib/lumewarp`) is a per-pod `emptyDir`. Setting it to `true` renders a StatefulSet with
a `volumeClaimTemplate` instead: one ReadWriteOnce claim per pod, `size` and `storageClass`
from the values, created by the chart, so every pod keeps its cached snapshot across
restarts. The StatefulSet needs a governing headless Service (`lumewarp-gateway-headless`),
which the chart adds and which exposes `http` only, so Prometheus does not discover every pod a
second time; clients keep calling the regular Service. There is no `existingClaim` option: one claim cannot serve several pods.

Kubernetes treats a StatefulSet's claim template as immutable: `gateway.persistence.size`,
`.storageClass` and `.annotations` are fixed once the StatefulSet exists, and changing them makes
the next `helm upgrade` fail with `updates to statefulset spec ... are forbidden`. To change one,
delete the StatefulSet while leaving its pods and claims alone, then upgrade:

```sh
kubectl -n lumewarp delete statefulset lumewarp-gateway --cascade=orphan
helm upgrade lumewarp "$CHART" --version "$VERSION" -n lumewarp \
  --reuse-values --set gateway.persistence.size=5Gi
```

The upgrade recreates the StatefulSet with the new template and adopts the running pods.
Existing claims keep their size — edit each one if the StorageClass allows expansion
(`state-lumewarp-gateway-<ordinal>`), or delete it and let its pod recreate it — and only
newly created pods get the new template.

Switching persistence on a live release changes the kind: Helm deletes the object it no longer
renders (the Deployment when persistence is turned on, the StatefulSet and its headless Service
when it is turned off) and creates the other, so the pods restart once. Claims created from the
`volumeClaimTemplate` are not part of the release and stay behind; delete them when they are no
longer needed. A pod removed from a StatefulSet — scaled down, or in the middle of a rollout that shrinks
it — leaves its claim behind too.

The state directory holds three things: the last good snapshot, the **usage spool** and the
budget ledger. The spool keeps usage events across a gateway restart and a control-plane outage
(at least once; at most the last ~100 ms before a crash is lost, see [Gateway
settings](./gateway.md#usage-spool)), and it can grow to `gateway.usageSpool.maxBytes` (the gateway's
default is 1 GiB) when the control plane is unreachable. Size the volume for it:

- With the default `emptyDir` the spool survives a container restart but not a rescheduled
  pod; set `gateway.persistence.emptyDirSizeLimit` above `maxBytes` to keep a runaway spool from
  filling the node (a pod that exceeds the limit is evicted, so keep headroom), or leave it empty for no cap.
- With persistence, `gateway.persistence.size` must hold at least `maxBytes` plus a few hundred
  MiB; the chart default `2Gi` fits the default spool limit. An existing StatefulSet keeps the
  claim size it was created with on `helm upgrade` (earlier charts defaulted to `1Gi`, below
  the spool cap): resize it as described above, or lower `gateway.usageSpool.maxBytes` to fit.
  When the spool reaches its cap the newest events are dropped and
  `lumewarp_usage_spool_dropped_total{reason="full"}` counts them.

#### Autoscaling and disruptions

`gateway.autoscaling.enabled` renders an `autoscaling/v2` HorizontalPodAutoscaler and drops
the fixed replica count from the workload. It targets CPU utilization against
`gateway.resources.requests.cpu`, between `minReplicas` and `maxReplicas`, so it needs
metrics-server; with no CPU request it never scales.

`gateway.podDisruptionBudget.enabled` renders a `PodDisruptionBudget` with `minAvailable` or
`maxUnavailable`. It is only rendered when the gateway can have more than one pod
(`replicaCount > 1` or autoscaling on), because a budget over a single pod only blocks node
drains.

### Shared rate limits

The gateway decides admission locally and never calls Redis on the request path: it syncs its
counts with the other gateways in the background. rpm and tpm are counted per
gateway unless the gateways share a Redis, so several gateway pods need one to honour a
key's limit once. A gateway keeps serving when Redis is unreachable; it falls back to
counting for itself, which makes the limits per gateway again until the sync recovers. The
`lumewarp_shared_limits_*` metrics and the `LumewarpSharedLimitsFallback` alert show both
([Observability](./observability.md)).

#### Bundled Valkey

`valkey.enabled=true` adds one Valkey (Redis protocol, BSD-licensed) to the release: a
ClusterIP Service on 6379, a Deployment of a pinned image, and a Secret with its password. It
keeps nothing on disk — every key the limiter writes expires within 150 s, so a restart only
costs a short fallback window — runs as the image's non-root user with a read-only root
filesystem, and answers `ping` for its probes. The gateway receives
`LUMEWARP_SHARED_LIMITS_REDIS_URL` built from that Service and the password, interpolated by
the kubelet from a `secretKeyRef`, so the password never appears in a manifest.

With `valkey.auth.existingSecret` unset the chart creates the password Secret itself, once,
with a random 32-character password, and reuses it on every upgrade (`lookup`). `helm
template` has no cluster to ask and renders a new one each time. A password supplied through
`valkey.auth.existingSecret` (or `gateway.sharedLimits.redis.existingSecret`) must be
URL-safe (no `@ : / % # ?`), because the chart interpolates it into the Redis URL. The
Secret's key holds the password alone, without a URL around it; `valkey.auth.existingSecretKey`
names the key (default `password`).

Valkey writes the password to a config file on its ephemeral `/data` volume at startup and runs
`valkey-server` from it, so the password is never an argument of the server process. The pods
read it once, at startup: after rotating the password Secret, restart the Valkey pod and the
gateway pods (`kubectl rollout restart deploy/<release>-lumewarp-valkey` and
`deploy/<release>-lumewarp-gateway`, or `statefulset/` when persistence is on), otherwise they
keep using the old password until something restarts them.

#### An existing Redis

To use a Redis you run yourself, managed or in another namespace, create a Secret with the
full URL (`rediss://` for TLS) and point the gateway at it:

```sh
kubectl -n lumewarp create secret generic lumewarp-redis-url \
  --from-literal=url='redis://:password@redis.example:6379/0'
```

```yaml
gateway:
  sharedLimits:
    redis:
      existingSecret: lumewarp-redis-url   # key: url
    syncMs: 100          # optional, 10-1000; the gateway default is 100
    namespace: default   # optional; the config zone by default
```

`valkey.enabled` and `gateway.sharedLimits.redis.existingSecret` are mutually exclusive: a
release with both fails to render.

#### Several releases on one Redis

One release can hold the gateway replicas and their Valkey; a gateway-only release elsewhere
(another cluster, `controlPlane.enabled=false`, `gateway.controlPlaneUrl` set) points at the
same Redis with `gateway.sharedLimits.redis.existingSecret`. Every gateway that should share
counts needs the same Redis and the same `gateway.sharedLimits.namespace`, which is the
config zone unless it is set. Router state — health, circuit breakers, latency — stays local
to each gateway.

### Upstream API keys

An upstream's API key can be entered in the Admin UI instead of naming a gateway
environment variable. It is stored sealed with `LUMEWARP_ENCRYPTION_KEY`, which both the
control plane and every gateway need. Create a Secret with at least 32 random characters
and point the chart at it:

```sh
kubectl create secret generic lumewarp-encryption \
  --from-literal=encryption-key="$(openssl rand -base64 48)"
```

```yaml
global:
  encryptionKey:
    secretName: lumewarp-encryption
    key: encryption-key
```

It is separate from `LUMEWARP_SECRET_KEY` (OIDC login cookie, control plane only).
Changing it makes the stored keys unreadable: gateways NACK the next snapshot until every
stored key is entered again.

### Gateway plugins (WASM)

Plugins are not in the gateway image: a plugin is one `.wasm` file in its kind's
directory, so installing or replacing one is a file write plus a pod restart. The chart
mounts the volume you give it at `/etc/lumewarp/plugins`, or copies the published examples
into an `emptyDir`, and gives each kind a fixed subdirectory:

| Subdirectory | Kind | Advertised capability |
| --- | --- | --- |
| `router` | router strategy | `strategy:<name>` |
| `auth` | upstream auth | `auth:<name>` |
| `a2a-middleware` | A2A middleware | `a2a_middleware:<name>` |
| `llm-middleware` | LLM middleware | `llm_middleware:<name>`, `guardrail` |

The gateway side of this contract, including the four directory variables, the memory
limits and the `LUMEWARP_PLUGIN_SECRET_<NAME>` prefix, is in [Gateway
settings](./gateway.md#plugins).

Build the example components with `bash gateway/plugins/build.sh` (from the `gateway/plugins`
submodule, so run `git submodule update --init` in a fresh clone; see
[`docs/plugins.md`](../plugins.md) for the manifest, the sandbox and the
build of a new crate) and put the files on a volume:

```yaml
gateway:
  plugins:
    volume:
      persistentVolumeClaim:
        claimName: gateway-plugins   # holds router/, auth/, a2a-middleware/ and llm-middleware/
    memoryLimitBytes: "536870912"   # optional; the gateway default is 1 GiB
    secretEnvs:
      - gateway-plugin-secrets      # every key named LUMEWARP_PLUGIN_SECRET_<NAME>
```

A ConfigMap works when its keys are placed into the four directories:

```yaml
gateway:
  plugins:
    volume:
      configMap:
        name: gateway-plugins
        items:
          - {key: cheapest-first.wasm, path: router/cheapest-first.wasm}
          - {key: hmac-signature.wasm, path: auth/hmac-signature.wasm}
```

The examples are also published as `ghcr.io/lumewarp/lumewarp-plugins:<version>`: the five
examples at `/plugins/<kind>/<name>.wasm`, and an entrypoint that copies them into
`/mnt/plugins`. Set `gateway.plugins.image.repository` to install them without a volume; the
chart runs the image as an init container into an `emptyDir`:

```yaml
gateway:
  plugins:
    image:
      repository: ghcr.io/lumewarp/lumewarp-plugins
      # tag: empty uses global.imageTag, then the chart appVersion
      # pullPolicy: IfNotPresent
```

`image` and `volume` are mutually exclusive: the image populates the emptyDir, while a
volume is already populated. The image holds the examples only; your own plugin goes on a
volume.

The default `volume: {}` (and an empty `image.repository`) mounts nothing and sets no
directory variable, which is valid: built-in strategies and built-in auth are native code. A
directory that the variable names but that does not exist refuses to start the gateway, so
create all four subdirectories on a volume even when one stays empty.

`memoryLimitBytes` is the gateway's process-wide plugin memory budget; `secretEnvs` turns
every key of each listed Secret into `LUMEWARP_PLUGIN_SECRET_<NAME>`, which an
`upstream-auth` component reads through `secret()`. The host does not scope them per
plugin, so put the plugin name in the key. No credential belongs in plugin settings: those
are stored in the snapshot and the audit trail.

Deploy the component to every gateway before a router, MCP server, A2A agent or LLM upstream names it. A
gateway without it NACKs every version that references it — key revocations included —
until it is restarted with the file present.

#### MCP and A2A endpoints

The MCP and A2A endpoints need two more settings; LLM traffic reads neither.

```yaml
gateway:
  publicUrl: https://gateway.example.com  # LUMEWARP_GATEWAY_PUBLIC_URL
  idKey:
    secretName: lumewarp-gateway-id       # LUMEWARP_GATEWAY_ID_KEY from this Secret
    key: gateway-id-key
```

```sh
kubectl -n lumewarp create secret generic lumewarp-gateway-id \
  --from-literal=gateway-id-key="$(openssl rand -base64 48)"
```

`publicUrl` is the external base URL an agent card points at (the Host header is never
trusted) and must be an absolute http(s) URL without a query. The id key (base64, at least
32 bytes) MACs A2A task and context ids and seals MCP sessions, so it must be identical on
every gateway that serves the same installation; the chart takes it only from a Secret.
When the id key is unset both MCP and A2A answer 503; when only `publicUrl` is unset,
MCP still works and A2A answers 503. Nothing else is affected.

Both are read at startup: changing `publicUrl` or rotating the id key is a rollout, and a
rotation invalidates MCP sessions and the A2A task ids already handed out.

### SSO and authorization backend

The control plane reads every setting from `LUMEWARP_*` environment variables (see the
[Control plane](./control-plane.md)). Sign-in through an OIDC provider has its own values,
which the chart turns into `LUMEWARP_OIDC_ISSUER`, `LUMEWARP_OIDC_CLIENT_ID`,
`LUMEWARP_OIDC_CLIENT_SECRET`, `LUMEWARP_SECRET_KEY` and `LUMEWARP_PUBLIC_URL`; secrets
come from existing Secrets, never from `values.yaml`:

```sh
kubectl -n lumewarp create secret generic lumewarp-oidc \
  --from-literal=client-secret='...' \
  --from-literal=secret-key="$(openssl rand -base64 48)"
```

```yaml
controlPlane:
  oidc:
    issuer: https://keycloak.example.com/realms/lumewarp
    clientId: lumewarp-cp
    clientSecret:            # leave secretName empty for a public PKCE client
      secretName: lumewarp-oidc
      key: client-secret
    secretKey:               # required with an issuer: 32+ random characters
      secretName: lumewarp-oidc
      key: secret-key
    publicUrl: https://lumewarp.example.com
```

`secretKey` seals the OIDC login-state cookie (nonce and PKCE verifier); rotating it
invalidates pending logins only. A release with an `issuer` and no `secretKey.secretName`
fails to render, because the control plane refuses to start without the key. The variables
are rendered only when `issuer` is set. The IdP must allow the redirect URI
`<publicUrl>/api/v1/session/oidc/callback`. Settings the chart does not model, such as
`LUMEWARP_OIDC_SCOPES` and `LUMEWARP_OIDC_JIT_USERS`, go through `controlPlane.extraEnv`:

```yaml
controlPlane:
  extraEnv:
    - {name: LUMEWARP_OIDC_SCOPES, value: "openid email profile"}
```

The authorization backend has its own values. For [OpenFGA](./identity.md#openfga):

```yaml
controlPlane:
  authz:
    backend: openfga
    openfga:
      url: http://openfga.openfga:8080
      store: lumewarp          # by name; or storeId
      init: true               # init container: create the store and model when missing
      # Optional:
      # modelId: 01H...        # pin a model; empty = the store's latest
      # apiTokenSecret: {name: lumewarp-openfga, key: api-token}
      # objectTypes: {team: llm_team, org: llm_org}
      # relations: {team.admin: owner}
```

With `init: true` the pod waits until OpenFGA answers; an existing model is never replaced.
The `http` backend (`LUMEWARP_AUTHZ_HTTP_URL`, `LUMEWARP_AUTHZ_HTTP_TOKEN` and the optional
`LUMEWARP_AUTHZ_HTTP_LIST_URL` and `LUMEWARP_AUTHZ_HTTP_CHANGES_URL`) and plugins take their
settings through `extraEnv`, with
`controlPlane.authz.backend` naming them. Lumewarp answers direct `admin` (org/team) and
`member` (team) relations only; org administration is inherited from `team.org_id` by the
control plane.

## Values

[`values.yaml`](https://github.com/lumewarp/lumewarp/blob/main/deploy/helm/lumewarp/values.yaml)
carries a comment on every key; this table lists the ones you are likely to change. Every
component also takes `podAnnotations`, `podSecurityContext`, `securityContext`, `resources`,
`nodeSelector`, `tolerations` and `affinity` (the Valkey included), and the control plane and
the gateway take `extraEnv`. `nameOverride` and `fullnameOverride` are top-level.

| Value | Default | Meaning |
| --- | --- | --- |
| `global.imageTag` | empty | Tag of both images; empty means the chart's app version, and a component's own `image.tag` wins. |
| `global.imagePullSecrets` | `[]` | Pull secrets for every pod. |
| `global.commonLabels` | `{}` | Extra labels on every object. |
| `global.zone` | `default` | Config zone the control plane publishes and the gateway follows. |
| `global.encryptionKey.secretName` / `.key` | empty / `encryption-key` | Existing Secret with `LUMEWARP_ENCRYPTION_KEY` (32+ characters), given to both components; required once an upstream stores a key. |
| `global.gatewayTokens.secretName` / `.zones` | empty / `[]` | Existing Secret with `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` keys instead of the chart-created one; extra zones to include besides `global.zone`. |
| `controlPlane.enabled` | `true` | Deploy the control plane; always one pod. |
| `controlPlane.image.repository` / `.tag` | `ghcr.io/lumewarp/lumewarp-control-plane` / `global.imageTag` | Control-plane image. |
| `controlPlane.databaseUrl.secretName` / `.key` | `lumewarp-control-plane` / `database-url` | Existing Secret with `LUMEWARP_DATABASE_URL`. |
| `controlPlane.initialAdminEmail` | `""` | `LUMEWARP_INITIAL_ADMIN_EMAIL`: the email that becomes proxy_admin on its first verified login while no proxy_admin exists. Empty leaves emergency access only. |
| `controlPlane.breakGlass.passwordHashSecret.name` / `.key` | empty / `password-hash` | Existing Secret with `LUMEWARP_BREAK_GLASS_PASSWORD_HASH` (argon2id). Empty disables the emergency login. |
| `controlPlane.alertmanager.tokenSecret.name` / `.key` | empty / `token` | Existing Secret with `LUMEWARP_ALERTMANAGER_TOKEN` (32+ characters). Empty leaves the Alertmanager receiver off (it answers 404). See [Alerts and incidents](./alerts-and-incidents.md). |
| `controlPlane.oidc.issuer` / `.clientId` / `.publicUrl` | empty | OIDC sign-in; the variables render only with an `issuer`. See [SSO](#sso-and-authorization-backend). |
| `controlPlane.oidc.clientSecret.secretName` / `.key` | empty / `client-secret` | Existing Secret with the client secret; empty for a public PKCE client. |
| `controlPlane.oidc.secretKey.secretName` / `.key` | empty / `secret-key` | Existing Secret with `LUMEWARP_SECRET_KEY`; required with an `issuer`. |
| `controlPlane.oidc.requireEmailVerified` | `true` | `LUMEWARP_OIDC_REQUIRE_EMAIL_VERIFIED`: require `email_verified` before an OIDC email links or creates a user; `false` trusts the claim. See [Sign-in and authorization](./identity.md#sso-login-oidc). |
| `controlPlane.authz.backend` | `builtin` | `LUMEWARP_AUTHZ_BACKEND`: `builtin`, `openfga`, `http` or a plugin name. |
| `controlPlane.authz.openfga.url` / `.store` / `.storeId` / `.modelId` / `.init` | empty / `lumewarp` / empty / empty / `false` | OpenFGA backend; needs `url` and a `store` or `storeId`. |
| `controlPlane.authz.openfga.apiTokenSecret.name` / `.key` | empty / `api-token` | Existing Secret with OpenFGA's bearer token. |
| `controlPlane.authz.openfga.objectTypes` / `.relations` | `{}` | Names that differ from Lumewarp's in an existing store. |
| `controlPlane.service.type` / `.httpPort` / `.grpcPort` / `.metricsPort` | `ClusterIP` / `8091` / `50051` / `9465` | Control-plane Service. |
| `controlPlane.metrics.enabled` | `true` | Serve `lumewarp_cp_*` metrics on `metricsPort`; off leaves the port unexposed. |
| `controlPlane.grpcTls.enabled` / `.secretName` / `.certKey` / `.keyKey` | `false` / empty / `tls.crt` / `tls.key` | TLS for the gateway-facing gRPC listener from one Secret; the gateway verifies with the WebPKI roots only. |
| `controlPlane.migrate.enabled` / `.backoffLimit` | `true` / `3` | The `pre-install,pre-upgrade` migration Job. |
| `controlPlane.terminationGracePeriodSeconds` | `20` | Pod grace period. |
| `gateway.enabled` | `true` | Deploy the gateway; the chart creates its zone token Secret, so a first install needs no separate token step. Set `false` only for a control-plane-only release. |
| `gateway.replicaCount` | `1` | Gateway pods; every pod is its own gateway. |
| `gateway.autoscaling.enabled` / `.minReplicas` / `.maxReplicas` / `.targetCPUUtilizationPercentage` | `false` / `2` / `5` / `80` | HorizontalPodAutoscaler; replaces `replicaCount`. |
| `gateway.podDisruptionBudget.enabled` / `.minAvailable` / `.maxUnavailable` | `false` / `1` / empty | Set one of the two; rendered only when the gateway can have more than one pod. |
| `gateway.image.repository` / `.tag` | `ghcr.io/lumewarp/lumewarp-gateway` / `global.imageTag` | Gateway image. |
| `gateway.controlPlaneUrl` | empty | Defaults to this release's control-plane gRPC Service; required with `controlPlane.enabled=false`. |
| `gateway.server.shutdownGraceMs` / `.headerReadTimeoutMs` / `.bodyReadTimeoutMs` | `25000` / `30000` / `30000` | Listener timeouts; the listen addresses follow `service.port` and `service.adminPort`. |
| `gateway.server.streamIdleTimeoutMs` | `300000` | `server.stream_idle_timeout_ms`: longest gap between two frames of an upstream response before the gateway aborts it; `0` disables ([Gateway settings](./gateway.md#stream-idle-timeout)). |
| `gateway.configStreamLivenessTimeoutMs` | `0` | `LUMEWARP_CONFIG_STREAM_LIVENESS_TIMEOUT_MS` on the gateway: fail the admin `/healthz` with 503 `config_stream_stale` after this many milliseconds without proof of a live config stream; `0` leaves the variable unset (off). The kubelet restarts the pod while the stream stays silent, so 10 minutes (`600000`) or more is recommended ([Config stream liveness](./gateway.md#config-stream-liveness)). |
| `gateway.usageSpool.maxBytes` | `""` | `LUMEWARP_USAGE_SPOOL_MAX_BYTES`: size at which the [usage spool](./gateway.md#usage-spool) drops the newest events; `0` is unlimited; empty = the gateway default, 1 GiB. The spool lives in the state directory. |
| `controlPlane.usageRetentionDays` | `""` | `LUMEWARP_USAGE_RETENTION_DAYS`: days of per-request usage events kept besides the current UTC day; empty or `0` keeps everything ([Usage retention](./control-plane.md#usage-retention)). |
| `gateway.persistence.enabled` | `false` | `false` = Deployment with a per-pod `emptyDir`; `true` = StatefulSet with one ReadWriteOnce claim per pod. |
| `gateway.persistence.size` / `.storageClass` / `.annotations` | `2Gi` / default class / `{}` | The claim of each pod; fixed once the StatefulSet exists (an upgrade keeps the existing claim size). It holds the snapshot, the usage spool and the budget ledger, so size it above `gateway.usageSpool.maxBytes`. |
| `gateway.persistence.emptyDirSizeLimit` | `""` | Cap on the `emptyDir` state directory when persistence is off; exceeding it evicts the pod. Empty = no cap. |
| `gateway.plugins.volume` | `{}` | Existing volume source mounted at `/etc/lumewarp/plugins`; empty loads no plugins. |
| `gateway.plugins.image.repository` / `.tag` / `.pullPolicy` | empty / empty / `IfNotPresent` | Init container that copies this image's `/plugins` into an `emptyDir`, for example `ghcr.io/lumewarp/lumewarp-plugins`; empty `repository` leaves it off; empty `tag` uses `global.imageTag`, then the chart appVersion; exclusive with `gateway.plugins.volume`. |
| `gateway.plugins.memoryLimitBytes` | `""` | `LUMEWARP_PLUGIN_MEMORY_LIMIT_BYTES`; empty = the gateway default, 1 GiB. |
| `gateway.plugins.secretEnvs` | `[]` | Existing Secrets whose keys become `LUMEWARP_PLUGIN_SECRET_<NAME>` for `secret()`. |
| `gateway.publicUrl` | `""` | `LUMEWARP_GATEWAY_PUBLIC_URL`: external base URL for agent cards; empty answers 503 on A2A. |
| `gateway.idKey.secretName` / `.key` | empty / `gateway-id-key` | Existing Secret with `LUMEWARP_GATEWAY_ID_KEY` (base64, 32+ bytes), identical on every gateway; empty answers 503 on MCP and A2A. |
| `gateway.sharedLimits.redis.existingSecret` / `.existingSecretKey` | empty / `url` | Existing Secret with the full `redis://` or `rediss://` URL; exclusive with `valkey.enabled`. |
| `gateway.sharedLimits.syncMs` / `.namespace` | `""` | `LUMEWARP_SHARED_LIMITS_SYNC_MS` (10–1000; empty = 100) and the Redis key namespace (empty = the zone; gateways that share counts must agree). |
| `gateway.service.type` / `.port` / `.adminPort` | `ClusterIP` / `4000` / `9464` | Gateway Service; the admin port serves `/metrics` and `/readyz`. |
| `gateway.otel.endpoint` / `.samplingRatio` | empty / `1` | OTLP/HTTP collector base URL (empty = no traces) and the share of requests exported, 0 to 1. |
| `gateway.terminationGracePeriodSeconds` | `35` | Must exceed `server.shutdownGraceMs` / 1000 + 5 s + margin. |
| `gateway.podSecurityContext` | UID/GID/fsGroup `65532`, `runAsNonRoot: true` | Matches the gateway image so the state volume is writable; override only for a custom image with another UID/GID. |
| `valkey.enabled` | `false` | Deploy one Valkey in the release for shared rate limits. |
| `valkey.image.repository` / `.tag` | `valkey/valkey` / `8.1.11-alpine` | Pinned Valkey image. |
| `valkey.auth.existingSecret` / `.existingSecretKey` | empty / `password` | Existing Secret holding the password alone (URL-safe); empty means the chart creates one once with a random value. |
| `valkey.service.port` | `6379` | Service and container port. |
| `monitoring.serviceMonitor.enabled` / `.interval` / `.scrapeTimeout` / `.labels` | `false` / `30s` / empty / `{}` | ServiceMonitors for the gateway admin port and the control-plane metrics port; `labels` lets your Prometheus select them. |
| `monitoring.prometheusRule.enabled` / `.labels` | `false` / `{}` | PrometheusRule with the alerts; `labels` must match your `ruleSelector`. |
| `monitoring.grafanaDashboards.enabled` / `.sidecarLabel` / `.sidecarLabelValue` | `false` / `grafana_dashboard` / `"1"` | ConfigMap with the dashboards for the Grafana sidecar. |

## Full stack: lumewarp-stack

[`deploy/helm/lumewarp-stack`](https://github.com/lumewarp/lumewarp/tree/main/deploy/helm/lumewarp-stack)
is an umbrella chart that adds a bundled single-pod PostgreSQL and optional OpenFGA to this
chart, for evaluation and small installs. It is not published to the registry; install it
from a checkout of the release tag. Install, `values-openfga.yaml`, the production-database
overrides and the caveats are in [Deploy with Helm: full stack](./helm-stack.md).

## Checking the chart

`deploy/helm/check.sh` lints the chart and renders a matrix of value sets — defaults,
replicas, autoscaling, persistence, the bundled Valkey, an external Redis, and combinations —
asserting the resulting kinds, replica counts, volume claims and environment variables, and
that a rejected combination fails. It uses `helm` from `PATH` or the `alpine/helm` image
through docker:

```sh
bash deploy/helm/check.sh
bash deploy/helm/lumewarp-stack/check.sh   # the full-stack chart (fetches the OpenFGA chart)
```

By hand:

```sh
helm lint deploy/helm/lumewarp --strict
helm template lumewarp deploy/helm/lumewarp -n lumewarp \
  --set controlPlane.databaseUrl.secretName=db

# Expected to fail: the bundled Valkey and an external Redis URL are exclusive.
helm template lumewarp deploy/helm/lumewarp -n lumewarp \
  --set valkey.enabled=true \
  --set gateway.sharedLimits.redis.existingSecret=redis-url
```

`kubectl port-forward svc/lumewarp-control-plane 8091:8091` reaches the UI/API; probe the
gateway with `kubectl port-forward svc/lumewarp-gateway 4000:4000` and
`curl localhost:4000/healthz`.
