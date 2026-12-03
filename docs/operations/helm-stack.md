# Deploy with Helm: full stack

[`deploy/helm/lumewarp-stack`](https://github.com/lumewarp/lumewarp/tree/main/deploy/helm/lumewarp-stack)
is an umbrella chart for an install that works from one command. It depends on the
`lumewarp` chart of the same version and adds the pieces Lumewarp needs but does not ship:

- **A PostgreSQL database** (`postgres.enabled`, on by default): one pod with one
  PersistentVolumeClaim (`postgres.persistence.size`, default 10Gi) and a generated password
  kept across upgrades, wired into the `lumewarp-stack-database` Secret the control plane
  reads. Set `postgres.auth.existingSecret` to supply the password yourself.
- **OpenFGA** (`openfga.enabled`, off by default): the official OpenFGA chart, using a
  second database (`openfga`) on the bundled PostgreSQL, with the control plane's
  `authz.openfga.url` pointing at it and `init: true`, so the store and model are created at
  startup.

The stack is for evaluation and small installs. For production, use the
[`lumewarp` chart](./helm.md) with a database you operate; the same chart values are used.

## Prerequisites

- Kubernetes 1.25+ and Helm 3.
- A storage class for the bundled PostgreSQL claim.
- A checkout of the release tag: the stack is not published to a registry. Fetch its
  dependencies (the `lumewarp` chart beside it and the OpenFGA chart from its repository)
  before installing.

## Install

`VERSION` is the release to install; the latest release is v0.5.0.

```sh
VERSION=<version>
git clone --depth 1 --branch "v$VERSION" https://github.com/lumewarp/lumewarp.git
cd lumewarp
helm repo add openfga https://openfga.github.io/helm-charts
helm dependency build deploy/helm/lumewarp-stack

kubectl create namespace lumewarp
kubectl -n lumewarp create secret generic lumewarp-encryption \
  --from-literal=encryption-key="$(openssl rand -base64 48)"

helm install lumewarp deploy/helm/lumewarp-stack \
  -n lumewarp \
  --set global.encryptionKey.secretName=lumewarp-encryption
```

The chart creates `<release>-gateway-tokens` with a random 48-character token for
`global.zone` and every zone in `global.gatewayTokens.zones`. Set
`global.gatewayTokens.secretName` to use an existing Secret with
`LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` keys. The token contract and rotation are in
[Zone tokens](./gateway.md#zone-tokens).

Read the generated token, then forward the UI:

```sh
kubectl -n lumewarp get secret lumewarp-gateway-tokens \
  -o jsonpath='{.data.LUMEWARP_GATEWAY_ZONE_DEFAULT_TOKEN}' | base64 -d
kubectl -n lumewarp port-forward svc/lumewarp-control-plane 8091:8091
curl -s http://127.0.0.1:8091/readyz
```

The stack's migration Job waits for PostgreSQL and runs `python -m lumewarp_control_plane
migrate`; the control plane stays unready until it completes. The gateway becomes ready
after its first snapshot.

## What the stack adds

| Object | Notes |
| --- | --- |
| PostgreSQL StatefulSet and Service | One pod, one claim (`postgres.persistence.size`), no replication and no backups. The generated password is kept across upgrades. |
| Database Secret | `lumewarp-stack-database`, key `database-url`, fixed because umbrella values cannot use the release name. One stack per namespace. |
| Migration Job | Ordinary Job (`migrate.enabled`) that waits for the bundled database. The `lumewarp` chart's own `pre-install,pre-upgrade` hook is turned off. |
| OpenFGA Deployment, Service and init container | Only with `openfga.enabled`; uses the bundled PostgreSQL's `openfga` database unless `openfga.datastore.uriSecret` is set. |

Values of the `lumewarp` chart go under a `lumewarp:` key, for example
`lumewarp.gateway.replicaCount`; `global.*` values (`global.imageTag`, `global.zone`,
`global.encryptionKey`, ...) apply to the whole stack. `postgres.*`, `openfga.*` and
`migrate.*` configure the add-ons.

## OpenFGA

`values-openfga.yaml` turns OpenFGA on and sets the control plane's authorization backend in
one file:

```sh
helm install lumewarp deploy/helm/lumewarp-stack -n lumewarp \
  -f deploy/helm/lumewarp-stack/values-openfga.yaml \
  --set global.encryptionKey.secretName=lumewarp-encryption
```

On an existing release, merge the same file:

```sh
helm upgrade lumewarp deploy/helm/lumewarp-stack -n lumewarp --reuse-values \
  -f deploy/helm/lumewarp-stack/values-openfga.yaml
```

The URL (`http://lumewarp-openfga:8080`), the init container and the datastore are filled in
for the bundled PostgreSQL. With `postgres.enabled=false`, OpenFGA needs its own datastore:
set `openfga.datastore.uriSecret` to a Secret whose `uri` key holds a `postgres://` URL. See
[Sign-in and authorization](./identity.md#openfga) for what the backend answers.

## A production database

The bundled database is for evaluation and small installs: a single pod, no replication,
no backups, no tuning. Everything Lumewarp stores, including key hashes and the audit trail,
lives in it, and deleting the release's claim deletes the data.

To use a database you operate, create the URL Secret and turn the bundled one off. Keep the
gateway enabled: it authenticates with the chart-created zone token.

```sh
kubectl -n lumewarp create secret generic lumewarp-control-plane \
  --from-literal=database-url='postgresql+asyncpg://lumewarp:secret@postgres.example:5432/lumewarp'

helm install lumewarp deploy/helm/lumewarp-stack \
  -n lumewarp \
  --set postgres.enabled=false \
  --set lumewarp.controlPlane.databaseUrl.secretName=lumewarp-control-plane \
  --set global.encryptionKey.secretName=lumewarp-encryption
```

With OpenFGA enabled and no bundled PostgreSQL, also set
`openfga.datastore.uriSecret`.

## Upgrade and rollback

```sh
git fetch --tags && git checkout "v$VERSION"
helm dependency build deploy/helm/lumewarp-stack
helm upgrade lumewarp deploy/helm/lumewarp-stack -n lumewarp --reuse-values
```

The migration Job runs alongside the rollout, not before it: the control plane is a single
pod with the `Recreate` strategy and reports unready until the schema is at head, while the
gateway keeps serving its last snapshot. Back up the database first. `helm rollback` restores
the Kubernetes objects only; there is no schema downgrade, so rolling back a migration means
restoring the backup ([Upgrades and limits](./upgrades.md#upgrade-runbook)).

Because the stack is not published, upgrade from the same checkout (or a new one) at the
target tag after `helm dependency build`; the bundled `lumewarp` chart version must match the
stack's.

## Checking the chart

`deploy/helm/lumewarp-stack/check.sh` lints the stack and renders its value matrix; it
fetches the OpenFGA chart first:

```sh
bash deploy/helm/lumewarp-stack/check.sh
```
