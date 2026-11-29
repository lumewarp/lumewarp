"""`/usage` and org usage read `usage_rollup`: equality with detail, percentiles, hour bounds."""

import random
from bisect import bisect_left
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from lumewarp_control_plane.api.usage import histogram_percentile
from lumewarp_control_plane.models import UsageEvent
from lumewarp_control_plane.usage.partitions import LATENCY_HIST_BUCKETS_MS, latency_histogram
from tests.api.helpers import ADMIN_AUTH, usage_event
from tests.api.test_usage import END, START, query, window
from tests.factories import make_key, make_org, make_service_account, make_team

BASE = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)


async def seeded(committed):
    """Two teams, several names and hours, on both sides of local midnight."""
    org = await make_org(committed)
    teams = [await make_team(committed, org=org) for _ in range(2)]
    keys = [
        await make_key(committed, team, await make_service_account(committed, team))
        for team in teams
    ]
    rng = random.Random(7)
    for index in range(120):
        key = keys[index % 2]
        event = usage_event(
            key,
            ts=BASE + timedelta(minutes=rng.randrange(0, 3 * 24 * 60)),
            requested=f"m{index % 3}",
            prompt_tokens=rng.randrange(1, 50),
            completion_tokens=rng.randrange(1, 50),
            cost_nano_usd=rng.randrange(1, 1000),
            cost_known=index % 5 != 0,
        )
        event.duration_ms = rng.randrange(1, 3000)
        event.attempts = 1 + index % 2
        event.status = 500 if index % 7 == 0 else 200
        committed.add(event)
    await committed.commit()
    return teams, keys


def detail(groups: str, tz: str) -> dict:
    return {
        "day": f"date_trunc('day', timezone('{tz}', ts))",
        "requested": "requested",
        "team": "team_id",
        "key": "key_id",
    }[groups]


@pytest.mark.parametrize("tz", ["UTC", "Asia/Taipei", "America/New_York"])
@pytest.mark.parametrize("group_by", ["day,requested", "team,requested", "key", "requested"])
async def test_rollup_sums_equal_detail(client, committed, group_by, tz) -> None:
    teams, _ = await seeded(committed)
    # The API tests share one database: compare each team's rows, not the whole table.
    for team in teams:
        await check_equal(client, committed, team, group_by, tz)


async def check_equal(client, committed, team, group_by, tz) -> None:
    expressions = [detail(name, tz) for name in group_by.split(",")]
    sql = text(
        f"SELECT {', '.join(expressions)}, count(*), sum(prompt_tokens + completion_tokens),"
        " sum(cost_nano_usd), sum(CASE WHEN cost_known THEN 0 ELSE 1 END), sum(duration_ms),"
        " sum(CASE WHEN attempts > 1 THEN 1 ELSE 0 END),"
        " sum(CASE WHEN status >= 400 THEN 1 ELSE 0 END)"
        f" FROM usage_events WHERE team_id = '{team.id}' GROUP BY {', '.join(expressions)}"
    )
    async with committed.bind.connect() as conn:
        rows = (await conn.execute(sql)).all()
    width = len(expressions)
    expected = sorted(
        (tuple(str(part) for part in row[:width]), *(int(v) for v in row[width:])) for row in rows
    )
    response = query(client, group_by=group_by, tz=tz, limit=200, team_id=str(team.id))
    assert response.status_code == 200, response.text
    items = response.json()["items"]

    def key_of(item) -> tuple[str, ...]:
        parts = []
        for name in group_by.split(","):
            if name == "day":
                parts.append(f"{item['date']} 00:00:00")
            elif name == "team":
                parts.append(item["team_id"])
            elif name == "key":
                parts.append(item["key_id"])
            else:
                parts.append(item["requested"])
        return tuple(parts)

    actual = sorted(
        (
            key_of(item),
            item["requests"],
            item["total_tokens"],
            item["cost_nano_usd"],
            item["unknown_cost_count"],
            item["total_duration_ms"],
            item["retried_count"],
            item["error_count"],
        )
        for item in items
    )
    assert actual == expected


