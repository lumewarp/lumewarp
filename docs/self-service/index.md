# Home

Home is where you land after signing in, whatever your role, and the page you return to for
your own keys and access. Anyone who can sign in to the Admin UI can manage their own API keys
in the teams they belong to. A new user starts with no team: a team admin has to add you first.
Keys belong to one zone; use the header switcher to choose the zone before creating one. See
[Zones](../admin/zones.md) for how zones relate to teams and gateway URLs.

<Figure name="key-lifecycle" caption="A key is created once with its secret shown a single time, then rotates with an optional grace for the old secret. Suspending is reversible; revoking is permanent. Expiry refuses requests while the key's lifecycle stays active; a budget is enforced separately." />

In the selected zone, Home holds, from top to bottom: **Keys**, **Connect** and **Teams**.
Your own usage is on the [Usage](../admin/usage-and-audit.md) page, and personal access tokens
have their own page in the account menu. The
sidebar footer shows the running control-plane version and links to its GitHub release; the
same link is under the Login card and in the account menu.

## My keys

![Home: your keys, how to connect, and what each team allows you](/screenshots/home.png)

**My keys** lists the keys you own in the selected zone, each as a pill (hover or focus it for
its org, team, owner (or service account), zone, prefix and id). Use **New key** at the top of
Home or in a team's row to create one. A key's row can edit it, rotate it, suspend or resume
it, and revoke it.

## Connect

**Connect** has a tab for every entry point, one copyable snippet at a time (the OpenAI and
Anthropic tabs switch between two), and links into this manual. It starts open while you have
no key of your own and collapsed once you do; the arrow beside its title toggles it. The gateway snippets use the selected zone's **Public gateway URL**; an administrator
sets it on the [Zones](../admin/zones.md#declare-and-configure-a-zone) page. If the zone has
none, the snippets show `https://<your-gateway>` and a note.

| Tab | URL | Credential |
| --- | --- | --- |
| OpenAI API | `<gateway>/v1` | `Authorization: Bearer lw-…` |
| Anthropic & Claude Code | `<gateway>`, no `/v1` | `ANTHROPIC_AUTH_TOKEN=lw-…` |
| MCP (Beta) | `<gateway>/mcp` | `X-Lumewarp-Key: lw-…` |
| A2A (Beta) | `<gateway>/a2a` | `X-Lumewarp-Key: lw-…`; JSON-RPC calls also send `A2A-Version: 1.0` |
| Lumewarp MCP | `<control plane>/mcp` | `Authorization: Bearer lwp-…` (a personal access token) |

Replace the snippet's placeholders: `<YOUR_KEY>` (an API key), `<MODEL>`, `<AGENT>` (an A2A agent) and `<TOKEN>` (a personal access token);
the models you may call are under **Teams** below. The tabs link into the manual:
[Authentication and keys](../using/index.md), [Endpoints](../using/endpoints.md), [Claude
Code](../using/claude-code.md), [Anthropic Messages](../using/anthropic-messages.md),
[MCP](../using/mcp.md), [A2A](../using/a2a.md) and [Control plane
MCP](./mcp-client.md). The section also links [Errors, limits and
retries](../using/errors.md) and [Playground](./playground.md).

## Service account keys

If you administer a team (as its team admin, or as an org or installation admin), **Keys**
has two tabs: **My keys** and **Service accounts**, which lists the keys owned by that team's
service accounts, using the same pill. Its actions are the same as the team's **Keys** tab. A
plain member sees only their own keys, without tabs.

## Teams

**Teams** lists each team you belong to or administer, with your access, effective limits,
remaining budget and key count. Expand a team for the names you may call with their model
type, its MCP servers and A2A agents, and the key rules that apply to you:

- your effective limits: requests per minute and tokens per minute;
- what is left of this month's budget;
- how many keys you may have, and how long a key may live.

These are *your* effective values in the selected zone: the team's grants narrowed by your
own, and the zone's limits and budgets. A member does not see the team's full policy.

## Status banner

When a model you may call is affected, a banner under the header says so on every page:
`down`, `degraded`, `congested` or whatever the alert says, the model's name, the zone when
you have more than one, a short text and since when. When several names are affected, the banner shows the text of
the worst state and an "N names affected" button that lists them all. It lists only names
you can call in the zones where they are deployed, and disappears when the alert resolves. It reflects the
alerts your administrators route to Lumewarp ([Alerts and
incidents](../operations/alerts-and-incidents.md)); no banner means no alert is firing, not a
guarantee. Your own requests show the same failures in the error code your client received.

## Create a key

Choose **New key** at the top of Home or in a team's row, pick a team in the selected zone,
give the key a name, and optionally an expiry and limits of its own. The key works only with
gateways for that zone. The secret (`lw-…`) is shown **once**; Lumewarp stores only its hash
and cannot show it again.

![Creating a key](/screenshots/my-keys-create.png)

![The one-time secret after creating a key](/screenshots/my-keys-secret.png)

- The lower applicable zone or team maximum key lifetime applies to a user key; a zone can
  also require an expiry.
- The lower applicable zone or team per-member key cap is counted within the zone; revoking
  a key frees its slot.
- A key's own limits can only narrow yours.

## Rotate

Rotating gives the key a new secret. Choose a grace period (up to 24 hours) to keep the old
secret working while you roll the new one out; without one, the old secret stops at once.
Rotating again during the grace ends the older secret immediately.

## Suspend, resume, revoke

- **Suspend** stops a key until you resume it.
- **Revoke** is permanent.
- You can resume a key you suspended yourself, and one that was suspended because you were
  removed from the team once you are back in it. A key suspended by an administrator, or
  because your account was deactivated, needs an administrator.

## Personal access tokens

To script the management API, create a personal access token (`lwp-…`) on **Personal access tokens** (`/tokens`), from
the account menu at the top right.
It acts as you, with your roles, and expires after 90 days unless you pick another expiry (30 days, or none) when you create it. It does not call models; that is what API keys are for.
The same token connects an MCP client to the control plane: **Connect an MCP client** on that
page shows the setup; see [Use Lumewarp from an MCP client](./mcp-client.md).

## Limits on these actions

Creating, rotating and updating keys is limited to 30 attempts per minute each. Beyond
that the API answers 429 with `Retry-After`. [Keys, limits and
budgets](../admin/keys-and-limits.md#limits-on-key-writes) has the exact rule and its
exemptions.

## Next

- Call a model with one of your keys: [Authentication and keys](../using/index.md).
- Read what your limits and remaining budget mean: [Errors, limits and
  retries](../using/errors.md#limits).
- Use the same token from an MCP client: [Control plane MCP](./mcp-client.md).
