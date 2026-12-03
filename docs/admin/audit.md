# Audit

The audit log records administrative changes only. A model request, including one sent from
the Playground, is not an audit entry; it appears in [Requests](./requests.md) instead. Every
management mutation writes an audit row in the same transaction as the change it describes.

![The audit log](/screenshots/audit.png)

## Reading the log

The page is under **Audit log** in the Admin UI (Activity). Its filters are:

| Filter | |
| --- | --- |
| **From**, **To** | Date pickers; **From** is inclusive and empty has no start, **To** is inclusive and empty ends now. |
| **Org** | Only shown when the installation has more than one org. |
| **Team** | The teams the caller administers; a team the caller only belongs to is not offered. |
| **Via** | How the caller authenticated: session, PAT or MCP. |
| **Action** | The exact action name, for example `key.create` or `zone.update`. |

Rows are newest first. Columns are **When**, **Team**, **Org** (multi-org installations
only), **Actor**, **Via**, **Action**, **Resource** and **Details**. A key resource is shown
as the same key pill as elsewhere; the other resource types keep their type and a short id.

Reads are installation-wide for installation admins; team admins see rows of the teams they
administer and org admins additionally see their org-level events and rows for archived
teams. A plain member has no audit view (`403`). Audit is not filtered by the header zone:
some events change global identity, grants or catalog definitions, and zone-specific events
name their zone in the event details.

## The API

`GET /api/v1/audit` (`listAudit`) returns `Page[AuditOut]` newest first. It takes `team_id`,
`org_id`, `actor_id`, `via` (`session`, `pat` or `mcp`), `action`, `resource_type`,
`resource_id`, `from`, `to`, `limit` and `cursor`. A `team_id` or `org_id` the caller cannot
read answers 404, as elsewhere in the API.

Each row carries `via`, how the caller authenticated: `session` for a browser session
(break-glass included), `pat` for a personal access token and `mcp` for a tool call through
the control plane's [MCP server](../self-service/mcp-client.md). It is null for gateway and
system events. Entries with `resource_type: "key"` carry `key`, the shared key reference
(`id`, `name`, `display_prefix`, team and org names, owner, lifecycle), so a revoked key still shows what it was; `key` is null when the key row is
gone.

## What details are stored

`details` is an allowlist per action: only fields classified for that action are stored, and
anything else is dropped rather than redacted. Nested objects such as `changes`, `settings`
and `traffic_split` have their own field lists, and free-form strategy params are never
recorded. A failed compile's failure column keeps only the exception class name.
