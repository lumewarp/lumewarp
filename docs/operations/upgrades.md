# Upgrades and limits

## Upgrade runbook

1. **Read the release notes and back up the database.** Take a restorable backup before
   anything else; there is no schema downgrade. With PostgreSQL:

   ```sh
   # LUMEWARP_DATABASE_URL is a SQLAlchemy URL; use the same host, user and database
   # with the libpq scheme here.
   PGURL=postgresql://lumewarp:secret@postgres.example:5432/lumewarp
   pg_dump --format=custom --no-owner --file=lumewarp-before-<version>.dump "$PGURL"
   # verify on a scratch database:
   createdb lumewarp-restore-check
   pg_restore --no-owner --dbname=lumewarp-restore-check lumewarp-before-<version>.dump
   ```

2. **Prepare the artifacts.** From a checkout, run `git submodule update --init` so
   `gateway/plugins` matches the release, and build the plugins image if you do not use the
   published `ghcr.io/lumewarp/lumewarp-plugins:<version>`. The chart's init container copies
   that image into each gateway pod on rollout; a plugin on a volume needs its files updated
   and the gateway pods restarted.

3. **Upgrade the database and the control plane.**
   - Helm: `helm upgrade lumewarp "$CHART" --version "$VERSION" -n lumewarp --reuse-values`.
     The `pre-upgrade` migration Job runs before the new control-plane pod.
   - Docker Compose: set `LUMEWARP_VERSION` in `.env` and run `docker compose up -d`; the
     `migrate` service completes before the control plane starts.
   - Plain manifests: delete the old migration Jobs (`kubectl -n lumewarp delete job
     lumewarp-migrate-1 lumewarp-openfga-migrate --ignore-not-found`) and apply the new
     release file or directory.
   - From source: `lumewarp-control-plane migrate`, then restart `serve`.

4. **Roll out the gateways.** A rolling update replaces the pods; each new pod boots from
   its state volume and reconnects. Finish the rollout before publishing config that uses a
   new capability, because an old pod NACKs `UNSUPPORTED_FEATURE` on versions it cannot
   apply.

5. **Verify.** Check `/readyz` on both components, that `lumewarp_config_version` matches
   `lumewarp_cp_config_version`, that the Gateways page shows no new NACK, and that a test
   request produces a usage row. For a large migration, watch the migration Job and the
   control-plane log before sending traffic.

6. **Roll back by restoring the backup.** `helm rollback` restores Kubernetes objects, not
   the schema. To go back to the previous release, restore the database backup, deploy the
   previous images/chart, and let the gateways resync: a cached snapshot that is ahead of the
   restored database is not used as a delta base and is replaced by the current full version.

## Database schema

v0.3.0 rebuilt the database baseline for zones. A v0.2.x database is not upgraded to it:
install v0.3.0 on a new database (`lumewarp-control-plane migrate` on an empty one) and
enter orgs, teams, models and keys again; rows are not carried over. Keep a backup of the
v0.2.x database if you may need to go back to that release.

From v0.3.0 on, `migrate` upgrades the database in place: every schema change is a new
Alembic revision that keeps existing rows. Downgrades are not supported: restore a database
backup to roll back.

## Migrations that need care

- **`20261128_0005` (partitioned usage).** This revision rebuilds `usage_events` as a table
  partitioned by day and builds the hourly rollup `usage_rollup` from the existing rows. It
  copies the whole table in **one transaction**: plan a maintenance window (the table is locked while it is rebuilt, so run the
  migration while the old control plane is stopped), expect it to take as long as copying and indexing the table, and have roughly **twice the table's size** free in the
  database (the old table is dropped only at the end). Take a database backup first; a failure
  rolls everything back, but there is no downgrade. An empty or small table takes seconds. The
  Helm chart runs it as the pre-upgrade migration Job (`controlPlane.migrate`) and Compose as
  the `migrate` service, so give either a long enough timeout. Gateways keep serving and spool
  their usage while the control plane is down, and deliver it afterwards.
- **`20261128_0006` (gateway warnings).** Adds two columns to `gateway_sessions`
  (`config_warnings`, `visible_env`) with defaults; it keeps every row and is quick.
- **`20261129_0007` (no concurrency limit).** Drops the `max_parallel` columns (with
  their positive-value CHECKs) from `zone_limits`, `zone_member_defaults` and
  `api_keys`; the stored values are lost. A limit row left with no values is deleted
  (`zone_limits` with no rpm, tpm or budget; `zone_member_defaults` with neither rpm nor
  tpm), as the API already did for an all-null write; every other row keeps its values.
  There is no downgrade. The old control plane still reads these columns, so stop it (or
  scale it to 0) before migrating; otherwise it answers with errors and its compiler fails
  until the new version replaces it, while gateways keep serving from their snapshots and
  spool usage. A standalone gateway YAML that sets
  `max_parallel_requests` no longer parses, and the gateway refuses to start; delete the
  key. The control-plane API still accepts `max_parallel` in request bodies as a
  deprecated, ignored field, so a script that sends it keeps working but silently loses
  the limit. Old and new gateways can share the shared-limits Redis during a rolling
  upgrade: the rpm/tpm keys and value formats are unchanged, and a new gateway simply
  stops writing the removed in-flight hash.
