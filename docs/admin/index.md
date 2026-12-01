# Roles

Lumewarp has five roles. Each level inherits the administration of the level below it, and
no role comes from the identity provider: installation roles are assigned in Lumewarp, and
org and team relations come from the authorization backend
([Sign-in and authorization](../operations/identity.md)). Zones separate gateway configuration and traffic without duplicating roles or teams; see [Zones](./zones.md).

Five roles; each level inherits the administration of the level below it.

| Role | Scope | Can |
| --- | --- | --- |
| `proxy_admin` | `installation_admins`, one row | Everything (upstreams, routing, gateways, config, users, orgs, installation roles). Only this account or break-glass can transfer the role, or deactivate, delete, change the email of or mint a PAT for it. |
| `admin` | `installation_admins`, any number | The same installation-level management, except demoting or removing the `proxy_admin` or touching that account; assigns and removes other admins. |
| org admin | `admin` on `org:<id>` (`org_admins`) | Creates and archives the org's teams, sets their global model grants and per-zone team limits/budgets, assigns team admins, manages members, service accounts and any key in them, reads the org's usage, request log and audit, and binds the org's guardrails. The org's own policy is read-only. |
| team admin | `admin` on `team:<id>` (`team_members.role=admin`) | Team name, member key limits, per-zone member defaults and exceptions, service accounts, any key in the team, members, team usage, request log and audit. Cannot change the team's global model grants or org-level limits. |
| member | `member` on `team:<id>` (`team_members.role=member`) | Reads the team's basic record and catalog names, creates and manages their own keys within their effective limits, sees their own usage and requests. |

## How a request is authorized

Authorization has two layers. The action matrix below stays in Lumewarp; a backend only
answers direct relation questions. Inheritance is applied by `RequestAuthz`, never by a
backend, and a team's org always comes from Postgres (never from a request payload):

```
is_installation_admin        = break-glass or a row in installation_admins
is_org_admin(org)            = is_installation_admin or admin of org:<id>
team_admin_capability(team)  = is_org_admin(team.org_id) or admin of team:<id>
team_read_capability(team)   = team_admin_capability(team) or member of team:<id>
```

## Installation admins

An *installation admin* is a break-glass session, or a user with a row in `installation_admins`
(`proxy_admin` or `admin`). The role is read from Postgres once per request, so a revocation
applies on the caller's next request. It is never asked of an authorization backend, and a PAT
carries its holder's installation role. `proxy_admin` is unique: the first verified login
matching `LUMEWARP_INITIAL_ADMIN_EMAIL` creates it while no proxy_admin exists (or break-glass
assigns one), and it can be transferred afterwards. Every installation admin can assign and remove
`admin` rows; nobody can remove or demote the `proxy_admin` through those endpoints. The
`proxy_admin` account itself is protected: only that account and break-glass may deactivate,
delete, change its email or mint a PAT for it.

Installation admins are managed on the **Users** page (Access, installation admins only): its
Role column shows `proxy_admin` or `admin`. **Make admin** gives
an active user the `admin` role; any installation admin may do it, and it is disabled for a user
who has never signed in (`has_signed_in` on the user). **Remove admin** takes the role away from
an `admin` (any installation admin, yourself included, in which case you lose installation
access); the proxy_admin row has neither. **Transfer proxy_admin** appears on `admin` rows only
for the current proxy_admin or a break-glass session, and asks for confirmation: the target
becomes proxy_admin and the previous one becomes an `admin`.

The endpoints are `GET /api/v1/installation-admins` (the rows with user email, display name and
active state), `PUT /api/v1/installation-admins/{user_id}` with `{"role":"admin"}` (idempotent;
`proxy_admin` is rejected as a normal assignment), `DELETE /api/v1/installation-admins/{user_id}`
(removes an `admin`; the proxy_admin must be transferred) and
`POST /api/v1/installation-admins/transfer` with `{"user_id": ...}` (the previous proxy_admin
becomes an `admin`). Assign and transfer require the target to have linked an IdP identity
(signed in once); an account that has never signed in gets 409 `the user must sign in once
before receiving a role`. Assign, remove and transfer are audited; the first-login
bootstrap is audited as `installation_admin.bootstrap`.

## Org admins

An *org admin* holds `admin` on one org (`org_admins` rows for the built-in backend). Its teams
are administered by inheritance: it reads every team of the org (with the whole-team policy
view), reads their members, service accounts, keys, usage, request log and audit, changes their settings,
sets their quota and assigns their team admins. It never reaches another org, and it does not
become a team *member*, yet it may own keys in those teams (`keys.owners`): a user may own keys
in a team as a direct member, an installation admin or an admin of the team's org. No row is
written for that; key creation, resume and the key reconciler combine the direct relations.

## What each role may do

