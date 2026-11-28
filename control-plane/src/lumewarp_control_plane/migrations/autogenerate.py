"""Alembic autogenerate filters shared by `env.py` and the schema-drift test."""

from typing import Any

# `usage_events` is range-partitioned by day; each partition is a real table with a copy
# of every parent index. They are created and dropped by `usage.partitions`, never by a
# schema migration, so autogenerate must not propose dropping or altering them.
USAGE_EVENT_PARTITION_PREFIX = "usage_events_p"


def include_object(
    obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """False for a usage_events partition table and every object that belongs to one."""
    if type_ == "table":
        return not (name or "").startswith(USAGE_EVENT_PARTITION_PREFIX)
    table = getattr(obj, "table", None)
    if table is not None and table.name.startswith(USAGE_EVENT_PARTITION_PREFIX):
        return False
    return True