async def test_half_hour_zone_groups_utc_hours(client, committed) -> None:
    teams, keys = await seeded(committed)
    team = str(teams[0].id)
    plain = query(client, group_by="hour", limit=200, team_id=team).json()["items"]
    kolkata = query(client, group_by="hour", tz="Asia/Kolkata", limit=200, team_id=team).json()[
        "items"
    ]
    assert [row["hour"] for row in kolkata] == [row["hour"] for row in plain]
    assert all(datetime.fromisoformat(row["hour"]).minute == 0 for row in kolkata)
    assert sum(row["requests"] for row in kolkata) == 60


async def test_percentiles_are_within_one_bucket_of_exact(client, committed) -> None:
    rng = random.Random(3)
    org = await make_org(committed)
    team = await make_team(committed, org=org)
    key = await make_key(committed, team, await make_service_account(committed, team))
    durations = [int(rng.lognormvariate(5, 1.2)) + 1 for _ in range(400)]
    for duration in durations:
        event = usage_event(key, ts=BASE + timedelta(minutes=rng.randrange(0, 600)))
        event.duration_ms = duration
        committed.add(event)
    await committed.commit()
    async with committed.bind.connect() as conn:
        exact = (
            await conn.execute(
                select(
                    func.percentile_cont(0.5).within_group(UsageEvent.duration_ms),
                    func.percentile_cont(0.95).within_group(UsageEvent.duration_ms),
                    func.percentile_cont(0.99).within_group(UsageEvent.duration_ms),
                ).where(UsageEvent.team_id == team.id)
            )
        ).one()
    row = query(client, group_by="team,kind", team_id=str(team.id)).json()["items"][0]
    for name, value in zip(("p50", "p95", "p99"), exact, strict=True):
        got = row[f"{name}_duration_ms"]
        assert (
            abs(
                bisect_left(LATENCY_HIST_BUCKETS_MS, got)
                - bisect_left(LATENCY_HIST_BUCKETS_MS, value)
            )
            <= 1
        ), (name, got, value)


def test_histogram_percentile_interpolates_and_handles_edges() -> None:
    assert histogram_percentile([0] * 20, 0.5) is None
    # 10 requests in (8, 16]: the median is the middle of the bucket.
    one = latency_histogram([10] * 10)
    assert histogram_percentile(one, 0.5) == pytest.approx(12.0)
    # The open-ended last bucket reports its lower bound.
    over = latency_histogram([LATENCY_HIST_BUCKETS_MS[-1] + 1] * 3)
    assert histogram_percentile(over, 0.99) == LATENCY_HIST_BUCKETS_MS[-1]
    # Within the first bucket, from 0.
    first = latency_histogram([1, 2, 3, 4])
    assert 0 < histogram_percentile(first, 0.5) <= 4


async def test_range_bounds_select_hours_by_start(client, committed) -> None:
    org = await make_org(committed)
    team = await make_team(committed, org=org)
    key = await make_key(committed, team, await make_service_account(committed, team))
    for minute in (0, 59, 60, 90, 120):
        committed.add(usage_event(key, ts=BASE + timedelta(hours=10, minutes=minute)))
    await committed.commit()

    def total(start: datetime, end: datetime) -> int:
        items = window(client, start, end, group_by="team,kind", team_id=str(team.id)).json()[
            "items"
        ]
        return items[0]["requests"] if items else 0

    ten = BASE + timedelta(hours=10)
    # Whole-hour bounds are exact: [10:00, 12:00) holds 10:00, 10:59, 11:00, 11:30.
    assert total(ten, ten + timedelta(hours=2)) == 4
    # A from inside an hour starts at the next hour: 10:00 and 10:59 are skipped.
    assert total(ten + timedelta(minutes=30), ten + timedelta(hours=2)) == 2
    # A to inside an hour still includes that hour: the 11:xx events count.
    assert total(ten, ten + timedelta(minutes=70)) == 4
    # Adjacent ranges partition the buckets: no event is counted twice or dropped.
    cut = ten + timedelta(minutes=70)
    assert total(ten, cut) + total(cut, ten + timedelta(hours=4)) == 5
    assert total(START, END) == 5


async def test_org_usage_reads_the_rollup(client, committed) -> None:
    teams, keys = await seeded(committed)
    org_id = teams[0].org_id
    response = client.get(
        f"/api/v1/orgs/{org_id}/usage",
        params={"from": START.isoformat(), "to": END.isoformat()},
        headers=ADMIN_AUTH,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["requests"] == 120
    assert {team["team_id"]: team["requests"] for team in body["teams"]} == {
        str(teams[0].id): 60,
        str(teams[1].id): 60,
    }
