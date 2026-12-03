# Control plane plugins (Python)

Plugins run **only** in the control plane and produce declarative output that the compiler
bakes into the snapshot; they never run in the gateway request path. They are discovered
through Python entry points, so install the package into the same environment (`uv pip
install -e ./your-plugin`) and restart `serve`:

| Group | Purpose | Status |
| --- | --- | --- |
| `lumewarp.auth` | Map an external identity (OIDC, LDAP, ...) to a user's email and display name. | Called on a first SSO login; the first plugin (by entry-point name) wins. |
| `lumewarp.authz` | Answer relation questions. | Named by `LUMEWARP_AUTHZ_BACKEND`, see [Authorization](../admin/index.md), which has its own contract (no `api_version`). |

Router strategies and the three other kinds of gateway plugin are **not** Python: a gateway
loads them as WASM components from its own directories at startup, so a Python plugin cannot
decide a route. See [gateway plugins](../plugins.md) and
[router strategies](../router-strategies.md).

Every auth plugin declares `api_version = 1`; other versions are skipped with a warning, as
are plugins that fail to import. Entry points may name an instance, a class or a zero-argument
factory (classes/factories are called once at load).

```toml
# your-plugin/pyproject.toml
[project.entry-points."lumewarp.auth"]
my-idp = "my_plugin.auth:Identity"
```

Auth plugins implement `async map_identity(claims) -> IdentityMapping | None`, with
`IdentityMapping(email, display_name="")`. Anything but a mapping, or an invalid email or name,
refuses the login. The mapping says who the user is and grants nothing; the email must still be
verified by the IdP.

## Worked example: domain-restricted login

A `lumewarp.auth` package that admits only addresses in the domains listed in
`MY_AUTH_ALLOWED_DOMAINS` (comma-separated) and builds the display name from `given_name`
and `family_name`:

```toml
# pyproject.toml
[project]
name = "my-lumewarp-auth"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = []

[project.entry-points."lumewarp.auth"]
my-auth = "my_lumewarp_auth:Identity"

[dependency-groups]
dev = [
  "lumewarp-control-plane @ git+https://github.com/lumewarp/lumewarp@v<release>#subdirectory=control-plane",
  "pytest>=8",
  "pytest-asyncio>=0.24",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
```

Do not list `lumewarp-control-plane` in runtime `dependencies`: it is already installed in
the control-plane image, and listing it there can replace the image's own version.

```python
# src/my_lumewarp_auth/__init__.py
import os
from collections.abc import Mapping
from typing import Any

from lumewarp_control_plane.plugins import IdentityMapping


class Identity:
    api_version = 1

    def __init__(self) -> None:
        raw = os.environ.get("MY_AUTH_ALLOWED_DOMAINS", "")
        self.allowed_domains = {d.strip().lower() for d in raw.split(",") if d.strip()}

    async def map_identity(self, claims: Mapping[str, Any]) -> IdentityMapping | None:
        email = claims.get("email")
        if not isinstance(email, str) or "@" not in email:
            return None
        if email.rsplit("@", 1)[1].lower() not in self.allowed_domains:
            return None
        parts = [claims.get("given_name"), claims.get("family_name")]
        name = " ".join(p for p in parts if isinstance(p, str) and p)
        return IdentityMapping(email=email, display_name=name[:200])
```

### Packaging into the control-plane image

The control-plane container image keeps its Python environment at `/app/.venv`. Install the
plugin into that environment in a derived image and point your deployment (for example,
Helm's `controlPlane.image`) at it:

```dockerfile
FROM ghcr.io/lumewarp/lumewarp-control-plane:<release>
USER root
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY . /src/plugin
RUN uv pip install --python /app/.venv/bin/python /src/plugin && rm -rf /src/plugin
USER 10001:10001
```

Pass the plugin's own configuration (such as `MY_AUTH_ALLOWED_DOMAINS`) through the control
plane's environment. An auth plugin takes effect as soon as it is installed and the control
plane restarts; an authz backend is selected with `LUMEWARP_AUTHZ_BACKEND=<entry-point-name>`.

## Writing an authorization backend

An authorization backend answers one question: does this user hold this relation on this
org or team? Lumewarp applies role inheritance itself, so a backend only answers direct
relations. `LUMEWARP_AUTHZ_BACKEND` names the entry point to load;
[Sign-in and authorization](../operations/identity.md#authorization-backends) lists the
backends that ship with the control plane.

A factory entry point may take one argument, `AuthzContext(settings, session_factory, metrics)`,
or none. It may also name an async `check` function or an object with an async `check` method
directly. An unknown name with no matching entry point aborts startup.

The only required method is:

```python
from lumewarp_control_plane.authz import Decision, Relation, Resource


async def check(user_id: str, relation: Relation, resource: Resource) -> Decision: ...
```

`Relation` is `admin` (on an org or a team) or `member` (on a team). `Resource.type` is `"org"`
or `"team"` and `id` is the UUID. `member` **must mean a direct team membership**: an org admin
does not inherit it, or `_is_member`, `/users/me` and the key reconciler would be wrong. A team
`admin` must imply `member` (team admins hold keys). Return `Decision.ALLOW`, `Decision.DENY` or
`Decision.ERROR`. `ERROR` means the backend is unavailable or timed out: the admin API answers
`503 authz_unavailable` and background jobs skip the round; it is never treated as a deny, and an
error while resolving an inherited capability is a 503 too, never an empty list. The gateway
never calls the backend; it only sees compiled snapshots.

Optional members are filled in from `check` when absent:

- `async batch_check(items)` returns one `Decision` per `(user_id, relation, resource)` in
  the same order; the default runs `check` with bounded concurrency.
- `async list_objects(user_id, relation, resource_type)` returns the object ids where the user
  holds the direct relation (`"org"` or `"team"`); Lumewarp intersects the result with the
  candidates. The older team-only `async list_teams(user_id, relation)` is still accepted.
  Without either, candidates are filtered with `batch_check`. A raised exception or an `ERROR`
  decision makes the admin API answer 503.
- `async changes(cursor)` returns a `ChangeBatch` of users whose relations may have changed
  since `cursor`, so the key reconciler suspends a removed member's keys within seconds.
  Without it the reconciler relies on its periodic rescan.
- `manages_grants: bool` defaults to `False`: memberships live in the external system and the
  member write endpoints answer `409 managed_externally`. The built-in backend sets it to `True`.
- `async start()` runs once when the control plane starts, before it serves anything; an
  exception aborts startup. Use it for configuration that can be checked against the external
  system (the OpenFGA backend checks its store and model), and only log when that system is
  unreachable, so break-glass keeps working.

```toml
# pyproject.toml
[project.entry-points."lumewarp.authz"]
my-authz = "my_plugin.authz:check"
```

The backend conformance suite is importable from
`lumewarp_control_plane.authz.contract_tests`. Run it against a backend before setting
`LUMEWARP_AUTHZ_BACKEND`; it covers the implied relations, org admin as a direct relation
only, inactive and unknown users, batch ordering, `list_objects` consistency and `ERROR`
handling. The [plugin development skill](./skill.md) includes complete starter templates for
both `lumewarp.auth` and `lumewarp.authz` wired up to this suite.
