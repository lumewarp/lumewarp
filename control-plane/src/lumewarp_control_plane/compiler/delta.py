"""diff: the Delta that turns one retained snapshot into another."""

from lumewarp_control_plane._proto.lumewarp.config.v1 import config_service_pb2, snapshot_pb2

# (Snapshot field, Delta upsert field, Delta remove field, entity key)
ENTITIES = (
    ("upstreams", "upsert_upstreams", "remove_upstreams", "name"),
    ("models", "upsert_models", "remove_models", "name"),
    ("aliases", "upsert_aliases", "remove_aliases", "name"),
    ("routers", "upsert_routers", "remove_routers", "name"),
    ("api_keys", "upsert_api_keys", "remove_api_keys", "key_id"),
    ("teams", "upsert_teams", "remove_teams", "id"),
    # MCP servers are keyed by name (their id is in the entity; a rename changes the name,
    # so the old name is removed and the new one upserted, exactly like an upstream).
    ("mcp_servers", "upsert_mcp_servers", "remove_mcp_servers", "name"),
    ("a2a_agents", "upsert_a2a_agents", "remove_a2a_agents", "name"),
    # Guardrails are keyed by id: their name is only a label, and the ids on keys and
    # catalog names reference the id.
    ("guardrails", "upsert_guardrails", "remove_guardrails", "id"),
)


def diff(old: snapshot_pb2.Snapshot, new: snapshot_pb2.Snapshot) -> config_service_pb2.Delta:
    """Delta that turns `old` into `new` (base_version=old.version, version=new.version).

    Upserts carry whole entities keyed by name / key_id / team id, in `new`'s order;
    removes list keys that disappeared, sorted; created_at_unix_ms,
    required_capabilities and budget_as_of_unix_ms are copied from `new`. Applying the
    result to `old` (removes, then upserts by key) yields a snapshot equal to `new` up
    to entity order, which the compiler keeps sorted.
    """
    if old.zone != new.zone:
        raise ValueError(f"cannot diff across zones ({old.zone!r} -> {new.zone!r})")
    delta = config_service_pb2.Delta(
        base_version=old.version,
        version=new.version,
        created_at_unix_ms=new.created_at_unix_ms,
        required_capabilities=list(new.required_capabilities),
        budget_as_of_unix_ms=new.budget_as_of_unix_ms,
    )
    for field, upsert_field, remove_field, key in ENTITIES:
        before = {getattr(e, key): e for e in getattr(old, field)}
        after_keys = set()
        upserts = getattr(delta, upsert_field)
        for entity in getattr(new, field):
            k = getattr(entity, key)
            after_keys.add(k)
            if before.get(k) != entity:
                upserts.append(entity)
        getattr(delta, remove_field).extend(sorted(set(before) - after_keys))
    return delta
