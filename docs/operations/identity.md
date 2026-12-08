# Sign-in and authorization

Three separate things decide who may do what:

- **Sign-in** is OIDC. The identity provider authenticates and nothing more.
- **Installation roles** (`proxy_admin`, `admin`) are rows in Lumewarp's database.
- **Org and team relations** come from the authorization backend: built in, OpenFGA, HTTP,
  or your own plugin.

What each role may do is in [Roles](../admin/index.md).

## Credentials

The installation uses PATs and virtual API keys as user-facing secrets, plus a fixed
environment token for each gateway zone. PAT and API key hashes are stored in Postgres.
The gateway token contract and rotation are in [Zone tokens](./gateway.md#zone-tokens);
the control plane keeps only its SHA-256 hash in memory.

| Credential | Prefix | Used by |
| --- | --- | --- |
| Personal access token (PAT) | `lwp-` | A user over the admin API/UI; created on **Personal access tokens** (account menu) in the UI or `POST /api/v1/users/me/tokens`. |
| Gateway zone token | No prefix | Authenticates gateways for one zone's config stream and usage reports. Configure it with `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` and supply the same secret to the gateway through `--gateway-token-env`; any number of gateways may share it. |
| Virtual API key | `lw-` | Clients calling one zone's gateway; owned by a team member or a service account of a team; the key is bound to one zone and the gateway only receives its hash in the snapshot. |
| OIDC session | cookie | A user logged in through [SSO](#sso-login-oidc). |
| Emergency session | cookie | The [break-glass](#emergency-access-break-glass) login: an installation admin that is not a user. |

The bearer scheme accepts PATs only. Nothing else authenticates to the admin API. No
credential is stored in plaintext: the OIDC nonce and PKCE verifier live only in the
encrypted login cookie, and an upstream stores only its `api_key_ref` name, a sealed key,
or a WASM auth plugin's non-secret settings. Every response that carries a one-time secret,
such as a new or rotated key or a new PAT, is sent with `Cache-Control: no-store`.

Installation admins live in Postgres (`installation_admins`). The first login whose email
matches `LUMEWARP_INITIAL_ADMIN_EMAIL` becomes the `proxy_admin`; the email must also pass the
`email_verified` check below unless `LUMEWARP_OIDC_REQUIRE_EMAIL_VERIFIED=false`. Break-glass
can create the first one when the setting is empty, and is the recovery path afterwards. Any
installation admin can then assign more admins. A user must have signed in through OIDC at
least once before receiving an installation role: otherwise the identity-link protection would
leave a privileged account unable to log in. Assign and transfer return 409 for an account with
no linked identity; let the person sign in once first. The Admin UI manages these rows on the
Users page (its Role column and row actions). An installation admin can issue a PAT for an
active user with `POST /api/v1/users/{user_id}/tokens` using `{"name":"initial access"}`
(optional `expires_at`). The secret is returned only on creation; issuance is audited with the
actor and target user, never the secret. Team admins cannot use this endpoint.

## SSO login (OIDC)

The admin UI can sign in through any OIDC provider (Keycloak in dev). The control plane
runs the authorization code flow with PKCE itself (Authlib) and issues a server-side
session cookie. The IdP authenticates only: installation roles live in Postgres and team roles
never come from the IdP.

![The sign-in page](/screenshots/login.png)

Every setting is listed in [Control plane settings](./control-plane.md#sso-oidc). The
minimum for a working login is:

```sh
LUMEWARP_OIDC_ISSUER=https://idp.example.com/realms/main
LUMEWARP_OIDC_CLIENT_ID=lumewarp
LUMEWARP_OIDC_CLIENT_SECRET=...           # omit for a public PKCE client
LUMEWARP_SECRET_KEY=...                   # 32+ characters; required with an issuer
LUMEWARP_PUBLIC_URL=https://lumewarp.example.com
```

With the Helm chart, put the key in `controlPlane.oidc.secretKey.secretName` (and `.key`),
not in `extraEnv`: the chart refuses to render an `issuer` without it because the control
plane will not start. The chart values are in [Deploy with
Helm](./helm.md#sso-and-authorization-backend).

- Users are identified by the token's `iss` + `sub`. On a first login whose email passes the
  `email_verified` check (on by default), the identity links to an existing account with that
  email that has no identity from this issuer yet; otherwise a new user is created (JIT, same
  check). An account holding an installation role is never linked by email: a login
  with a new IdP identity for such an account is refused. Emails match without regard to
  letter case.
- On every login an empty display name is filled from the IdP (`name`, then
  `preferred_username`, or the auth plugin's mapping); a name an administrator set is kept.
  When the email claim passes the same check and differs from the stored email only in
  letter case, the stored email takes the IdP's spelling.
- With `LUMEWARP_OIDC_REQUIRE_EMAIL_VERIFIED=false` the `email_verified` claim is not checked
  at all: the email alone links an existing account, creates a JIT user and bootstraps the
  initial admin, and startup logs a warning. **Anyone who controls an email address at the IdP
  can take over the matching Lumewarp account**, so use it only with an IdP that does not let
  users set unverified emails.
- No IdP claim grants any Lumewarp role: groups and roles claims are ignored. Installation
  roles are read from Postgres on every request; org and team relations come from the
  authorization backend, which only ever answers direct relations (`RequestAuthz` applies
  the org -> team inheritance).
- Inactive users cannot log in, and their existing sessions stop working immediately.
- The one-time login state is the encrypted cookie `lumewarp_oidc_state` (HttpOnly,
  `SameSite=Lax`, `Secure` per `LUMEWARP_SESSION_COOKIE_SECURE`, path
  `/api/v1/session/oidc`). It carries the state, the OIDC nonce and the PKCE code verifier,
  sealed with AES-256-GCM under a key derived from `LUMEWARP_SECRET_KEY`. The database row
  keeps only the sha256 of the state, return path, redirect URI and expiry, and is deleted on
  first use: a replayed callback, a tampered cookie, a cookie sealed with another key and a
  state from another login all fail as `invalid_state`.
- The cookie `lumewarp_session` is httpOnly and `SameSite=Lax`. Cookie-authenticated
  writes need the `X-Lumewarp-CSRF` header with the `csrf_token` from
  `GET /api/v1/session`. Bearer callers (PATs) never need it; if both a
  bearer and a cookie are sent, the bearer wins.
- `POST /api/v1/session/logout` ends the Lumewarp session (not the IdP session).
- IdP and authorization backend are kept in sync by the deployer: disabling a person in
  the IdP stops new logins, while revoking their team grants (OpenFGA) or removing them
  (built-in) is what suspends their keys.

## Emergency access (break-glass)

For when the IdP or the IAM is down, or before either exists. `POST /api/v1/session/break-glass`
with `{"password": ...}` (the UI's emergency login) sets the same `lumewarp_session` cookie as
OIDC, and writes need the same CSRF header:

- The session is an installation admin with no user behind it: it passes every check without
  asking the authorization backend, so it works while the backend is down. It has no PATs and
  belongs to no team.
- Break-glass can create the first proxy_admin or assign admins, but the target must have signed
  in through OIDC once first (409 otherwise); a newly created account has no linked identity for
  the role.
- It ends at its TTL, on logout, and at once when the configured credential changes.
- Failed attempts are delayed and limited per client address (429 `rate_limited`). The endpoint
  answers 404 when no credential is configured or the address is outside
  `LUMEWARP_BREAK_GLASS_ALLOWED_CIDRS`.
- Attempts are audited as `session.break_glass.login` with actor type `break_glass` (a burst of
  rate-limited ones as one summary row), and counted in `lumewarp_cp_break_glass_logins_total`.

Production uses the hash: `lumewarp-control-plane hash-password` reads the password from stdin
or a prompt and prints it for `LUMEWARP_BREAK_GLASS_PASSWORD_HASH`.

### Password, proxies and limits

Use `lumewarp-control-plane hash-password` to generate an argon2id hash, then set
`LUMEWARP_BREAK_GLASS_PASSWORD_HASH`. Invalid or non-argon2id hashes prevent startup.
Plaintext `LUMEWARP_BREAK_GLASS_PASSWORD` is accepted only with `LUMEWARP_DEV_MODE=true`.
Emergency sessions expire after 3600 seconds by default; the configurable
`LUMEWARP_BREAK_GLASS_SESSION_TTL_SECONDS` is capped at 14400 seconds. Disabling or
changing the configured credential invalidates existing emergency sessions.

`LUMEWARP_TRUSTED_PROXIES` is a comma-separated list of proxy CIDRs, empty by default.
For example, `LUMEWARP_TRUSTED_PROXIES=10.20.0.0/24,2001:db8:1234::/64` trusts only
those socket peers to supply `X-Forwarded-For`. The control plane walks the chain
from right to left and stops at the first untrusted address. Configure only actual
proxy networks, and have the edge proxy overwrite or append the real client address.
Untrusted peers and malformed forwarding chains cannot select a forwarded identity.
The CLI disables Uvicorn's own proxy-header rewriting so this policy sees the socket
peer; alternate ASGI models must also disable middleware that rewrites the client address.

`LUMEWARP_BREAK_GLASS_ALLOWED_CIDRS` optionally restricts the resolved client addresses
allowed to attempt emergency login, using the same comma-separated CIDR syntax.
Other addresses receive 404. This restriction bypasses neither password verification
nor per-client limiting. Keep proxy trust separate from allowed client networks.

The per-client limiter tracks at most 4096 addresses and allows five verification
attempts per 60-second window. A successful verification clears that client's attempts.
Global pressure adds at most one second of asynchronous delay, never a global deny:
one attacking identity cannot lock out another identity's correct password.
Every verified success/failure is audited; rate-limited attempts increment metrics and
produce at most one summary audit row per 60 seconds per CP process.

## Authorization backends

`LUMEWARP_AUTHZ_BACKEND` selects the backend: `builtin` (the default), `openfga`, `http`, or
any other value naming a `lumewarp.authz` entry point. Every backend, the three built-ins
included, loads through that one entry point (they are registered in this project's
`pyproject.toml`), so there is no special case in `load_authorizer`. Every backend answers
direct relations only; installation roles are Lumewarp's own Postgres data and are never sent
to a backend. `builtin` answers `admin` on orgs from `org_admins` and `admin`/`member` on teams
from `team_members`.

Two external backends ship with the control plane:

- `openfga`: see [OpenFGA](#openfga) below.
- `http`: `LUMEWARP_AUTHZ_HTTP_URL` (+ optional `LUMEWARP_AUTHZ_HTTP_TOKEN`).
  `check` becomes `POST {"user_id", "relation", "resource": {"type", "id"}}` answered by
  `{"decision": "allow" | "deny"}`, with `type` `"org"` or `"team"`; anything else (non-2xx,
  timeout, bad body) is `ERROR`. Two optional endpoints make it faster, each used only when its
  variable is set:
  - `LUMEWARP_AUTHZ_HTTP_LIST_URL`: `POST {"user_id", "relation": "admin" | "member",
    "resource_type": "org" | "team"}` answered by `{"ids": ["<id>", ...]}`, the objects where the
    user holds the direct relation (no org-to-team inheritance; a team admin is also a member).
    Without it Lumewarp asks one `check` per candidate.
  - `LUMEWARP_AUTHZ_HTTP_CHANGES_URL`: `POST {"cursor": <string or null>}` answered by
    `{"user_ids": ["<uuid>", ...], "cursor": "<non-empty string>", "reset": false}`, the users
    whose relations may have changed since `cursor`. A null cursor (the first call) asks for the
    current position, and Lumewarp rescans everything whatever the answer; `reset: true` asks for a rescan when the cursor is unknown or
    expired. With it the key reconciler suspends the keys of a removed member on the next
    poll; without it only the full rescan notices.

  Both endpoints use the same bearer token and timeout as `check`. A non-2xx status, a timeout or
  an invalid body is an error, answered with 503, never an empty list or a deny.

Every backend call is bounded by `LUMEWARP_AUTHZ_TIMEOUT_SECONDS`; a timeout is `ERROR`.

### OpenFGA

Three settings are enough:

```sh
LUMEWARP_AUTHZ_BACKEND=openfga
LUMEWARP_OPENFGA_URL=http://openfga:8080
LUMEWARP_OPENFGA_STORE=lumewarp          # the store's name
lumewarp-control-plane openfga init      # once: creates the store and writes the model
```

`openfga init` creates the store when no store has that name and writes Lumewarp's model when
the store has none; it never replaces an existing model, so it is safe to run on every
deploy (the [Helm chart](./helm.md#sso-and-authorization-backend) can run it as an init
container). `openfga check` runs the same checks without writing.

All settings, including the store name or id, the optional model pin and API token, and
the rename maps, are in the [Control plane
settings](./control-plane.md#authorization-org-and-team-relations).

At startup the control plane resolves the store and checks that the model (the pinned one,
or the latest) has the `user` type and every type and relation Lumewarp asks about, under the
mapped names. A store that does not exist, a model that lacks a name, or a request OpenFGA
refuses (4xx, such as a wrong token) stops the control plane with a message naming the
problem. An unreachable OpenFGA (or a 5xx) only logs a warning: startup continues, the store
name is resolved on first use and admin calls answer 503 until then, while break-glass keeps
working.

Users are `user:<lumewarp user uuid>`. The model, `deploy/openfga/model.fga`, has `org` with
`admin` and `team` with `admin`/`member`, where `admin` implies `member` and there is no
org -> team relation. The backend implements `batch_check`, `list_objects` (ListObjects) and
`changes` (ReadChanges).

An existing store may name things differently; map Lumewarp's names to the store's:

- `LUMEWARP_OPENFGA_OBJECT_TYPES='{"team": "llm_team", "org": "llm_org"}'` renames types;
- `LUMEWARP_OPENFGA_RELATIONS='{"team.admin": "owner"}'` renames relations.

Every request path and `openfga init` use the same mapping (init writes the model under the
mapped names into an empty store). `deploy/openfga/model-renamed.fga` is the same model under
`llm_org`/`llm_team` with `owner` as the team admin relation. `changes()` maps every changed
tuple back to Lumewarp users; a change it cannot map to users (a userset or wildcard subject)
asks the reconciler for a full rescan instead of being dropped. In a store shared with other
applications, a change to any other object type (or to a relation Lumewarp does not map) makes
the reconciler check that user, or rescan everything when no user can be named: expect extra
checks in a busy store. `scripts/dev-idp.sh up` starts a local OpenFGA, runs `openfga init`
and prints these variables.

Check and BatchCheck always request `HIGHER_CONSISTENCY`, including
checks made by the key reconciler, so suspension decisions do not use cached
permission results.

The contract a backend implements, and how to write one, is in
[Control plane plugins](../extending/python-plugins.md).

## Key reconciler

A user-owned key stays active only while its owner is a `member` of the key's team. The
`key_reconciler` background loop enforces this for external backends (the built-in
backend already suspends keys in the same transaction that removes the member):

- With `changes()` (OpenFGA) it polls on `LUMEWARP_KEY_RECONCILE_POLL_SECONDS` and
  rechecks only the users that changed, so a removed member's keys are rejected by the
  gateway within a few seconds.
- On `LUMEWARP_KEY_RECONCILE_FULL_SECONDS`, and whenever the change cursor is reset, it
  rechecks every active user-owned key (in slices).
- Ownership is checked as in `keys.owners` (direct member, installation admin, admin of the
  team's org). When every source answers an explicit `DENY`, the owner's keys in that team
  are suspended with
  `suspended_reason=owner_removed`, audited with the system actor `key_reconciler`, and
  publishes a new snapshot. `ERROR` or a timeout never suspends anything.
- Restoring membership or an admin role does not resume keys automatically; the owner or a team admin
  resumes them. Service-account keys are never touched: rotate them when people leave.
- `LUMEWARP_KEY_RECONCILE_ENABLED=false` turns the loop off. The three intervals are in
  [Control plane settings](./control-plane.md#key-reconciler).
