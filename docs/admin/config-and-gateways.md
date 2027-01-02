# Config versions and gateways

Each live zone has its own immutable config versions and gateway sessions. The Admin UI
header selects the zone shown by the Config and Gateways pages. The compiler reads a zone's
upstreams, deployments, MCP servers, A2A agents, keys and limits and publishes a snapshot
only to gateways authenticated for that zone.

## Publishing

- A zone-bound change (for example an upstream, deployment, key or zone limit) queues a
  recompile for that zone. A hierarchy-wide change (such as an org, team, member, catalog
  name or grant) queues one for every live zone.
- One compiler task iterates live zones. Each zone is compiled and published under its own
  advisory lock and transaction, using that zone's outbox and source revision; work in one
  zone does not hold another zone's compile lock.
- Gateways get a full snapshot, then deltas; each update is applied, validated, persisted
  and swapped by the gateway before it ACKs. NACK `BASE_MISMATCH` triggers a full,
  `INVALID_CONFIG` quarantines the version for every gateway in that zone, and
  `UNSUPPORTED_FEATURE` makes only the gateway that lacks the capability skip it.

<Figure name="config-publish" caption="A change compiles per zone, is pushed over each gateway's stream, and is applied only after the gateway validates and persists it. INVALID_CONFIG withholds a version for the whole zone; UNSUPPORTED_FEATURE skips it for one gateway." />

## Rollback

Rollback is installation-wide, even though the version you choose belongs to one zone. It
restores the catalog state captured by that version, then compiles and publishes a new
version in every live zone from that zone's own upstreams, deployments, MCP servers and A2A
agents. A model deployed in only one zone remains absent from the others. Keys, grants,
budgets and policies come from current source state, so a revoked key is not restored.
Reviewed MCP definition states are not rolled back. Restored routers, MCP servers and A2A
agents go through plugin checks; an upstream's auth plugin is restored as stored, so a
gateway lacking it NACKs the version.

Rollback is audited and needs `CONFIG_ROLLBACK`. The Config versions page lists the zone's
versions with their kind (including the version a rollback restored), creation time, key
count, size, digest and current badge; the rollback control is on each retained version.

![Config versions](/screenshots/config-versions.png)

## Gateways and zone tokens

A gateway process serves one zone. After accepting each config stream, the control plane
sends a `Welcome` with that stream's gateway id (`<hostname>-<8 hex>`); the hostname comes
from `Hello.hostname` and is sanitized by the control plane. Every stream gets a new id and
row, including a reconnect. Disconnected rows remain visible for 24 hours before automatic
deletion. Usage sent before a stream has welcomed the gateway has no gateway attribution.

Each zone's fixed gateway token is configured on the control plane and supplied to its
gateways; any number of gateways may share it, and rotation has no grace. The variable
format, the gateway flags and what a gateway needs to connect are in
[Zone tokens](../operations/gateway.md#zone-tokens).

![Gateways](/screenshots/gateways.png)

### The Gateways table

A warning above the table appears only when there is something to fix:

- no gateway is connected to this zone (`No gateway is connected to zone <name>.`);
  disconnected rows are history and raise no per-gateway warning;
- connected gateways in this zone run different build versions;
- connected gateways disagree on shared limits, each named with its namespace or "per gateway";
- a connected gateway has an outstanding NACK, with its code and reason;
- this zone has a quarantined config version. The warning and `quarantined vN` badge appear
  only while that version is still the newest; a newer version supersedes them.

Only an `INVALID_CONFIG` NACK quarantines a version. `UNSUPPORTED_FEATURE` stays on the
NACKing gateway's row and does not withhold the version from other gateways in the zone.

| Column | What it shows |
| --- | --- |
| Gateway | The id assigned in `Welcome`, plain text. |
| State | Connected or Disconnected; disconnected rows are dimmed. |
| Version | The build version the gateway reported in its latest `Hello`. |
| Config | The ACKed version plus at most one badge: quarantined > NACK > pending > behind. A fresh gateway with no verified snapshot reads "—". |
| Warnings | A count badge when the gateway accepted the version it serves with warnings, such as an upstream or MCP/A2A target whose credential it lacks; the tooltip lists each as kind, name and reason. A warning does not stop the version from being applied ([behaviour](../operations/gateway.md#a-missing-credential-degrades-one-upstream)). |
| Rate limits | "Per gateway", or "Shared (namespace)" when it shares counters through Redis ("Shared" alone when it reports no namespace). |
| Last seen | Its latest status write. |
| Peer | The network peer of its config stream. |

A disconnected row can be deleted with `DELETE /api/v1/gateways/{zone}/{gateway_id}`.
Deleting a connected row returns 409; disconnect it first. Deletion also removes its
plugin reports and is audited. The normal 24-hour cleanup still applies.