- **`20261203_0010` (session headers).** Drops `routers.session_affinity_header`; the
  routers and their `session_affinity` switch are kept. The gateway reads
  `x-lumewarp-session-id` and any `x-session-id` or `x-<name>-session-id` header instead
  ([session affinity](../admin/routers.md#session-affinity)); `x-lumewarp-id` is no longer
  read, and a stored header of another shape (such as `x-conversation-id`) stops working, so
  clients send one of the session headers. Upgrade the gateways before the control plane: an
  older gateway that receives a snapshot without the header reads only `x-lumewarp-id` and
  the body `session_id`. The old control plane still reads the column,
  so stop it (or scale it to 0) before migrating; otherwise it answers with errors until the
  new version replaces it. A standalone gateway YAML with `session_affinity_header` still
  loads: the key is ignored with a startup warning.

## After upgrading

Set `LUMEWARP_USAGE_RETENTION_DAYS` if usage history should be bounded
(default keeps everything, as before); give the gateways a persistent state directory so the
[usage spool](./gateway.md#usage-spool) survives pod replacement; and roll the gateways out before relying on
the budget guard, the credential degradation and the stream idle timeout, which are
gateway behaviours (older gateways ignore the new snapshot fields and keep working). Percentile
columns on the Usage page are approximate from this release on
([how usage is stored](../admin/usage-and-audit.md#how-usage-is-stored)).

## Operational limits

- **Control plane replicas must stay at 1.** One process runs the compiler loop and rollover
  scheduler for the whole installation; it iterates the live zones.
- **Many gateway processes, one token per zone.** A gateway is one process: each
  `gateway.replicaCount` (or autoscaled pod) uses a token for one zone, and the control plane assigns it
  a new gateway id on every connection. The Gateways page is viewed one zone at a time. Rate limits are
  counted per gateway unless the gateways share a Redis (`valkey.enabled`, or
  `gateway.sharedLimits.redis.existingSecret`).
- **Config versions and quarantine are per zone.** An `INVALID_CONFIG` NACK quarantines the
  version for every gateway of that zone, including gateways that connect later; a newer
  version supersedes it. `UNSUPPORTED_FEATURE` affects only the gateway that lacks the
  capability. Finish a gateway rollout before publishing features that the old build lacks.
- **Rollback is installation-wide.** Selecting a version in one zone restores the catalog
  captured by that version and recompiles every live zone from its own deployments and
  zone-bound resources. Current keys, grants and policies remain in effect.
- **Gateway state volume.** It holds the snapshot, the usage spool and the budget ledger. With the default `emptyDir`, a new pod has no cache and returns
  503 on `/readyz` and `/v1/*` until the first full snapshot arrives. With
  `gateway.persistence.enabled` the gateway is a StatefulSet with one `ReadWriteOnce` claim
  per pod, so a restarted pod serves from its cached snapshot; `size`, `storageClass` and
  `annotations` of that claim template cannot change once the StatefulSet exists (see
  [Deploy with Helm](./helm.md#state-volume)). The chart runs the gateway as UID/GID 65532
  with `fsGroup: 65532`, so mounted state directories are writable.
- **gRPC is plaintext by default.** Set `controlPlane.grpcTls.enabled` to terminate TLS on
  the control-plane listener, but note that the gateway verifies with the WebPKI root store
  only; a private CA must be added to the gateway image. Inside a trusted cluster, plaintext
  plus NetworkPolicy is the simple option.
- **Keep gRPC keepalive pings intact.** The gateway pings the config stream every 30 s. If
  an L7 proxy or mesh sidecar sits between gateway and control plane, allow pings without
  data at least every 10 s, or it will reset the stream with `too_many_pings` (see
  [config protocol](../config-protocol.md)).
- **Budgets are close, not exact.** The gateway enforces the remaining budget from its snapshot
  plus its own spend, even without the control plane, and may refuse a key slightly early;
  without shared limits Redis, N gateways can together overshoot by about N times the
  remainder. In-flight streams are not cut. Usage events are spooled to the gateway's state
  directory and are dropped only when the spool or the queue is full, or in the last ~100 ms
  before a crash.
- **A plugin change is a restart.** The gateway reads plugin directories once at startup;
  replacing a component needs a new pod (`kubectl rollout restart`). Sessions and A2A task
  ids survive the restart because they are sealed under `gateway.idKey`, not held in memory.
