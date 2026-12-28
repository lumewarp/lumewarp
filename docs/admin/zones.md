# Zones

A zone is one configuration boundary inside a Lumewarp installation. It is orthogonal to
identity and tenancy: orgs, teams, users, roles and grants are shared across zones, while
runtime resources and traffic are kept in a zone.

<Figure name="zones" caption="One control plane holds orgs, teams, users, grants and model definitions and pushes each zone its own configuration. Each zone's gateways serve that zone's keys and upstreams; upstreams are defined per zone, so a dev zone may also point one at the production vLLM." />

![The zone switcher](/screenshots/zone-switcher.png)

## What belongs to a zone

Each zone has its own:

- upstreams and model deployments;
- MCP servers and A2A agents;
- gateway processes, gateway tokens and config versions;
- API keys, effective rate limits, budgets, usage totals and request records.

Model, alias and router definitions—and their names and grants—are installation-wide. A
model can be deployed in one zone, several zones or none. A router or alias is also defined
once; the compiler includes it in a zone only when its targets can be served there. Orgs,
teams, users, memberships and roles are likewise global, so the same team can have different
limits and budgets in different zones without duplicating its membership.

## Switch zones

The zone switcher is at the left of the Admin UI header. It changes the zone shown on
zone-aware pages; the colour dot next to the zone's name tells zones apart. The choice is
remembered per tab; a new tab starts with the last selected zone. Global pages such as Users
and model definitions do not become zone-specific when you switch.

The switcher menu gives installation admins **Manage zones**. The Zones page is not a
sidebar item.

## Declare and configure a zone

The control plane creates the default zone named by `LUMEWARP_ZONE` at startup. It also
creates a zone for each `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` environment variable, where
`<ID>` is the zone ID upper-cased with `-` replaced by `_`. Each token must be at least 32
characters. The control plane reads the values at startup and keeps only their SHA-256
hashes in memory. There is no zone-creation UI or API; adding a zone means configuring its
environment token and restarting the control plane. Removing the variable does not delete
the zone: its keys, deployments and usage stay and it keeps compiling, but no gateway can
fetch its config until the variable returns. A zone without a token is shown on the Zones
page as not configured for gateway access.

Only installation admins can edit or archive zones. Any signed-in user can see the live
zones in the switcher. A new zone starts empty: create its upstreams, add deployments for
the models it should serve, register any MCP servers or A2A agents, and connect gateways
using its token.

A zone has an immutable lowercase ID (the slug gateways pass as `--zone` and the API uses),
a name shown in the Admin UI, which can be changed, and a colour. Its settings also define
key rules: the minimum creator role, the maximum key lifetime, whether expiry is required,
the maximum number of user keys per member, whether user keys are allowed, whether
service-account keys are allowed, and whether the Playground is allowed. Empty maximums
leave that zone without an additional cap; a team's own key limits still apply. Changing a
rule does not silently revoke existing keys; keys that fail a tightened rule are reported as
rule violations. How the rules apply to creation, rotation, resume and the key pages is in
[Key rules and lifetime](./keys-and-limits.md#key-rules-and-lifetime).

A zone's Playground gateway URL is configured separately for each zone. The control plane,
not the browser, sends Playground requests for that zone's keys to this URL; the zone must
also allow Playground use. An empty URL makes the Playground unavailable for that zone.
The URL must be reachable from the control plane, for example an ingress, an internal load
balancer or a service DNS name. When the control plane and a zone are on different
networks, each zone needs an entry point the control plane can reach. If the control plane
cannot reach the URL, the Playground answers 502 `playground_gateway_unreachable`. It is
separate from the **Public gateway URL** that clients use.

A zone's **Public gateway URL** is the gateway base URL users call for that zone. Home's
**Connect** snippets use it for the OpenAI, Anthropic, gateway MCP and A2A endpoints; the
control-plane MCP tab uses the control plane's own origin. It is not sent to the gateways.
Set it on the Zones page. Like the Playground gateway URL it must be `http` or `https`, with
no user information and no query; empty clears it and Home shows a placeholder and a note.
The API field is `gateway_public_url`, on a zone and in each `by_zone` entry of
`GET /api/v1/users/me`.

![The Zones page](/screenshots/zones.png)

## Archive a zone

Archiving is available from **Manage zones**. It is refused for the default zone, while any
gateway is connected, or while any key in the zone is not revoked. Disconnect the gateways
and revoke the remaining keys before trying again. The compiler stops publishing
configurations for an archived zone, and handshakes for it fail with `FAILED_PRECONDITION`
even if its environment token remains configured. The Zones page shows when an archived
zone still has a token configured. Startup does not un-archive a zone and logs a warning
when an environment token names an archived zone. The zone is retained as archived history
and cannot be edited or used as a live zone.

## Connect a gateway to a zone

A gateway serves the zone selected by `--zone`, and authenticates with that zone's fixed
gateway token. The token is configured on the control plane as
`LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` and the same secret is given to every gateway of the
zone; rotation has no grace and needs a restart of both sides. The full contract, the
gateway flags and the token format are in [Zone tokens](../operations/gateway.md#zone-tokens).

The gateway then appears on the **Gateways** page of that zone. The cached snapshot in
`--state-dir` names its zone, so moving a gateway to another zone needs a new state
directory.

## Keys and gateway access

The fixed gateway token authenticates exactly one zone. Any number of gateway processes may
share it, but each process serves only that zone. A client API key also belongs to exactly
one zone; its zone cannot be changed by rotation. A key sent to a gateway for another zone
is not present in that gateway's snapshot and will not authenticate. The key's zone selects
its catalog deployments, rate limit, budget and usage accounting.

There is no zone component in client request paths. Configure the client with the gateway
URL for the zone and the key created in that zone. The `/v1/models` response is the names
available to that key in that gateway's zone.

## Rollback

Config versions are listed per zone, but rollback is installation-wide: choosing a version
restores the catalog state it captured and publishes a new configuration for every live
zone. Keys, grants and policies are not rolled back. See [Rollback](./config-and-gateways.md#rollback).
