# Playground

The Playground in the Admin UI sends chat requests through the real gateway with one of
your keys, or with a service-account key of a team you administer, so what you see is what
a client with that key gets: the same names, limits, budget and usage records.

![The Playground](/screenshots/playground.png)

- Each request goes through the zone of the selected key. The key picker shows that zone
  next to the key, and the chat header shows the zone the next request will use. Hover or
  focus the zone in the chat header to see the zone's Playground gateway URL, the address
  the control plane forwards to.
- Pick one of your active keys, or a service-account key of a team you administer. The
  selected key is a pill; the list groups keys by zone and labels every item with its team
  (and a service-account key with its account). Only `llm` names are listed.
- A zone is usable in the Playground only when it allows Playground use, has a Playground
  gateway URL, and you have a usable key there. Unavailable zones are listed at the bottom
  of the key picker with their reason: the zone does not allow the Playground, the zone has
  no Playground gateway URL, or you have no usable key there.
- Picking a key switches the header to the key's zone. Switching the header to a zone where
  you have a usable key selects the key you last used there, or the first usable key there.
  If the zone has no usable key, the current key and the conversation stay, and a notice
  names the reason and the zone still in use. If that zone becomes usable while the page is
  open, the chat stays where it is until you pick a key there. Switching never clears the
  transcript.
- The request body is editable as JSON, so any field the upstream supports can be tried.
- After each reply the Playground shows the time to the first token and the tokens per
  second. The reply's details also record the zone it was sent through; changing the key
  later does not change that record.
- Requests count as usage of the key you picked. A service-account key's request is
  attributed to that service account, and the [request log](../admin/requests.md) also
  records you as the Playground user.

The Playground never sees your key's secret. The control plane asks the gateway on your
behalf with a token that is valid for a few minutes and only for that key.

A Playground call is a model request, not an administrative change, so it is not an audit
entry; it appears in the request log.

If the page says the Playground isn't set up yet, no zone both allows the Playground and has
a gateway URL, or the control plane has no `LUMEWARP_ENCRYPTION_KEY`. The control plane,
not the browser, sends each request to the zone's Playground gateway URL; if it cannot
reach that address, the request fails with 502 `playground_gateway_unreachable`. Each
zone's URL is managed by an installation admin on **Manage zones**; see
[Zones](../admin/zones.md#declare-and-configure-a-zone) for what the address must be.

The page reads the zones from `GET /api/v1/playground`, which returns `zones`: every
unarchived zone sorted by id, with `available` and a `reason` of `not_allowed`,
`no_gateway_url` or `no_key` when the zone cannot be used, and `null` when it can.

## Next

- Manage the keys the Playground offers: [Home](./index.md).
- See the requests the Playground made: [Requests](../admin/requests.md).
- Check a failure the same way a client would: [Errors, limits and
  retries](../using/errors.md).