The API names each permission as an action. The [control plane API](../reference/control-plane-api.md)
states the role every operation needs.

| Action | Installation admin | Org admin | Team admin | Member |
| --- | --- | --- | --- | --- |
| `ORG_MANAGE`, `ZONE_MANAGE`, `INSTALLATION_ADMIN_MANAGE`, `USER_MANAGE`, `ROUTING_MANAGE`, `ROUTING_READ`, `GATEWAY_MANAGE`, `GATEWAY_READ`, `CONFIG_READ`, `CONFIG_ROLLBACK` | yes | | | |
| `TEAM_CREATE`, `TEAM_DELETE`, `TEAM_QUOTA_SET`, `TEAM_ADMIN_ASSIGN` | yes | its org's teams | | |
| `ORG_GUARDRAILS_SET` | yes | its own org | | |
| `TEAM_SETTINGS_UPDATE`, `TEAM_MEMBERS_MANAGE`, `TEAM_ADMIN_READ`, `SERVICE_ACCOUNT_MANAGE`, `KEY_MANAGE_ANY` | yes | inherited | yes | |
| `TEAM_READ`, `KEY_CREATE_OWN`, `KEY_MANAGE_OWN` | yes | inherited | yes | yes |
| `CATALOG_READ`, `OWN_TOKENS` | yes | yes | yes | yes |

`ZONE_MANAGE` creates, edits and archives zones. `TEAM_QUOTA_SET` covers a team's global model access and allowlist; per-zone limits and budgets use the zone policy API with the applicable org/team authorization;
`TEAM_ADMIN_ASSIGN` covers adding an admin, promoting or demoting an existing member (including
the caller themself) and removing an admin. `TEAM_CREATE` takes the `org_id` from the body and
`TEAM_DELETE` archives the team named in the URL; both are org-level, checked on the org of the
target, so an org admin may use them in its own org and a team admin cannot use them at all. A
team admin keeps `TEAM_SETTINGS_UPDATE` (the team name and member key limits). Per-zone member
defaults are written through `PUT /zones/{zone}/member-defaults`; per-zone org/team/member/SA
limits and budgets use `PUT /zones/{zone}/limits`. `ORG_MANAGE` is installation-level: create, rename, policy, archive and
org admin assignment. `ORG_GUARDRAILS_SET` binds and unbinds the org's own
[guardrails](./guardrails.md); it is org-level, so an org admin may use it on its own org.

`KEY_CREATE_OWN` passes for an org admin (it has the team's read capability), and creating a
user-owned key then checks key ownership: anyone else gets `422 not a member or admin of this
team`. Inherited keys use the selected zone's team member defaults, zone key rules and team key
limits; an inherited admin has no member exception policy (add them as a member for one). `/users/me` lists in `teams` the
direct memberships plus every inherited team, with `inherited_from` (`installation` or `org`)
and `direct`; `admin_orgs` (id and name) lists the orgs the caller administers (every live org
for an installation admin), and break-glass has no user.

`GET /orgs/{id}/admins` lists the local org admin rows and every installation admin
(`inherited_from: installation`, `direct: false` without a local row; removed only at the
installation level). `GET /teams/{id}/members` lists direct members and, by inheritance, the
local admins of the team's org and every installation admin, in one user-id order; an
inherited-only row has role `admin`, `direct: false` and no membership to edit or remove. An
external backend cannot list who holds a relation, so its org admins are listed only as far as
local rows exist.

`TEAM_READ` is the team's basic record (`id`, `org_id`, `name`, timestamps and the member key
limits); a member's effective policy comes from `/users/me`, never from the team. `TeamOut` (with
the team policy) is only returned to a team admin or above; every other member gets
`TeamBasicOut`. `TEAM_ADMIN_READ` is the whole-team view: the member and service-account lists,
every key, the team's usage and its audit. A plain member gets `403` on those lists (a non-member
still gets `404`, and another org's team is a non-member), and `GET /keys/{id}` is admin-or-owner
only. `GET /teams/{id}/keys` for a plain member is forced to their own user-owned keys, ANDed
with whatever filters they sent, so asking for someone else returns nothing. Usage has the same
server-side owner predicate: a plain member sees rows of their own keys in teams they belong to,
including grouped totals, and cannot widen it with `key_id`/`user_id`/`service_account_id`.
Team-admin views and audit cover direct team admins and every inherited org team; a caller who
administers no team gets `403`, filtered or not. Audit also matches `org_id`, so an org admin
reads its org's org-level events (org policy, org admins, org budget) and the rows of its
archived teams; a team admin reads only rows attached to its teams.

`ROUTING_READ` is installation-level (upstreams, models, aliases, routers and plugins,
including their `GET`s). `CATALOG_READ` is the one routing read every authenticated caller
needs: `GET /catalog` returns only names, ids and kinds, which is what the allowlist pickers use.
