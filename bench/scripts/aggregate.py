#!/usr/bin/env python3
"""Aggregate one bench run into results.json + summary.md.

Input layout (written by bench/scripts/run.sh):

    <run-dir>/meta.json          machine/versions/knobs for this run
    <run-dir>/scenarios.jsonl    one JSON object per measured scenario/repetition
    <run-dir>/<raw>              oha JSON / sse-bench JSON
    <run-dir>/<cpu>              proc_sampler CSV (CPU% + PSS)

Overhead is defined as: latency through the gateway minus latency direct to the
mock upstream, measured at the same offered load on the same machine. It is only
comparable where both direct and the target achieved the offered rate; other
rows are marked informational.

With repetitions (REPEAT > 1), scenario metrics are medians across repetitions
and overhead p99 additionally reports min/max.

`--p50` manifests (kind "p50") group by mock latency and produce the `p50`
section; a `soak` manifest produces the `soak` section with memory/fd stats and
least-squares slopes in MB/h. Runs without those entries aggregate unchanged.

Stdlib only; `python3 -I aggregate.py --run-dir DIR` or `--selftest`.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

TARGETS = ("direct", "lumewarp", "lumewarp-rewrite", "litellm", "litellm-rust")
LATENCY_KEYS = ("p50", "p90", "p99", "mean", "max")


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ms(seconds: Any) -> float | None:
    try:
        return round(float(seconds) * 1000.0, 3)
    except (TypeError, ValueError):
        return None


def _median(values: list[Any], digits: int = 3) -> float | None:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return None
    return round(statistics.median(vals), digits)


def _median_int(values: list[Any]) -> int | None:
    value = _median(values, 0)
    return int(value) if value is not None else None


def summarize_oha(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract latency / throughput / errors from one oha JSON document."""
    latencies = doc.get("latencyPercentiles") or {}
    metrics = doc.get("metrics") or {}
    latency_ms = metrics.get("latency_ms") or {}

    statuses: dict[int, int] = {}
    for code, count in (doc.get("statusCodeDistribution") or {}).items():
        try:
            statuses[int(code)] = int(count)
        except (TypeError, ValueError):
            continue
    error_counts = {str(k): int(v) for k, v in (doc.get("errorDistribution") or {}).items()}
    # Requests still in flight when oha's -z deadline hits are aborted by the
    # harness, not by the server: report them, but don't count them as errors.
    deadline_aborts = error_counts.pop("aborted due to deadline", 0)
    other_errors = sum(error_counts.values())
    responses = sum(statuses.values())
    successful = sum(count for code, count in statuses.items() if 200 <= code < 300)
    considered = responses + other_errors
    error_rate = ((responses - successful) + other_errors) / considered if considered else 0.0

    return {
        "latency_ms": {
            "p50": _ms(latencies.get("p50")),
            "p90": _ms(latencies.get("p90")),
            "p99": _ms(latencies.get("p99")),
            "mean": _num(latency_ms.get("mean")),
            "max": _num(latency_ms.get("max")),
        },
        "rps": round(_num(metrics.get("requests_per_sec")) or 0.0, 3),
        "error_rate": round(error_rate, 6),
        "responses": responses,
        "deadline_aborts": deadline_aborts,
        "errors": error_counts,
    }


def summarize_sse(doc: dict[str, Any]) -> dict[str, Any]:
    """Extract the fields we care about from one sse-bench JSON document.

    Newer sse-bench builds emit `ok_rps` (throughput of successful requests,
    excluding failed ones). Prefer it when present, fall back to `rps`.
    """
    requests = int(doc.get("requests") or 0)
    errors = int(doc.get("errors") or 0)
    ttft = doc.get("ttft_ms") or {}
    total = doc.get("total_ms") or {}
    rps_value = doc.get("ok_rps")
    if rps_value is None:
        rps_value = doc.get("rps")
    return {
        "rps": round(_num(rps_value) or 0.0, 3),
        "ttft_ms": {
            "p50": _num(ttft.get("p50")),
            "p90": _num(ttft.get("p90")),
            "p99": _num(ttft.get("p99")),
            "max": _num(ttft.get("max")),
        },
        "total_ms": {
            "p50": _num(total.get("p50")),
            "p90": _num(total.get("p90")),
            "p99": _num(total.get("p99")),
            "max": _num(total.get("max")),
        },
        "requests": requests,
        "errors": errors,
        "error_rate": round(errors / requests, 6) if requests else 0.0,
    }


MEM_LABELS = {"pss": "PSS", "rss": "RSS", "cgroup_anon": "anon"}


def _mem_label(kind: str | None) -> str | None:
    """Display name of a memory kind (`cgroup_anon` reads as `anon`)."""
    if not kind:
        return None
    return MEM_LABELS.get(kind, kind)


def _mem_source(path: Path, header: Any) -> tuple[str | None, str | None]:
    """(memory column, mem_kind) of a sampler CSV.

    proc_sampler writes `pss_kb` (older runs `rss_kb`); cgroup_sampler writes
    `mem_kb` and names its kind in `<csv>.meta.json` (`cgroup_anon`). The
    LiteLLM `docker stats` CSV (`elapsed_s,cpu_pct`) has no memory column.
    """
    if "pss_kb" in header:
        return "pss_kb", "pss"
    if "rss_kb" in header:
        return "rss_kb", "rss"
    if "mem_kb" in header:
        kind = "cgroup_anon"
        sidecar = Path(str(path) + ".meta.json")
        if sidecar.is_file():
            try:
                declared = _load_json(sidecar).get("mem_kind")
            except (OSError, ValueError, AttributeError):
                declared = None
            if isinstance(declared, str) and declared:
                kind = declared
        return "mem_kb", kind
    return None, None


def read_cpu(path: Path) -> dict[str, Any]:
    """avg/max CPU% and memory from a proc_sampler CSV.

    New CSVs carry PSS (`pss_kb`); older runs carry RSS (`rss_kb`); the cgroup
    sampler carries `mem_kb` with its kind in the sidecar (`cgroup_anon`).
    `mem_kind` records which one was used so the label is not silently wrong.
    """
    empty = {
        "avg_pct": None,
        "max_pct": None,
        "avg_mem_mb": None,
        "max_mem_mb": None,
        "mem_kind": None,
        "samples": 0,
    }
    try:
        with path.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return empty
    cpu = [float(r["cpu_pct"]) for r in rows if r.get("cpu_pct") not in (None, "")]
    mem_col, mem_kind = _mem_source(path, rows[0]) if rows else (None, None)
    mem = [int(r[mem_col]) for r in rows if mem_col and r.get(mem_col) not in (None, "")]
    if not cpu and not mem:
        return empty
    return {
        "avg_pct": round(statistics.fmean(cpu), 2) if cpu else None,
        "max_pct": round(max(cpu), 2) if cpu else None,
        "avg_mem_mb": round(statistics.fmean(mem) / 1024.0, 1) if mem else None,
        "max_mem_mb": round(max(mem) / 1024.0, 1) if mem else None,
        "mem_kind": mem_kind,
        "samples": len(rows),
    }


def read_samples(path: Path) -> tuple[str | None, list[dict[str, Any]]]:
    """Per-second samples from a proc_sampler CSV (fd_count is optional).

    Returns (mem_kind, rows) where each row has `elapsed_s`, `mem_kb` and `fd`
    (either may be None). Old CSVs without `fd_count` and cgroup CSVs with an
    empty `fd_count` still parse (fd None).
    """
    try:
        with path.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return None, []
    if not rows:
        return None, []
    mem_col, mem_kind = _mem_source(path, rows[0])
    out: list[dict[str, Any]] = []
    for row in rows:
        elapsed = _num(row.get("elapsed_s"))
        if elapsed is None:
            continue
        mem = _num(row.get(mem_col)) if mem_col else None
        fd = _num(row.get("fd_count"))
        out.append(
            {
                "elapsed_s": elapsed,
                "mem_kb": mem,
                "fd": int(fd) if fd is not None else None,
            }
        )
    return mem_kind, out


def _slope_mb_h(points: list[tuple[float, float]]) -> float | None:
    """Least-squares slope of (elapsed_s, mem_kb) in MB/h."""
    if len(points) < 2:
        return None
    hours = [(elapsed / 3600.0, kb / 1024.0) for elapsed, kb in points]
    xbar = statistics.fmean(x for x, _ in hours)
    ybar = statistics.fmean(y for _, y in hours)
    denom = sum((x - xbar) ** 2 for x, _ in hours)
    if denom <= 0:
        return None
    slope = sum((x - xbar) * (y - ybar) for x, y in hours) / denom
    return round(slope, 3)


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        loaded = json.load(fh)
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return loaded


def load_manifest(run_dir: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    with (run_dir / "scenarios.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def _saturation_reasons(scenario: dict[str, Any], offered_rate: int | None) -> list[str]:
    reasons = []
    if offered_rate is not None and scenario["rps"] < 0.9 * offered_rate:
        reasons.append(f"achieved {scenario['rps']:.0f} rps < 90% of {offered_rate}")
    if scenario["error_rate"] > 0.01:
        reasons.append(f"error rate {scenario['error_rate'] * 100:.2f}%")
    return reasons


def _median_scenario(reps: list[dict[str, Any]], kind: str, key: int) -> dict[str, Any]:
    out: dict[str, Any] = {
        "target": reps[0]["target"],
        "repetitions": len(reps),
        "raw": [r["raw"] for r in reps],
        "duration_secs": reps[0].get("duration_secs"),
        "cpu": {
            "avg_pct": _median([r["cpu"].get("avg_pct") for r in reps]),
            "max_pct": _median([r["cpu"].get("max_pct") for r in reps]),
            "avg_mem_mb": _median([r["cpu"].get("avg_mem_mb") for r in reps]),
            "max_mem_mb": _median([r["cpu"].get("max_mem_mb") for r in reps]),
            "samples": _median_int([r["cpu"].get("samples") for r in reps]),
        },
        "mem_kind": next(
            (r["cpu"].get("mem_kind") for r in reps if r["cpu"].get("mem_kind")), None
        ),
    }
    if kind == "nonstream":
        out["rate"] = key
        out["connections"] = reps[0].get("connections")
        out["latency_ms"] = {
            k: _median([r["latency_ms"].get(k) for r in reps]) for k in LATENCY_KEYS
        }
        out["rps"] = _median([r["rps"] for r in reps])
        out["error_rate"] = _median([r["error_rate"] for r in reps], 6)
        out["responses"] = _median_int([r["responses"] for r in reps])
        out["deadline_aborts"] = _median_int([r["deadline_aborts"] for r in reps])
    else:
        out["concurrency"] = key
        out["rps"] = _median([r["rps"] for r in reps])
        out["error_rate"] = _median([r["error_rate"] for r in reps], 6)
        out["requests"] = _median_int([r["requests"] for r in reps])
        out["errors"] = _median_int([r["errors"] for r in reps])
        out["ttft_ms"] = {k: _median([r["ttft_ms"].get(k) for r in reps]) for k in LATENCY_KEYS}
        out["total_ms"] = {k: _median([r["total_ms"].get(k) for r in reps]) for k in LATENCY_KEYS}
    return out


def _delta(gateway: Any, direct: Any) -> float | None:
    if gateway is None or direct is None:
        return None
    return round(float(gateway) - float(direct), 3)


def _overhead_nonstream(
    reps: list[dict[str, Any]], direct_reps: list[dict[str, Any]]
) -> tuple[dict[str, float | None] | None, float | None, float | None, int]:
    by_rep = {r["repetition"]: r for r in direct_reps}
    rows: list[dict[str, float | None]] = []
    for rep in reps:
        direct = by_rep.get(rep["repetition"])
        if direct is None:
            continue
        rows.append(
            {
                "p50": _delta(rep["latency_ms"].get("p50"), direct["latency_ms"].get("p50")),
                "p90": _delta(rep["latency_ms"].get("p90"), direct["latency_ms"].get("p90")),
                "p99": _delta(rep["latency_ms"].get("p99"), direct["latency_ms"].get("p99")),
            }
        )
    if not rows:
        return None, None, None, 0
    med = {k: _median([row[k] for row in rows]) for k in ("p50", "p90", "p99")}
    p99s = [row["p99"] for row in rows if row["p99"] is not None]
    return med, (min(p99s) if p99s else None), (max(p99s) if p99s else None), len(rows)


def _overhead_stream(
    reps: list[dict[str, Any]], direct_reps: list[dict[str, Any]]
) -> tuple[dict[str, float | None] | None, float | None, float | None, int]:
    by_rep = {r["repetition"]: r for r in direct_reps}
    rows: list[dict[str, float | None]] = []
    for rep in reps:
        direct = by_rep.get(rep["repetition"])
        if direct is None:
            continue
        rows.append(
            {
                "ttft_p50": _delta(rep["ttft_ms"].get("p50"), direct["ttft_ms"].get("p50")),
                "ttft_p99": _delta(rep["ttft_ms"].get("p99"), direct["ttft_ms"].get("p99")),
                "total_p50": _delta(rep["total_ms"].get("p50"), direct["total_ms"].get("p50")),
                "total_p99": _delta(rep["total_ms"].get("p99"), direct["total_ms"].get("p99")),
            }
        )
    if not rows:
        return None, None, None, 0
    med = {k: _median([row[k] for row in rows]) for k in ("ttft_p50", "ttft_p99", "total_p50", "total_p99")}
    ttft = [row["ttft_p99"] for row in rows if row["ttft_p99"] is not None]
    return med, (min(ttft) if ttft else None), (max(ttft) if ttft else None), len(rows)


def _summarize_rep_reasons(
    reps: list[dict[str, Any]], offered_rate: int | None
) -> tuple[bool, int, list[str]]:
    per_rep = [(r["repetition"], _saturation_reasons(r, offered_rate)) for r in reps]
    all_reasons = [reason for _rep, reasons in per_rep for reason in reasons]
    if not all_reasons:
        return False, 0, []
    counts = Counter(all_reasons)
    if len(reps) == 1:
        reasons_out = list(counts)
    else:
        reasons_out = [
            f"{count}/{len(reps)} repetitions: {reason}" for reason, count in counts.items()
        ]
    saturated_reps = sum(1 for _rep, reasons in per_rep if reasons)
    return True, saturated_reps, reasons_out


def _finalize_nonstream(
    group: dict[str, dict[str, Any]],
    rep_lists: dict[str, list[dict[str, Any]]],
    rate: int,
    flags: list[dict[str, Any]],
    kind: str = "nonstream",
) -> None:
    # First pass: saturation state (needed to judge direct's comparability).
    for target in TARGETS:
        scenario = group.get(target)
        if scenario is None:
            continue
        saturated, saturated_reps, reasons = _summarize_rep_reasons(rep_lists[target], rate)
        scenario["saturated"] = saturated
        scenario["saturated_repetitions"] = saturated_reps
        scenario["saturation_reasons"] = reasons
        if saturated:
            flags.append({"scenario": f"{kind}/{rate}/{target}", "reasons": reasons})

    direct = group.get("direct")
    direct_ok = bool(
        direct is not None
        and not direct["saturated"]
        and (direct["error_rate"] or 0) <= 0.01
        and (direct["rps"] or 0) >= 0.9 * rate
    )

    # Second pass: overhead vs direct + whether the comparison is meaningful.
    for target in TARGETS:
        scenario = group.get(target)
        if scenario is None:
            continue
        if target == "direct":
            scenario["overhead_ms"] = {"p50": 0.0, "p90": 0.0, "p99": 0.0}
            scenario["overhead_p99_min"] = 0.0 if scenario["repetitions"] else None
            scenario["overhead_p99_max"] = 0.0 if scenario["repetitions"] else None
            scenario["overhead_repetitions"] = scenario["repetitions"]
        elif direct is not None:
            med, p99_min, p99_max, matched = _overhead_nonstream(reps=rep_lists[target], direct_reps=rep_lists["direct"])
            scenario["overhead_ms"] = med
            scenario["overhead_p99_min"] = p99_min
            scenario["overhead_p99_max"] = p99_max
            scenario["overhead_repetitions"] = matched
        else:
            scenario["overhead_ms"] = None
            scenario["overhead_p99_min"] = None
            scenario["overhead_p99_max"] = None
            scenario["overhead_repetitions"] = 0

        target_ok = bool(
            not scenario["saturated"]
            and (scenario["error_rate"] or 0) <= 0.01
            and (scenario["rps"] or 0) >= 0.9 * rate
        )
        scenario["overhead_comparable"] = bool(target_ok and direct_ok)


def _finalize_stream(
    group: dict[str, dict[str, Any]],
    rep_lists: dict[str, list[dict[str, Any]]],
    concurrency: int,
    flags: list[dict[str, Any]],
    kind: str = "stream",
) -> None:
    # First pass: saturation state.
    for target in TARGETS:
        scenario = group.get(target)
        if scenario is None:
            continue
        saturated, saturated_reps, reasons = _summarize_rep_reasons(rep_lists[target], None)
        scenario["saturated"] = saturated
        scenario["saturated_repetitions"] = saturated_reps
        scenario["saturation_reasons"] = reasons
        if saturated:
            flags.append({"scenario": f"{kind}/{concurrency}/{target}", "reasons": reasons})

    direct = group.get("direct")
    direct_ok = bool(direct is not None and (direct["error_rate"] or 0) <= 0.01)

    # Second pass: overhead vs direct + comparability.
    for target in TARGETS:
        scenario = group.get(target)
        if scenario is None:
            continue
        if target == "direct":
            scenario["overhead_ms"] = {
                "ttft_p50": 0.0,
                "ttft_p99": 0.0,
                "total_p50": 0.0,
                "total_p99": 0.0,
            }
            scenario["overhead_ttft_p99_min"] = 0.0 if scenario["repetitions"] else None
            scenario["overhead_ttft_p99_max"] = 0.0 if scenario["repetitions"] else None
            scenario["overhead_repetitions"] = scenario["repetitions"]
        elif direct is not None:
            med, ttft_min, ttft_max, matched = _overhead_stream(reps=rep_lists[target], direct_reps=rep_lists["direct"])
            scenario["overhead_ms"] = med
            scenario["overhead_ttft_p99_min"] = ttft_min
            scenario["overhead_ttft_p99_max"] = ttft_max
            scenario["overhead_repetitions"] = matched
        else:
            scenario["overhead_ms"] = None
            scenario["overhead_ttft_p99_min"] = None
            scenario["overhead_ttft_p99_max"] = None
            scenario["overhead_repetitions"] = 0

        scenario["overhead_comparable"] = bool(
            direct_ok and not scenario["saturated"] and (scenario["error_rate"] or 0) <= 0.01
        )


def build_results(run_dir: Path, meta: dict[str, Any], manifest: list[dict[str, Any]]) -> dict[str, Any]:
    nonstream_reps: dict[int, dict[str, list[dict[str, Any]]]] = {}
    stream_reps: dict[int, dict[str, list[dict[str, Any]]]] = {}
    embeddings_reps: dict[int, dict[str, list[dict[str, Any]]]] = {}
    messages_nonstream_reps: dict[int, dict[str, list[dict[str, Any]]]] = {}
    messages_stream_reps: dict[int, dict[str, list[dict[str, Any]]]] = {}
    p50_reps: dict[int, dict[str, list[dict[str, Any]]]] = {}
    soak_entries: list[dict[str, Any]] = []
    sse50k_entry: dict[str, Any] | None = None

    for entry in manifest:
        target = entry["target"]
        raw = run_dir / entry["raw"]
        if not raw.is_file():
            raise SystemExit(f"aggregate: missing raw result {raw}")
        cpu = (
            read_cpu(run_dir / entry["cpu"])
            if entry.get("cpu")
            else read_cpu(Path("/nonexistent"))
        )
        doc = _load_json(raw)
        repetition = int(entry.get("repetition", 1))

        if entry["kind"] in ("nonstream", "embeddings", "messages_nonstream"):
            rate = int(entry["rate"])
            scenario = summarize_oha(doc)
            scenario.update(
                {
                    "target": target,
                    "rate": rate,
                    "repetition": repetition,
                    "connections": entry.get("connections"),
                    "duration_secs": entry.get("duration_secs"),
                    "cpu": cpu,
                    "raw": entry["raw"],
                }
            )
            by_kind = {
                "nonstream": nonstream_reps,
                "embeddings": embeddings_reps,
                "messages_nonstream": messages_nonstream_reps,
            }[entry["kind"]]
            by_kind.setdefault(rate, {}).setdefault(target, []).append(scenario)
        elif entry["kind"] in ("stream", "messages_stream"):
            concurrency = int(entry["concurrency"])
            scenario = summarize_sse(doc)
            scenario.update(
                {
                    "target": target,
                    "concurrency": concurrency,
                    "repetition": repetition,
                    "duration_secs": entry.get("duration_secs"),
                    "cpu": cpu,
                    "raw": entry["raw"],
                }
            )
            by_stream = stream_reps if entry["kind"] == "stream" else messages_stream_reps
            by_stream.setdefault(concurrency, {}).setdefault(target, []).append(scenario)
        elif entry["kind"] == "p50":
            latency = int(entry["mock_latency_ms"])
            rate = int(entry["rate"])
            scenario = summarize_oha(doc)
            scenario.update(
                {
                    "target": target,
                    "rate": rate,
                    "repetition": repetition,
                    "connections": entry.get("connections"),
                    "duration_secs": entry.get("duration_secs"),
                    "mock_latency_ms": latency,
                    "cpu": cpu,
                    "raw": entry["raw"],
                }
            )
            p50_reps.setdefault(latency, {}).setdefault(target, []).append(scenario)
        elif entry["kind"] == "sse50k":
            # One entry per run (no repetitions); the raw sse-bench document
            # carries the per-phase detail.
            sse50k_entry = entry
        elif entry["kind"] == "soak":
            scenario = summarize_oha(doc)
            scenario.update(
                {
                    "target": target,
                    "rate": int(entry["rate"]),
                    "repetition": repetition,
                    "duration_secs": entry.get("duration_secs"),
                    "cpu": entry["cpu"],
                    "raw": entry["raw"],
                }
            )
            soak_entries.append(scenario)
        else:
            raise SystemExit(f"aggregate: unknown scenario kind {entry['kind']!r}")

    flags: list[dict[str, Any]] = []
    nonstream: dict[int, dict[str, dict[str, Any]]] = {}
    for rate, per_target in sorted(nonstream_reps.items()):
        group: dict[str, dict[str, Any]] = {}
        for target in TARGETS:
            reps = per_target.get(target)
            if not reps:
                continue
            reps.sort(key=lambda r: r["repetition"])
            group[target] = _median_scenario(reps, "nonstream", rate)
        _finalize_nonstream(group, per_target, rate, flags)
        nonstream[rate] = group

    stream: dict[int, dict[str, dict[str, Any]]] = {}
    for concurrency, per_target in sorted(stream_reps.items()):
        group = {}
        for target in TARGETS:
            reps = per_target.get(target)
            if not reps:
                continue
            reps.sort(key=lambda r: r["repetition"])
            group[target] = _median_scenario(reps, "stream", concurrency)
        _finalize_stream(group, per_target, concurrency, flags)
        stream[concurrency] = group

    embeddings: dict[int, dict[str, dict[str, Any]]] = {}
    for rate, per_target in sorted(embeddings_reps.items()):
        group = {}
        for target in TARGETS:
            reps = per_target.get(target)
            if not reps:
                continue
            reps.sort(key=lambda r: r["repetition"])
            group[target] = _median_scenario(reps, "nonstream", rate)
        _finalize_nonstream(group, per_target, rate, flags, "embeddings")
        embeddings[rate] = group

    messages_nonstream: dict[int, dict[str, dict[str, Any]]] = {}
    for rate, per_target in sorted(messages_nonstream_reps.items()):
        group = {}
        for target in TARGETS:
            reps = per_target.get(target)
            if not reps:
                continue
            reps.sort(key=lambda r: r["repetition"])
            group[target] = _median_scenario(reps, "nonstream", rate)
        _finalize_nonstream(group, per_target, rate, flags, "messages-nonstream")
        messages_nonstream[rate] = group

    messages_stream: dict[int, dict[str, dict[str, Any]]] = {}
    for concurrency, per_target in sorted(messages_stream_reps.items()):
        group = {}
        for target in TARGETS:
            reps = per_target.get(target)
            if not reps:
                continue
            reps.sort(key=lambda r: r["repetition"])
            group[target] = _median_scenario(reps, "stream", concurrency)
        _finalize_stream(group, per_target, concurrency, flags, "messages-stream")
        messages_stream[concurrency] = group

    p50 = _p50(p50_reps, flags)
    soak = _soak(run_dir, soak_entries, meta, flags)
    sse50k = _sse50k(run_dir, sse50k_entry, flags)

    return {
        "meta": meta,
        "nonstream": {str(k): v for k, v in sorted(nonstream.items())},
        "stream": {str(k): v for k, v in sorted(stream.items())},
        "embeddings": {str(k): v for k, v in sorted(embeddings.items())},
        "messages_nonstream": {str(k): v for k, v in sorted(messages_nonstream.items())},
        "messages_stream": {str(k): v for k, v in sorted(messages_stream.items())},
        "messages": _sidecar(run_dir, "messages-run.json"),
        "p50": p50,
        "soak": soak,
        "sse50k": sse50k,
        "litellm": _sidecar(run_dir, "litellm-run.json"),
        "lumewarp": _sidecar(run_dir, "lumewarp-run.json"),
        "rewrite": _rewrite(nonstream_reps, stream_reps, embeddings_reps, nonstream, stream, embeddings),
        "a6": _a6(nonstream),
        "flags": flags,
    }


def _p50(
    p50_reps: dict[int, dict[str, list[dict[str, Any]]]],
    flags: list[dict[str, Any]],
) -> dict[str, Any]:
    """Group --p50 scenarios by mock latency and compute overhead vs direct.

    The p50-overhead gate is judged at 100 RPS per latency setting; p90/p99 are
    reported for context. Each latency group reuses the non-stream
    saturation/overhead logic, so an incomplete or saturated run is marked.
    """
    if not p50_reps:
        return {}
    latencies: dict[str, Any] = {}
    rate = 100
    duration = None
    reps_max = 0
    for latency, per_target in sorted(p50_reps.items()):
        group: dict[str, dict[str, Any]] = {}
        for target in TARGETS:
            reps = per_target.get(target)
            if not reps:
                continue
            reps.sort(key=lambda r: r["repetition"])
            rate = int(reps[0].get("rate") or rate)
            duration = reps[0].get("duration_secs", duration)
            reps_max = max(reps_max, len(reps))
            group[target] = _median_scenario(reps, "nonstream", rate)
        if not group:
            continue
        _finalize_nonstream(group, per_target, rate, flags, kind=f"p50@{latency}ms")
        latencies[str(latency)] = {
            "mock_latency_ms": latency,
            "repetitions": max(len(reps) for reps in per_target.values()),
            "targets": group,
        }
    return {
        "rate": rate,
        "duration_secs": duration,
        "repetitions": reps_max,
        "latencies": latencies,
    }


def _soak(
    run_dir: Path,
    entries: list[dict[str, Any]],
    meta: dict[str, Any],
    flags: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Memory/fd statistics for the single --soak scenario.

    The slope is a least-squares fit over the whole run and over the last 75%
    of samples, in MB/h. The last-75% slope flags the run when it exceeds the
    threshold recorded by run.sh in meta.config.soak.max_slope_mb_h.
    """
    if not entries:
        return None
    entry = entries[-1]
    cpu_rel = entry.get("cpu")
    cpu_path = run_dir / cpu_rel if cpu_rel else Path("/nonexistent")
    mem_kind, series = read_samples(cpu_path)
    mem_points = [(s["elapsed_s"], s["mem_kb"]) for s in series if s["mem_kb"] is not None]
    fds = [s["fd"] for s in series if s["fd"] is not None]

    threshold = 5.0
    try:
        threshold = float(((meta.get("config") or {}).get("soak") or {}).get("max_slope_mb_h", 5.0))
    except (TypeError, ValueError):
        threshold = 5.0

    start_mb = round(mem_points[0][1] / 1024.0, 1) if mem_points else None
    end_mb = round(mem_points[-1][1] / 1024.0, 1) if mem_points else None
    max_mb = round(max(kb for _, kb in mem_points) / 1024.0, 1) if mem_points else None
    slope_whole = _slope_mb_h(mem_points)
    # The last 75% of the elapsed time, not the last quarter: a 1 h soak fits
    # 45 min of 1 Hz samples. The first sample anchors the window so a series
    # that starts at t > 0 (a restarted sampler) is still handled.
    last_start = (
        mem_points[0][0] + 0.25 * (mem_points[-1][0] - mem_points[0][0])
        if mem_points
        else 0.0
    )
    slope_last = _slope_mb_h([point for point in mem_points if point[0] >= last_start])
    flagged = bool(slope_last is not None and slope_last > threshold)

    limits = None
    limits_path = Path(str(cpu_path) + ".meta.json")
    if limits_path.is_file():
        try:
            doc = _load_json(limits_path)
            limits = {"soft": doc.get("nofile_soft"), "hard": doc.get("nofile_hard")}
        except (OSError, ValueError, json.JSONDecodeError):
            limits = None

    if flagged:
        flags.append(
            {
                "scenario": "soak",
                "reasons": [
                    f"memory slope over the last 75% is {slope_last:.2f} MB/h > {threshold:g} MB/h"
                ],
            }
        )

    return {
        "target": entry["target"],
        "rate": entry["rate"],
        "duration_secs": entry.get("duration_secs"),
        "rps": entry["rps"],
        "error_rate": entry["error_rate"],
        "responses": entry["responses"],
        "samples": len(series),
        "memory": {
            "kind": mem_kind or "none",
            "start_mb": start_mb,
            "end_mb": end_mb,
            "max_mb": max_mb,
            "slope_mb_h": slope_whole,
            "slope_last_75pct_mb_h": slope_last,
            "threshold_mb_h": round(threshold, 3),
            "flag": flagged,
        },
        "fds": {
            "start": fds[0] if fds else None,
            "end": fds[-1] if fds else None,
            "max": max(fds) if fds else None,
        },
        "nofile": limits,
        "raw": entry["raw"],
        "cpu": cpu_rel,
    }


def _sidecar(run_dir: Path, name: str) -> dict[str, Any] | None:
    """Optional engine metadata written by run.sh (LiteLLM/Lumewarp mode)."""
    path = run_dir / name
    if not path.is_file():
        return None
    try:
        return _load_json(path)
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _sse50k(
    run_dir: Path,
    entry: dict[str, Any] | None,
    flags: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The --sse50k scenario: concurrency, ramp/hold and per-phase stream stats.

    `peak_open_streams` counts streams the gateway had accepted (2xx
    `text/event-stream`), while `peak_in_flight` is the old attempt count
    (including connections still queued). The flag fires when the run had any
    error, never reached the requested established concurrency, or used more
    than the 2 GiB PSS target for 50k held streams. The reported `ttft_ms` is
    the hold probe's histogram (`steady_ttft`) when present, because the main
    streams are opened during the ramp and held through the run.
    """
    if entry is None:
        return None
    doc = _load_json(run_dir / entry["raw"])
    concurrency = int(entry.get("concurrency") or 0)
    requests = int(doc.get("requests") or 0)
    errors = int(doc.get("errors") or 0)
    peak = int(doc.get("peak_open_streams") or 0)
    peak_in_flight = int(doc.get("peak_in_flight") or peak)
    retries = int(doc.get("retries") or 0)
    all_ttft = doc.get("ttft_ms") or {}
    total = doc.get("total_ms") or {}
    steady = doc.get("steady_ttft") or {}
    probe_requests = int(steady.get("requests") or 0)
    steady_hist = (steady.get("ttft_ms") or {}) if probe_requests else {}
    ttft = steady_hist or all_ttft

    def _hist(raw: dict[str, Any]) -> dict[str, float | None]:
        return {key: _num(raw.get(key)) for key in ("p50", "p90", "p99", "max")}

    phases: dict[str, Any] = {}
    for name in ("ramp", "steady", "drain"):
        raw = (doc.get("phases") or {}).get(name) or {}
        phases[name] = {
            "requests": int(raw.get("requests") or 0),
            "errors": int(raw.get("errors") or 0),
            "errors_by_kind": raw.get("errors_by_kind") or {},
            "ttft_ms": _hist(raw.get("ttft_ms") or {}),
            "total_ms": _hist(raw.get("total_ms") or {}),
            "peak_open_streams": int(raw.get("peak_open_streams") or 0),
            "open_at_start": int(raw.get("open_at_start") or 0),
            "duration_secs": _num(raw.get("duration_secs")),
            "rps": _num(raw.get("rps")),
        }

    cpu_path = run_dir / entry["cpu"] if entry.get("cpu") else Path("/nonexistent")
    cpu = read_cpu(cpu_path)
    _, samples = read_samples(cpu_path)
    fds = [sample["fd"] for sample in samples if sample["fd"] is not None]
    mem_max = cpu.get("max_mem_mb")

    reasons: list[str] = []
    if errors:
        reasons.append(f"{errors} error(s) in the stream run")
    if peak < concurrency:
        reasons.append(f"peak established streams {peak} < requested concurrency {concurrency}")
    if mem_max is not None and mem_max > 2048:
        kind = _mem_label(cpu.get("mem_kind")) or "MEMORY"
        reasons.append(f"peak {kind} {mem_max:.0f} MiB > 2048 MiB for {concurrency} streams")
    if reasons:
        flags.append({"scenario": "sse50k", "reasons": reasons})

    return {
        "target": entry.get("target", "lumewarp"),
        "concurrency": concurrency,
        "ramp_secs": entry.get("ramp_secs"),
        "hold_secs": entry.get("hold_secs"),
        "stream_ms": entry.get("stream_ms"),
        "probe_rps": entry.get("probe_rps"),
        "source_ips": entry.get("source_ips") or [],
        "requests": requests,
        "errors": errors,
        "error_rate": round(errors / requests, 6) if requests else 0.0,
        "errors_by_kind": doc.get("errors_by_kind") or {},
        "retries": retries,
        "peak_open_streams": peak,
        "peak_in_flight": peak_in_flight,
        "ttft_ms": _hist(ttft),
        "ttft_source": "steady_probe" if steady_hist else "all_streams",
        "all_ttft_ms": _hist(all_ttft),
        "steady_ttft": {
            "requests": int(steady.get("requests") or 0),
            "errors": int(steady.get("errors") or 0),
            "rps": _num(steady.get("rps")),
            "ttft_ms": _hist(steady_hist),
            "duration_secs": _num(steady.get("duration_secs")),
        },
        "total_ms": _hist(total),
        "phases": phases,
        "cpu": cpu,
        "memory": {
            "kind": cpu.get("mem_kind"),
            "max_mb": mem_max,
            "target_mb": 2048,
        },
        "fds": {"max": max(fds) if fds else None},
        "ok": not reasons,
        "raw": entry["raw"],
        "cpu_csv": entry.get("cpu"),
    }


def _rewrite(
    nonstream_reps: dict[int, dict[str, list[dict[str, Any]]]],
    stream_reps: dict[int, dict[str, list[dict[str, Any]]]],
    embeddings_reps: dict[int, dict[str, list[dict[str, Any]]]],
    nonstream: dict[int, dict[str, dict[str, Any]]],
    stream: dict[int, dict[str, dict[str, Any]]],
    embeddings: dict[int, dict[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """The scanner's cost: lumewarp-rewrite minus lumewarp (the fast path), same
    gateway process and repetition, so direct and the machine cancel out."""
    rows: list[dict[str, Any]] = []

    def add(
        scenario: str,
        load: int,
        reps: dict[str, list[dict[str, Any]]],
        group: dict[str, dict[str, Any]],
        latency: str,
        overhead_key: str,
    ) -> None:
        fast_reps = {r["repetition"]: r for r in reps.get("lumewarp", [])}
        deltas = []
        for rep in reps.get("lumewarp-rewrite", []):
            fast = fast_reps.get(rep["repetition"])
            if fast is not None:
                deltas.append(_delta(rep[latency].get("p99"), fast[latency].get("p99")))
        deltas = [d for d in deltas if d is not None]
        if not deltas:
            return
        fast = group["lumewarp"]
        rewrite = group["lumewarp-rewrite"]
        rows.append(
            {
                "scenario": scenario,
                "load": load,
                "fast_overhead_p99_ms": (fast.get("overhead_ms") or {}).get(overhead_key),
                "rewrite_overhead_p99_ms": (rewrite.get("overhead_ms") or {}).get(overhead_key),
                "delta_p99_ms": _median(deltas),
                "delta_p99_min_ms": min(deltas),
                "delta_p99_max_ms": max(deltas),
                "repetitions": len(deltas),
                "comparable": bool(fast.get("overhead_comparable") and rewrite.get("overhead_comparable")),
            }
        )

    for rate, reps in sorted(nonstream_reps.items()):
        add("non-stream", rate, reps, nonstream[rate], "latency_ms", "p99")
    for concurrency, reps in sorted(stream_reps.items()):
        add("stream TTFT", concurrency, reps, stream[concurrency], "ttft_ms", "ttft_p99")
    for rate, reps in sorted(embeddings_reps.items()):
        add("embeddings", rate, reps, embeddings[rate], "latency_ms", "p99")
    return rows


def _a6(nonstream: dict[int, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    """A6 gate at 1000 RPS; other rates are informational.

    Pass requires the p99-overhead thresholds *and* that neither Lumewarp nor
    the direct baseline was saturated, and that Lumewarp's error rate is <= 1%.
    """
    out: dict[str, Any] = {}
    for rate, group in sorted(nonstream.items()):
        lw = group.get("lumewarp")
        ll = group.get("litellm")
        direct = group.get("direct")
        lw_p99 = ((lw or {}).get("overhead_ms") or {}).get("p99")
        ll_p99 = ((ll or {}).get("overhead_ms") or {}).get("p99")
        ratio = None
        if lw_p99 is not None and ll_p99 is not None and ll_p99 > 0:
            ratio = round(lw_p99 / ll_p99, 4)

        reasons: list[str] = []
        if lw is None:
            reasons.append("missing lumewarp result")
        else:
            if lw.get("saturated"):
                reasons.append(
                    "lumewarp saturated: " + "; ".join(lw.get("saturation_reasons") or ["yes"])
                )
            if (lw.get("error_rate") or 0) > 0.01:
                reasons.append(f"lumewarp error rate {lw['error_rate'] * 100:.2f}% > 1%")
        if direct is None:
            reasons.append("missing direct baseline")
        else:
            if direct.get("saturated"):
                reasons.append(
                    "direct saturated: " + "; ".join(direct.get("saturation_reasons") or ["yes"])
                )
            if (direct.get("error_rate") or 0) > 0.01:
                reasons.append(f"direct error rate {direct['error_rate'] * 100:.2f}% > 1%")
        if lw_p99 is None:
            reasons.append("missing lumewarp p99 overhead")
        elif lw_p99 >= 1.0:
            reasons.append(f"lumewarp p99 overhead {lw_p99:.3f} ms >= 1 ms")
        if ll_p99 is None:
            reasons.append("missing litellm p99 overhead")
        elif ll_p99 <= 0:
            reasons.append("litellm p99 overhead <= 0, ratio undefined")
        elif ratio is None:
            reasons.append("ratio undefined")
        elif ratio > 0.2:
            reasons.append(f"ratio lumewarp/litellm p99 overhead {ratio:.3f} > 0.2")
        reasons = list(dict.fromkeys(reasons))

        out[str(rate)] = {
            "lumewarp_p99_overhead_ms": lw_p99,
            "litellm_p99_overhead_ms": ll_p99,
            "ratio_lumewarp_over_litellm": ratio,
            "lumewarp_saturated": bool(lw and lw.get("saturated")),
            "lumewarp_error_rate": (lw or {}).get("error_rate"),
            "direct_saturated": bool(direct and direct.get("saturated")),
            "judged_at_1000_rps": rate == 1000,
            "pass": not reasons,
            "reasons": reasons,
        }
    return out


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def _fmt(value: Any, digits: int = 2) -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int | float):
        return f"{value:.{digits}f}"
    return str(value)


def _fmt_range(median: Any, low: Any, high: Any, digits: int = 2) -> str:
    if median is None:
        return "–"
    if low is None or high is None or round(float(low), digits) == round(float(high), digits):
        return _fmt(median, digits)
    return f"{_fmt(median, digits)} [{_fmt(low, digits)}–{_fmt(high, digits)}]"


def _flag_text(scenario: dict[str, Any]) -> str:
    if not scenario.get("saturated"):
        return ""
    return "⚠ " + "; ".join(scenario.get("saturation_reasons") or ["saturated"])


def _cmp_text(scenario: dict[str, Any], target: str) -> str:
    if target == "direct":
        return "baseline"
    return "yes" if scenario.get("overhead_comparable") else "no"


def _mem_cell(cpu: dict[str, Any], mem_kind: str | None) -> str:
    value = _fmt(cpu.get("max_mem_mb"), 1)
    if mem_kind and mem_kind != "pss":
        return f"{value} ({'anon' if mem_kind == 'cgroup_anon' else mem_kind})"
    return value


def render_summary(results: dict[str, Any]) -> str:
    meta = results.get("meta") or {}
    machine = meta.get("machine") or {}
    versions = meta.get("versions") or {}
    config = meta.get("config") or {}
    git = meta.get("git") or {}
    auth = meta.get("auth") or "off"
    litellm_info = results.get("litellm") or {}
    lumewarp_info = results.get("lumewarp") or {}
    lines: list[str] = []
    add = lines.append

    add("# Lumewarp bench summary")
    add("")
    add(f"- run: `{meta.get('run_id', '?')}` ({meta.get('profile', '?')} profile)")
    add(
        f"- machine: {machine.get('nproc', '?')} × {machine.get('cpu_model', '?')} "
        f"({machine.get('kernel', '?')})"
    )
    add(f"- lumewarp: `{git.get('describe') or git.get('sha') or '?'}`")
    if litellm_info.get("ran") is False:
        litellm_line = f"- litellm: not run ({litellm_info.get('mode', '?')} mode)"
    else:
        litellm_line = f"- litellm: `{versions.get('litellm', '?')}`"
        if litellm_info.get("mode"):
            litellm_line += f" ({litellm_info['mode']}"
            if litellm_info.get("spend_logs") is not None:
                litellm_line += f", {litellm_info['spend_logs']} spend rows"
            litellm_line += ")"
    if not litellm_info.get("mode"):
        litellm_line += " (pinned)"
    add(litellm_line)
    if litellm_info.get("image_digest"):
        add(
            f"- litellm image: `{litellm_info.get('image') or '?'}` "
            f"(`{litellm_info['image_digest']}`)"
        )
    if litellm_info.get("cpuset") or litellm_info.get("workers") is not None:
        add(
            f"- litellm resources: cpuset `{litellm_info.get('cpuset') or 'shared'}` "
            f"with {litellm_info.get('workers', '?')} workers"
        )
    rust_info = (results.get("messages") or {}).get("litellm_rust") or {}
    if rust_info:
        rust_line = (
            f"- litellm-rust: `{versions.get('litellm', '?')}` with "
            f"`{rust_info.get('env', 'LITELLM_RUST_FIRST=true')}` "
            f"(`{rust_info.get('config', '?')}`, verified `x-litellm-gateway: "
            f"{rust_info.get('gateway_header', '?')}` before and after the load"
        )
        if rust_info.get("spend_logs") is not None:
            rust_line += f", {rust_info['spend_logs']} spend rows"
        rust_line += ")"
        add(rust_line)
    if lumewarp_info:
        lumewarp_line = f"- lumewarp mode: {lumewarp_info.get('mode', '?')}"
        if lumewarp_info.get("usage_events") is not None:
            lumewarp_line += f", {lumewarp_info['usage_events']} usage rows"
        lumewarp_line += f" (cpuset `{lumewarp_info.get('cpuset') or 'shared'}`)"
        add(lumewarp_line)
    add(
        f"- mode: lumewarp={lumewarp_info.get('mode', '?')}, "
        f"litellm={litellm_info.get('mode', '?')} "
        f"({'ran' if litellm_info.get('ran') is not False else 'not run'})"
    )
    cpusets = machine.get("cpusets") or {}
    if cpusets.get("mode") == "on":
        add(
            f"- CPU split: gateway {cpusets.get('gateway') or '–'}, "
            f"upstream {cpusets.get('upstream') or '–'}, db {cpusets.get('db') or '–'}, "
            f"cp {cpusets.get('cp') or '–'}, load {cpusets.get('load') or '–'}; the control "
            "plane has its own core, both Postgres instances share the db core, and every "
            "LiteLLM container is paused while another target is measured."
        )
    add(f"- oha: `{versions.get('oha', '?')}`")
    p50_config = config.get("p50") or {}
    if p50_config.get("latencies"):
        latency_text = "/".join(str(v) for v in p50_config["latencies"])
        add(
            f"- mock: latency {latency_text} ms (p50 profile), "
            f"{config.get('mock_stream_chunks', '?')} stream chunks × "
            f"{config.get('mock_chunk_interval_ms', '?')} ms"
        )
    else:
        add(
            f"- mock: latency {config.get('mock_latency_ms', '?')} ms, "
            f"{config.get('mock_stream_chunks', '?')} stream chunks × "
            f"{config.get('mock_chunk_interval_ms', '?')} ms"
        )
    add(f"- repetitions: {config.get('repetitions', 1)} (medians shown)")
    if auth == "on":
        if litellm_info.get("mode") == "quickstart" or (
            lumewarp_info.get("mode") == "control-plane"
        ):
            add(
                "- client auth: quickstart keys (Lumewarp control-plane API key, "
                "LiteLLM virtual key)"
            )
        else:
            add("- client auth: on (`BENCH_AUTH=1`, one per-run bearer key on both gateways)")
    else:
        add("- client auth: none on both gateways (bench config)")
    add("")
    add("**Overhead** = latency through the gateway − latency direct to the mock upstream,")
    add("measured at the same offered load. Negative values are run-to-run noise.")
    add("")
    add("**Overhead is only comparable where `cmp` is `yes`**, i.e. both direct and")
    add("the target achieved ≥ 90% of the offered rate with ≤ 1% errors. Rows with")
    add("`cmp = no` are informational only. With repetitions > 1, values are medians")
    add("and overhead p99 is shown as `median [min–max]`.")
    add("")

    add("## Non-stream (`POST /v1/chat/completions`, keep-alive, fixed rate)")
    add("")
    add(
        "| rate | target | p50 ms | p90 ms | p99 ms | rps | err % | cmp | "
        "ovh p50 ms | ovh p99 ms | cpu avg/max % | PSS max MiB | flags |"
    )
    add("|---:|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---|")
    for rate, group in results.get("nonstream", {}).items():
        for target in TARGETS:
            s = group.get(target)
            if not s:
                continue
            lat = s.get("latency_ms") or {}
            ovh = s.get("overhead_ms") or {}
            cpu = s.get("cpu") or {}
            add(
                f"| {rate} | {target} | {_fmt(lat.get('p50'))} | {_fmt(lat.get('p90'))} | "
                f"{_fmt(lat.get('p99'))} | {_fmt(s.get('rps'), 0)} | "
                f"{_fmt((s.get('error_rate') or 0) * 100, 2)} | "
                f"{_cmp_text(s, target)} | {_fmt(ovh.get('p50'))} | "
                f"{_fmt_range(ovh.get('p99'), s.get('overhead_p99_min'), s.get('overhead_p99_max'))} | "
                f"{_fmt(cpu.get('avg_pct'), 1)}/{_fmt(cpu.get('max_pct'), 1)} | "
                f"{_mem_cell(cpu, s.get('mem_kind'))} | {_flag_text(s)} |"
            )
    add("")

    add("## Stream (`POST /v1/chat/completions`, SSE, fixed concurrency)")
    add("")
    add(
        "| conc | target | rps | ttft p50 ms | ttft p99 ms | total p50 ms | total p99 ms | "
        "err % | ttft ovh p50 | ttft ovh p99 | cpu avg/max % | PSS max MiB | flags |"
    )
    add("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for concurrency, group in results.get("stream", {}).items():
        for target in TARGETS:
            s = group.get(target)
            if not s:
                continue
            ttft = s.get("ttft_ms") or {}
            total = s.get("total_ms") or {}
            ovh = s.get("overhead_ms") or {}
            cpu = s.get("cpu") or {}
            add(
                f"| {concurrency} | {target} | {_fmt(s.get('rps'), 0)} | {_fmt(ttft.get('p50'))} | "
                f"{_fmt(ttft.get('p99'))} | {_fmt(total.get('p50'))} | {_fmt(total.get('p99'))} | "
                f"{_fmt((s.get('error_rate') or 0) * 100, 2)} | {_fmt(ovh.get('ttft_p50'))} | "
                f"{_fmt_range(ovh.get('ttft_p99'), s.get('overhead_ttft_p99_min'), s.get('overhead_ttft_p99_max'))} | "
                f"{_fmt(cpu.get('avg_pct'), 1)}/{_fmt(cpu.get('max_pct'), 1)} | "
                f"{_mem_cell(cpu, s.get('mem_kind'))} | {_flag_text(s)} |"
            )
    add("")
    add("Stream `rps` uses successful requests only (`ok_rps`) when sse-bench provides it.")
    add("")

    if results.get("embeddings"):
        add(f"## Embeddings (`POST /v1/embeddings`, at least {config.get('embed_bytes', '?')} bytes, `model` after `data`)")
        add("")
        add("| rate | target | p50 ms | p99 ms | rps | err % | cmp | ovh p50 ms | ovh p99 ms | cpu avg/max % | PSS max MiB | flags |")
        add("|---:|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|")
        for rate, group in results["embeddings"].items():
            for target in TARGETS:
                s = group.get(target)
                if not s:
                    continue
                lat = s.get("latency_ms") or {}
                ovh = s.get("overhead_ms") or {}
                cpu = s.get("cpu") or {}
                add(
                    f"| {rate} | {target} | {_fmt(lat.get('p50'))} | {_fmt(lat.get('p99'))} | "
                    f"{_fmt(s.get('rps'), 0)} | {_fmt((s.get('error_rate') or 0) * 100, 2)} | "
                    f"{_cmp_text(s, target)} | {_fmt(ovh.get('p50'))} | "
                    f"{_fmt_range(ovh.get('p99'), s.get('overhead_p99_min'), s.get('overhead_p99_max'))} | "
                    f"{_fmt(cpu.get('avg_pct'), 1)}/{_fmt(cpu.get('max_pct'), 1)} | "
                    f"{_mem_cell(cpu, s.get('mem_kind'))} | {_flag_text(s)} |"
                )
        add("")

    messages_info = results.get("messages") or {}
    if results.get("messages_nonstream") or results.get("messages_stream"):
        model = messages_info.get("model") or "?"
        add(f"## Messages non-stream (`POST /v1/messages`, model `{model}`, informational)")
        add("")
        add("The Anthropic Messages endpoint, where LiteLLM's Rust gateway answers")
        add("(`litellm-rust`, `LITELLM_RUST_FIRST=true`). Lumewarp passes it through to a")
        add("`vllm` upstream; `litellm` is the same image on Python. Not part of the A6 gate.")
        add("")
        add(
            "| rate | target | p50 ms | p90 ms | p99 ms | rps | err % | cmp | "
            "ovh p50 ms | ovh p99 ms | cpu avg/max % | PSS max MiB | flags |"
        )
        add("|---:|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---|")
        for rate, group in (results.get("messages_nonstream") or {}).items():
            for target in TARGETS:
                s = group.get(target)
                if not s:
                    continue
                lat = s.get("latency_ms") or {}
                ovh = s.get("overhead_ms") or {}
                cpu = s.get("cpu") or {}
                add(
                    f"| {rate} | {target} | {_fmt(lat.get('p50'))} | {_fmt(lat.get('p90'))} | "
                    f"{_fmt(lat.get('p99'))} | {_fmt(s.get('rps'), 0)} | "
                    f"{_fmt((s.get('error_rate') or 0) * 100, 2)} | "
                    f"{_cmp_text(s, target)} | {_fmt(ovh.get('p50'))} | "
                    f"{_fmt_range(ovh.get('p99'), s.get('overhead_p99_min'), s.get('overhead_p99_max'))} | "
                    f"{_fmt(cpu.get('avg_pct'), 1)}/{_fmt(cpu.get('max_pct'), 1)} | "
                    f"{_mem_cell(cpu, s.get('mem_kind'))} | {_flag_text(s)} |"
                )
        add("")
        add(f"## Messages stream (`POST /v1/messages`, SSE, model `{model}`, informational)")
        add("")
        add("TTFT is the first non-empty `content_block_delta`; the stream ends at `message_stop`.")
        add("")
        add(
            "| conc | target | rps | ttft p50 ms | ttft p99 ms | total p50 ms | total p99 ms | "
            "err % | ttft ovh p50 | ttft ovh p99 | cpu avg/max % | PSS max MiB | flags |"
        )
        add("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for concurrency, group in (results.get("messages_stream") or {}).items():
            for target in TARGETS:
                s = group.get(target)
                if not s:
                    continue
                ttft = s.get("ttft_ms") or {}
                total = s.get("total_ms") or {}
                ovh = s.get("overhead_ms") or {}
                cpu = s.get("cpu") or {}
                add(
                    f"| {concurrency} | {target} | {_fmt(s.get('rps'), 0)} | {_fmt(ttft.get('p50'))} | "
                    f"{_fmt(ttft.get('p99'))} | {_fmt(total.get('p50'))} | {_fmt(total.get('p99'))} | "
                    f"{_fmt((s.get('error_rate') or 0) * 100, 2)} | {_fmt(ovh.get('ttft_p50'))} | "
                    f"{_fmt_range(ovh.get('ttft_p99'), s.get('overhead_ttft_p99_min'), s.get('overhead_ttft_p99_max'))} | "
                    f"{_fmt(cpu.get('avg_pct'), 1)}/{_fmt(cpu.get('max_pct'), 1)} | "
                    f"{_mem_cell(cpu, s.get('mem_kind'))} | {_flag_text(s)} |"
                )
        add("")

    if results.get("rewrite"):
        add("## Response rewrite (`lumewarp-rewrite` against the fast path)")
        add("")
        add("`lumewarp-rewrite` calls the same pool under a name that differs from")
        add("`upstream_model`, so every response goes through the scanner. Delta p99 is")
        add("`lumewarp-rewrite` minus `lumewarp` per repetition, `median [min–max]`.")
        add("")
        add("| scenario | rate / conc | fast ovh p99 ms | rewrite ovh p99 ms | delta p99 ms | cmp |")
        add("|---|---:|---:|---:|---:|---|")
        for row in results["rewrite"]:
            add(
                f"| {row['scenario']} | {row['load']} | {_fmt(row.get('fast_overhead_p99_ms'))} | "
                f"{_fmt(row.get('rewrite_overhead_p99_ms'))} | "
                f"{_fmt_range(row.get('delta_p99_ms'), row.get('delta_p99_min_ms'), row.get('delta_p99_max_ms'))} | "
                f"{'yes' if row.get('comparable') else 'no'} |"
            )
        add("")

    if results.get("p50"):
        p50 = results["p50"]
        latencies = p50.get("latencies") or {}
        add(f"## p50 (low load, {p50.get('rate', 100)} RPS)")
        add("")
        add("Overhead p50 is the gate (< 0.1 ms); p90/p99 are context. Each mock")
        add("latency setting is a separate group; `cmp` is the usual comparability check.")
        add("")
        add(
            "| mock latency ms | target | p50 ms | p90 ms | p99 ms | rps | err % | cmp | "
            "ovh p50 ms | ovh p90 ms | ovh p99 ms |"
        )
        add("|---:|---|---:|---:|---:|---:|---:|---|---:|---:|---:|")
        for latency in sorted(latencies, key=lambda k: float(k)):
            group = (latencies[latency] or {}).get("targets") or {}
            for target in TARGETS:
                s = group.get(target)
                if not s:
                    continue
                lat = s.get("latency_ms") or {}
                ovh = s.get("overhead_ms") or {}
                add(
                    f"| {latency} | {target} | {_fmt(lat.get('p50'))} | {_fmt(lat.get('p90'))} | "
                    f"{_fmt(lat.get('p99'))} | {_fmt(s.get('rps'), 0)} | "
                    f"{_fmt((s.get('error_rate') or 0) * 100, 2)} | {_cmp_text(s, target)} | "
                    f"{_fmt(ovh.get('p50'))} | {_fmt(ovh.get('p90'))} | {_fmt(ovh.get('p99'))} |"
                )
        add("")

    sse50k = results.get("sse50k")
    if sse50k:
        ttft = sse50k.get("ttft_ms") or {}
        total = sse50k.get("total_ms") or {}
        cpu = sse50k.get("cpu") or {}
        memory = sse50k.get("memory") or {}
        fds = sse50k.get("fds") or {}
        kinds = sse50k.get("errors_by_kind") or {}
        kind_text = "/".join(
            str(kinds.get(kind, 0))
            for kind in ("connect", "status", "timeout", "body", "other")
        )
        # cgroup samples (container runtime) carry anon memory and no fd count;
        # proc_sampler output keeps the PSS wording unchanged.
        cgroup_mem = memory.get("kind") == "cgroup_anon"
        mem_name = "anon" if cgroup_mem else "PSS"
        fd_max_text = "n/a" if cgroup_mem and fds.get("max") is None else f"{fds.get('max')}"
        add("## 50k streams (Lumewarp, SSE, held concurrency)")
        add("")
        add("`peak open` counts streams after a 2xx `text/event-stream` header; `peak")
        add("in-flight` also counts connecting and queued attempts. `steady ttft` is measured")
        add("by short probe streams opened at a fixed rate during the hold (own client), so")
        add("it reflects TTFT at full concurrency; `ttft` falls back to all streams when")
        add("no probe ran. The run is flagged when it had errors, never established the")
        add(f"requested concurrency, or exceeded the 2 GiB {mem_name} target.")
        add("")
        add(
            "| conc | ramp s | hold s | stream s | requests | errors "
            "(connect/status/timeout/body/other) | peak open | peak in-flight | "
            "steady ttft p50 ms | steady ttft p90 ms | ttft p99 ms | total p99 ms | "
            f"cpu avg/max % | {mem_name} max MiB | fd max | flag |"
        )
        add("|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        add(
            f"| {sse50k.get('concurrency')} | {sse50k.get('ramp_secs')} | "
            f"{sse50k.get('hold_secs')} | "
            f"{_fmt((sse50k.get('stream_ms') or 0) / 1000.0, 1)} | "
            f"{sse50k.get('requests')} | {kind_text} | "
            f"{sse50k.get('peak_open_streams')} | {sse50k.get('peak_in_flight')} | "
            f"{_fmt(ttft.get('p50'))} | "
            f"{_fmt(ttft.get('p90'))} | {_fmt(ttft.get('p99'))} | "
            f"{_fmt(total.get('p99'))} | {_fmt(cpu.get('avg_pct'), 1)}/"
            f"{_fmt(cpu.get('max_pct'), 1)} | {_fmt(memory.get('max_mb'), 1)} | "
            f"{fd_max_text} | {'ok' if sse50k.get('ok') else '⚠'} |"
        )
        add("")
        add(
            f"TTFT source: `{sse50k.get('ttft_source')}`"
            + (
                f"; all-streams p99 {_fmt((sse50k.get('all_ttft_ms') or {}).get('p99'))} ms"
                if sse50k.get("ttft_source") == "steady_probe"
                else ""
            )
            + (
                f"; {sse50k.get('retries')} retry backoff(s)"
                if sse50k.get("retries")
                else ""
            )
            + "."
        )
        add("")
        phases = sse50k.get("phases") or {}
        if phases:
            add(
                "| phase | requests | errors | peak open | ttft p50 ms | ttft p99 ms | "
                "total p99 ms | duration s |"
            )
            add("|---|---:|---:|---:|---:|---:|---:|---:|")
            for name in ("ramp", "steady", "drain"):
                phase = phases.get(name) or {}
                phase_ttft = phase.get("ttft_ms") or {}
                phase_total = phase.get("total_ms") or {}
                drain = name == "drain"
                phase_peak = phase.get("peak_open_streams")
                if drain and not phase_peak:
                    phase_peak = phase.get("open_at_start")
                add(
                    f"| {name} | {phase.get('requests')} | {phase.get('errors')} | "
                    f"{phase_peak} | "
                    f"{'–' if drain else _fmt(phase_ttft.get('p50'))} | "
                    f"{'–' if drain else _fmt(phase_ttft.get('p99'))} | "
                    f"{'–' if drain else _fmt(phase_total.get('p99'))} | "
                    f"{_fmt(phase.get('duration_secs'), 1)} |"
                )
            add("")
            add("`drain` starts when the hold ends: no new streams are admitted, the streams")
            add("opened during the ramp finish, and its peak open is the established count at")
            add("the hold boundary.")
            add("")

    soak = results.get("soak")
    if soak:
        memory = soak.get("memory") or {}
        fds = soak.get("fds") or {}
        add("## Soak (Lumewarp, fixed rate)")
        add("")
        cgroup_mem = memory.get("kind") == "cgroup_anon"
        if cgroup_mem:
            add("Memory is the container cgroup's `anon` (memory.stat, no page cache); slopes are")
            add("least-squares fits in MB/h. fd counts are not available for containers.")
        else:
            add("Memory is PSS over the process tree; slopes are least-squares fits in MB/h.")
        add("The flag fires when the last-75% slope exceeds the configured threshold.")
        add("")
        add(
            "| target | rate | duration s | rps | err % | mem start MiB | mem end MiB | "
            "mem max MiB | slope MB/h | slope last 75% MB/h | threshold MB/h | flag | fd start/end/max |"
        )
        add("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|")
        fd_text = (
            f"{fds.get('start')}/{fds.get('end')}/{fds.get('max')}"
            if fds.get("max") is not None
            else ("n/a" if cgroup_mem else "–")
        )
        add(
            f"| {soak.get('target')} | {soak.get('rate')} | {soak.get('duration_secs')} | "
            f"{_fmt(soak.get('rps'), 0)} | {_fmt((soak.get('error_rate') or 0) * 100, 2)} | "
            f"{_fmt(memory.get('start_mb'), 1)} | {_fmt(memory.get('end_mb'), 1)} | "
            f"{_fmt(memory.get('max_mb'), 1)} | {_fmt(memory.get('slope_mb_h'), 2)} | "
            f"{_fmt(memory.get('slope_last_75pct_mb_h'), 2)} | "
            f"{_fmt(memory.get('threshold_mb_h'), 2)} | {_fmt(memory.get('flag'))} | {fd_text} |"
        )
        add("")

    add("## A6 gate (overhead p99, non-stream)")
    add("")
    add("A6 is judged at **1000 RPS**; other rates are informational. A row passes only")
    add("if the p99-overhead thresholds hold, Lumewarp and direct both held the offered")
    add("rate without saturation, and Lumewarp's error rate is ≤ 1%.")
    add("")
    add("| rate | role | lumewarp ovh p99 ms | litellm ovh p99 ms | ratio lw/ll | pass | reasons |")
    add("|---:|---|---:|---:|---:|---|---|")
    for rate, a6 in results.get("a6", {}).items():
        role = "gate" if a6.get("judged_at_1000_rps") else "info"
        reasons = "; ".join(a6.get("reasons") or []) or "–"
        add(
            f"| {rate} | {role} | {_fmt(a6.get('lumewarp_p99_overhead_ms'))} | "
            f"{_fmt(a6.get('litellm_p99_overhead_ms'))} | "
            f"{_fmt(a6.get('ratio_lumewarp_over_litellm'), 3)} | "
            f"{_fmt(a6.get('pass'))} | {reasons} |"
        )
    add("")

    flags = results.get("flags") or []
    add("## Saturation flags")
    add("")
    if flags:
        for flag in flags:
            add(f"- `{flag['scenario']}`: {'; '.join(flag['reasons'])}")
        add("")
        add("A flag means the target could not hold the offered load; it does not abort the run.")
    else:
        add("None: every target held the offered load with < 1% errors.")
    add("")

    add("## Machine")
    add("")
    add("```")
    add(f"nproc        {machine.get('nproc', '?')}")
    add(f"cpu          {machine.get('cpu_model', '?')}")
    add(f"kernel       {machine.get('kernel', '?')}")
    add(f"os           {machine.get('os', '?')}")
    add(f"memory       {machine.get('mem_total_mb', '?')} MiB")
    cpusets = machine.get("cpusets") or {}
    if not cpusets:
        add("cpusets      – (not recorded by this run)")
    elif cpusets.get("mode") == "on":
        add(
            f"cpusets      gateway {cpusets.get('gateway')}, upstream {cpusets.get('upstream')}, "
            f"load {cpusets.get('load')}, db {cpusets.get('db')}"
        )
    else:
        add("cpusets      disabled (all processes share the machine)")
    add(f"fingerprint  {machine.get('machine_fingerprint', '?')}")
    add(f"governor     {machine.get('governor') or '–'}")
    add(f"lumewarp git {git.get('describe') or git.get('sha') or '?'}")
    add(f"litellm      {versions.get('litellm', '?')}")
    add(f"oha          {versions.get('oha', '?')}")
    add(f"python       {versions.get('python', '?')}")
    add(f"repetitions  {config.get('repetitions', 1)}")
    add("```")
    add("")
    add(
        f"Raw oha / sse-bench JSON and per-scenario `/proc` samples are in this "
        f"directory (`{meta.get('run_id', '?')}/`)."
    )
    add("")
    return "\n".join(lines)


def write_outputs(run_dir: Path, results: dict[str, Any]) -> tuple[Path, Path]:
    results_path = run_dir / "results.json"
    summary_path = run_dir / "summary.md"
    results_path.write_text(json.dumps(results, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    summary_path.write_text(render_summary(results), encoding="utf-8")
    return results_path, summary_path


# --------------------------------------------------------------------------- #
# Self-test
# --------------------------------------------------------------------------- #


def _oha_doc(
    p50: float,
    p90: float,
    p99: float,
    rps: float,
    statuses: dict[str, int],
    errors: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "latencyPercentiles": {"p50": p50 / 1000, "p90": p90 / 1000, "p99": p99 / 1000},
        "metrics": {
            "requests_per_sec": rps,
            "latency_ms": {"mean": p50, "max": p99, "p50": p50, "p99": p99},
        },
        "statusCodeDistribution": statuses,
        "errorDistribution": errors or {},
    }


def _sse_doc(
    ttft_p50: float,
    ttft_p99: float,
    total_p50: float,
    total_p99: float,
    rps: float | None,
    requests: int,
    errors: int,
    ok_rps: float | None = None,
) -> dict[str, Any]:
    doc = {
        "requests": requests,
        "errors": errors,
        "ttft_ms": {"p50": ttft_p50, "p90": ttft_p50, "p99": ttft_p99, "max": ttft_p99},
        "total_ms": {"p50": total_p50, "p90": total_p50, "p99": total_p99, "max": total_p99},
    }
    if rps is not None:
        doc["rps"] = rps
    if ok_rps is not None:
        doc["ok_rps"] = ok_rps
    return doc


def _write_cpu(path: Path, cpu_values: list[float], pss_kb: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        fh.write("elapsed_s,cpu_pct,pss_kb,nprocs\n")
        for i, cpu in enumerate(cpu_values):
            fh.write(f"{i + 1}.0,{cpu},{pss_kb},1\n")


def _write_case(
    run_dir: Path,
    cases: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Write raw files + manifest entries; returns the manifest."""
    manifest: list[dict[str, Any]] = []
    for case in cases:
        raw_path = run_dir / case["raw"]
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(json.dumps(case["doc"]), encoding="utf-8")
        _write_cpu(run_dir / case["cpu"], case["cpu_values"], case["pss_kb"])
        entry: dict[str, Any] = {
            "kind": case["kind"],
            "target": case["target"],
            "repetition": case["repetition"],
            "duration_secs": case.get("duration_secs", 15),
            "raw": case["raw"],
            "cpu": case["cpu"],
        }
        if case["kind"] in ("nonstream", "messages_nonstream"):
            entry["rate"] = case["key"]
            entry["connections"] = case.get("connections", 64)
        else:
            entry["concurrency"] = case["key"]
        manifest.append(entry)
    (run_dir / "scenarios.jsonl").write_text(
        "\n".join(json.dumps(e) for e in manifest) + "\n", encoding="utf-8"
    )
    return manifest


SELFTEST_META: dict[str, Any] = {
    "run_id": "selftest",
    "profile": "quick",
    "machine": {
        "nproc": 4,
        "cpu_model": "Synthetic CPU @ 1GHz",
        "kernel": "0.0-selftest",
        "os": "selftest",
        "mem_total_mb": 1024,
    },
    "versions": {"litellm": "1.106.2", "oha": "oha 1.16.0", "python": "3.12.0"},
    "git": {"sha": "deadbee", "describe": "deadbee-dirty"},
    "config": {
        "mock_latency_ms": 50,
        "mock_stream_chunks": 20,
        "mock_chunk_interval_ms": 10,
        "repetitions": 3,
    },
}


def _selftest_main_case() -> int:
    """Three repetitions + a 404-free scenario set; checks medians/min/max."""
    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        assert condition, label
        assertions += 1

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-") as tmp:
        run_dir = Path(tmp)
        cases: list[dict[str, Any]] = []
        # Non-stream: direct is stable; Lumewarp p50/p99 vary slightly across
        # reps; LiteLLM is saturated in every rep (880 rps + 200x500).
        for rep in (1, 2, 3):
            cases.append(
                {
                    "kind": "nonstream",
                    "target": "direct",
                    "key": 1000,
                    "repetition": rep,
                    "raw": f"nonstream/direct/rate-1000.rep{rep}.json",
                    "cpu": f"nonstream/direct/rate-1000.rep{rep}.cpu.csv",
                    "doc": _oha_doc(
                        50.0, 50.5, 51.0, 1000.0 if rep != 2 else 999.0,
                        {"200": 15000}, {"aborted due to deadline": 3},
                    ),
                    "cpu_values": [10.0, 12.0, 13.0],
                    "pss_kb": 40 * 1024,
                }
            )
            lw_p50 = {1: 51.0, 2: 51.4, 3: 51.6}[rep]
            lw_p99 = {1: 51.7, 2: 51.9, 3: 52.1}[rep]
            cases.append(
                {
                    "kind": "nonstream",
                    "target": "lumewarp",
                    "key": 1000,
                    "repetition": rep,
                    "raw": f"nonstream/lumewarp/rate-1000.rep{rep}.json",
                    "cpu": f"nonstream/lumewarp/rate-1000.rep{rep}.cpu.csv",
                    "doc": _oha_doc(lw_p50, 51.2, lw_p99, 1000.0, {"200": 15000}),
                    "cpu_values": {1: [30.0, 55.0], 2: [32.0, 60.0], 3: [30.0, 50.0]}[rep],
                    "pss_kb": 30 * 1024,
                }
            )
            cases.append(
                {
                    "kind": "nonstream",
                    "target": "litellm",
                    "key": 1000,
                    "repetition": rep,
                    "raw": f"nonstream/litellm/rate-1000.rep{rep}.json",
                    "cpu": f"nonstream/litellm/rate-1000.rep{rep}.cpu.csv",
                    "doc": _oha_doc(
                        55.0, 60.0, 120.0, 880.0,
                        {"200": 13200, "500": 200}, {"aborted due to deadline": 12},
                    ),
                    "cpu_values": [400.0, 900.0],
                    "pss_kb": 900 * 1024,
                }
            )
            # Stream: direct/lumewarp succeed; litellm has 1.5% errors. `ok_rps`
            # is present for direct/lumewarp to exercise the preference.
            cases.append(
                {
                    "kind": "stream",
                    "target": "direct",
                    "key": 100,
                    "repetition": rep,
                    "raw": f"stream/direct/c100.rep{rep}.json",
                    "cpu": f"stream/direct/c100.rep{rep}.cpu.csv",
                    "doc": _sse_doc(51.0, 53.0, 200.0, 210.0, 480.0, 7500, 0, ok_rps=505.0),
                    "cpu_values": [10.0, 20.0],
                    "pss_kb": 40 * 1024,
                }
            )
            cases.append(
                {
                    "kind": "stream",
                    "target": "lumewarp",
                    "key": 100,
                    "repetition": rep,
                    "raw": f"stream/lumewarp/c100.rep{rep}.json",
                    "cpu": f"stream/lumewarp/c100.rep{rep}.cpu.csv",
                    "doc": _sse_doc(52.0, 56.0, 201.0, 220.0, 400.0, 7400, 0, ok_rps=495.0),
                    "cpu_values": [25.0, 40.0],
                    "pss_kb": 30 * 1024,
                }
            )
            cases.append(
                {
                    "kind": "stream",
                    "target": "litellm",
                    "key": 100,
                    "repetition": rep,
                    "raw": f"stream/litellm/c100.rep{rep}.json",
                    "cpu": f"stream/litellm/c100.rep{rep}.cpu.csv",
                    "doc": _sse_doc(60.0, 90.0, 210.0, 400.0, 400.0, 6000, 90),
                    "cpu_values": [200.0, 500.0],
                    "pss_kb": 800 * 1024,
                }
            )

        manifest = _write_case(run_dir, cases)
        results = build_results(run_dir, SELFTEST_META, manifest)

        direct = results["nonstream"]["1000"]["direct"]
        lumewarp = results["nonstream"]["1000"]["lumewarp"]
        litellm = results["nonstream"]["1000"]["litellm"]

        check(lumewarp["repetitions"] == 3, "3 repetitions aggregated")
        check(direct["latency_ms"]["p50"] == 50.0, "direct p50 parsed from seconds")
        check(lumewarp["latency_ms"]["p50"] == 51.4, "median lumewarp p50 across reps")
        check(lumewarp["latency_ms"]["p99"] == 51.9, "median lumewarp p99 across reps")
        check(lumewarp["overhead_ms"]["p50"] == 1.4, "median p50 overhead")
        check(lumewarp["overhead_ms"]["p99"] == 0.9, "median p99 overhead")
        check(lumewarp["overhead_p99_min"] == 0.7, "p99 overhead min")
        check(lumewarp["overhead_p99_max"] == 1.1, "p99 overhead max")
        check(lumewarp["saturated"] is False, "lumewarp not saturated")
        check(lumewarp["saturated_repetitions"] == 0, "no saturated lumewarp reps")
        check(lumewarp["overhead_comparable"] is True, "lumewarp row comparable")
        # 200x500 out of 13400 responses + 12 deadline aborts: deadline aborts
        # are reported but excluded from the error rate.
        check(litellm["error_rate"] == round(200 / 13400, 6), "litellm error rate excludes deadline aborts")
        check(litellm["deadline_aborts"] == 12, "deadline aborts reported")
        check(litellm["saturated"] is True, "litellm saturated by low rps and errors")
        check(litellm["saturated_repetitions"] == 3, "all litellm reps saturated")
        check(len(litellm["saturation_reasons"]) == 2, "two aggregated saturation reasons")
        check(litellm["overhead_comparable"] is False, "saturated litellm row not comparable")
        check(lumewarp["cpu"]["avg_pct"] == 42.5, "median cpu average from csv")
        check(lumewarp["cpu"]["max_pct"] == 55.0, "median cpu max from csv")
        check(lumewarp["cpu"]["max_mem_mb"] == 30.0, "median PSS max in MiB")
        check(lumewarp["mem_kind"] == "pss", "memory labelled PSS")
        check(results["a6"]["1000"]["pass"] is True, "A6 passes in synthetic data")
        check(
            abs(results["a6"]["1000"]["ratio_lumewarp_over_litellm"] - 0.9 / 69.0) < 1e-3,
            "A6 ratio",
        )
        check(results["a6"]["1000"]["judged_at_1000_rps"] is True, "A6 judged at 1k")
        check(results["a6"]["1000"]["reasons"] == [], "A6 pass has no reasons")
        check(results["p50"] == {}, "no p50 section without p50 entries")
        check(results["soak"] is None, "no soak section without a soak entry")

        lw_stream = results["stream"]["100"]["lumewarp"]
        check(lw_stream["rps"] == 495.0, "stream rps prefers ok_rps")
        check(lw_stream["cpu"]["avg_pct"] == 32.5, "stream cpu average")
        check(results["stream"]["100"]["direct"]["rps"] == 505.0, "direct stream ok_rps")
        check(results["stream"]["100"]["litellm"]["saturated"] is True, "stream error saturation flag")
        check(lw_stream["overhead_ms"]["ttft_p99"] == 3.0, "stream ttft overhead")
        check(lw_stream["overhead_comparable"] is True, "stream row comparable")
        check(
            [f["scenario"] for f in results["flags"]]
            == ["nonstream/1000/litellm", "stream/100/litellm"],
            "flag list",
        )

        results_path, summary_path = write_outputs(run_dir, results)
        check(results_path.is_file() and summary_path.is_file(), "outputs written")
        summary = summary_path.read_text(encoding="utf-8")
        for needle in (
            "| 1000 | lumewarp | 51.40 |",
            "0.90 [0.70–1.10]",
            "PSS max MiB",
            "`nonstream/1000/litellm`",
            "3/3 repetitions: error rate 1.49%",
            "Synthetic CPU @ 1GHz",
            "litellm: `1.106.2`",
            "| 1000 | gate |",
        ):
            check(needle in summary, f"summary contains {needle!r}")
    return assertions


def _selftest_messages() -> int:
    """Messages kinds: four targets, own sections, no effect on A6."""
    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        assert condition, label
        assertions += 1

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-messages-") as tmp:
        run_dir = Path(tmp)
        nonstream_p99 = {"direct": 51.0, "lumewarp": 51.3, "litellm": 900.0, "litellm-rust": 52.8}
        nonstream_rps = {"direct": 1000.0, "lumewarp": 1000.0, "litellm": 300.0, "litellm-rust": 1000.0}
        ttft_p99 = {"direct": 52.0, "lumewarp": 52.2, "litellm": 400.0, "litellm-rust": 53.5}
        cases: list[dict[str, Any]] = []
        for target in ("direct", "lumewarp", "litellm", "litellm-rust"):
            cases.append(
                {
                    "kind": "messages_nonstream",
                    "target": target,
                    "key": 1000,
                    "repetition": 1,
                    "raw": f"messages-nonstream/{target}/rate-1000.rep1.json",
                    "cpu": f"messages-nonstream/{target}/rate-1000.rep1.cpu.csv",
                    "doc": _oha_doc(50.0, 50.5, nonstream_p99[target], nonstream_rps[target], {"200": 15000}),
                    "cpu_values": [10.0, 12.0],
                    "pss_kb": 40 * 1024,
                }
            )
            cases.append(
                {
                    "kind": "messages_stream",
                    "target": target,
                    "key": 100,
                    "repetition": 1,
                    "raw": f"messages-stream/{target}/c100.rep1.json",
                    "cpu": f"messages-stream/{target}/c100.rep1.cpu.csv",
                    "doc": _sse_doc(51.0, ttft_p99[target], 260.0, 270.0, 370.0, 5000, 0),
                    "cpu_values": [10.0, 12.0],
                    "pss_kb": 40 * 1024,
                }
            )
        manifest = _write_case(run_dir, cases)
        (run_dir / "messages-run.json").write_text(
            json.dumps(
                {
                    "ran": True,
                    "model": "claude-sonnet-4-5",
                    "rates": [1000],
                    "stream_concurrencies": [100],
                    "litellm_rust": {
                        "env": "LITELLM_RUST_FIRST=true",
                        "config": "bench/litellm/config-rust.yaml",
                        "spend_logs": 20000,
                        "gateway_header": "rust",
                    },
                }
            ),
            encoding="utf-8",
        )
        results = build_results(
            run_dir,
            {**SELFTEST_META, "config": {**SELFTEST_META["config"], "repetitions": 1}},
            manifest,
        )
        group = results["messages_nonstream"]["1000"]
        check(set(group) == {"direct", "lumewarp", "litellm", "litellm-rust"}, "four messages targets")
        check(group["litellm-rust"]["overhead_ms"]["p99"] == 1.8, "litellm-rust overhead p99")
        check(group["litellm-rust"]["overhead_comparable"] is True, "litellm-rust comparable")
        check(group["litellm"]["overhead_comparable"] is False, "saturated litellm not comparable")
        check(
            any(f["scenario"] == "messages-nonstream/1000/litellm" for f in results["flags"]),
            "messages saturation flag is labelled",
        )
        stream = results["messages_stream"]["100"]
        check(stream["litellm-rust"]["overhead_ms"]["ttft_p99"] == 1.5, "litellm-rust ttft overhead")
        check(results["nonstream"] == {} and results["a6"] == {}, "messages rows stay out of A6")
        summary = render_summary(results)
        check("## Messages non-stream (`POST /v1/messages`" in summary, "messages section")
        check("| 1000 | litellm-rust |" in summary, "litellm-rust row")
        check("## Messages stream" in summary, "messages stream section")
        check("`LITELLM_RUST_FIRST=true`" in summary and "20000 spend rows" in summary, "rust header line")
    return assertions


def _selftest_a6_404() -> int:
    """Lumewarp returning 404 for every request must fail A6."""
    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        assert condition, label
        assertions += 1

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-404-") as tmp:
        run_dir = Path(tmp)
        cases = [
            {
                "kind": "nonstream",
                "target": "direct",
                "key": 1000,
                "repetition": 1,
                "raw": "nonstream/direct/rate-1000.rep1.json",
                "cpu": "nonstream/direct/rate-1000.rep1.cpu.csv",
                "doc": _oha_doc(50.0, 50.5, 51.0, 1000.0, {"200": 15000}),
                "cpu_values": [10.0, 12.0],
                "pss_kb": 40 * 1024,
            },
            {
                "kind": "nonstream",
                "target": "lumewarp",
                "key": 1000,
                "repetition": 1,
                "raw": "nonstream/lumewarp/rate-1000.rep1.json",
                "cpu": "nonstream/lumewarp/rate-1000.rep1.cpu.csv",
                # Every request is a fast 404: low latency, negative-ish
                # overhead, 100% error rate. Must not pass A6.
                "doc": _oha_doc(50.5, 50.6, 50.7, 1000.0, {"404": 15000}),
                "cpu_values": [5.0, 6.0],
                "pss_kb": 10 * 1024,
            },
            {
                "kind": "nonstream",
                "target": "litellm",
                "key": 1000,
                "repetition": 1,
                "raw": "nonstream/litellm/rate-1000.rep1.json",
                "cpu": "nonstream/litellm/rate-1000.rep1.cpu.csv",
                "doc": _oha_doc(55.0, 60.0, 120.0, 1000.0, {"200": 15000}),
                "cpu_values": [400.0, 900.0],
                "pss_kb": 900 * 1024,
            },
        ]
        manifest = _write_case(run_dir, cases)
        results = build_results(run_dir, {**SELFTEST_META, "config": {**SELFTEST_META["config"], "repetitions": 1}}, manifest)
        lw = results["nonstream"]["1000"]["lumewarp"]
        a6 = results["a6"]["1000"]
        check(lw["error_rate"] == 1.0, "404 error rate is 100%")
        check(lw["overhead_ms"]["p99"] < 1.0, "404 overhead p99 above threshold would pass old gate")
        check(lw["saturated"] is True, "404 lumewarp is saturated")
        check(lw["overhead_comparable"] is False, "404 row not comparable")
        check(a6["pass"] is False, "A6 fails on all-404 lumewarp")
        check(any("error rate" in reason for reason in a6["reasons"]), "A6 reason mentions error rate")
        check(a6["lumewarp_error_rate"] == 1.0, "A6 records lumewarp error rate")
    return assertions


def _selftest_rewrite() -> int:
    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        if not condition:
            raise AssertionError(label)
        assertions += 1

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-rewrite-") as tmp:
        run_dir = Path(tmp)
        manifest: list[dict[str, Any]] = []
        latency = {
            ("nonstream", "direct"): 50.0,
            ("nonstream", "lumewarp"): 50.2,
            ("nonstream", "lumewarp-rewrite"): 50.5,
            ("embeddings", "direct"): 60.0,
            ("embeddings", "lumewarp"): 62.0,
            ("embeddings", "lumewarp-rewrite"): 66.0,
        }
        for (kind, target), p99 in latency.items():
            rate = 1000 if kind == "nonstream" else 50
            for rep in (1, 2):
                raw = f"{kind}/{target}/rate-{rate}.rep{rep}.json"
                cpu = f"{kind}/{target}/rate-{rate}.rep{rep}.cpu.csv"
                (run_dir / raw).parent.mkdir(parents=True, exist_ok=True)
                (run_dir / raw).write_text(
                    json.dumps(_oha_doc(p99 - 1, p99 - 0.5, p99 + rep / 10, rate, {"200": rate * 15})),
                    encoding="utf-8",
                )
                _write_cpu(run_dir / cpu, [10.0, 20.0], 1024)
                manifest.append(
                    {
                        "kind": kind,
                        "target": target,
                        "rate": rate,
                        "repetition": rep,
                        "connections": 64,
                        "duration_secs": 15,
                        "raw": raw,
                        "cpu": cpu,
                    }
                )
        results = build_results(run_dir, {"config": {"embed_bytes": 3145728}}, manifest)
        rows = {row["scenario"]: row for row in results["rewrite"]}
        check(set(rows) == {"non-stream", "embeddings"}, "one row per scenario with both targets")
        check(rows["non-stream"]["delta_p99_ms"] == 0.3, "paired delta p99")
        check(rows["embeddings"]["delta_p99_ms"] == 4.0, "embeddings delta p99")
        check(rows["embeddings"]["fast_overhead_p99_ms"] == 2.0, "fast path overhead")
        check(rows["embeddings"]["rewrite_overhead_p99_ms"] == 6.0, "rewrite overhead")
        check(results["a6"]["1000"]["lumewarp_p99_overhead_ms"] == 0.2, "A6 stays on the fast path")
        summary = render_summary(results)
        check("## Response rewrite" in summary, "rewrite section rendered")
        check("## Embeddings" in summary, "embeddings section rendered")
        check("3145728 bytes" in summary, "embeddings size shown")
        empty = build_results(run_dir, {}, [e for e in manifest if e["target"] != "lumewarp-rewrite"])
        check(empty["rewrite"] == [], "no rewrite target, no rows")
    return assertions


def _write_cpu_v2(path: Path, mem_kb: list[int], fds: list[int], step_s: int = 360) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        fh.write("elapsed_s,cpu_pct,pss_kb,nprocs,fd_count\n")
        for i, (mem, fd) in enumerate(zip(mem_kb, fds)):
            fh.write(f"{i * step_s}.0,10.0,{mem},1,{fd}\n")


def _selftest_p50_soak() -> int:
    """p50 groups by mock latency; the soak slope flags only above the threshold."""
    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        if not condition:
            raise AssertionError(label)
        assertions += 1

    def soak_case(
        tmp: str, rising: bool = False, memories: list[int] | None = None
    ) -> dict[str, Any]:
        run_dir = Path(tmp)
        manifest: list[dict[str, Any]] = []
        for latency, overhead in ((0, 0.02), (50, 0.05)):
            for rep in (1, 2, 3):
                for target, p50_extra, p90_extra, p99_extra in (
                    ("direct", 0.0, 0.0, 0.0),
                    ("lumewarp", overhead, 0.1, 0.2),
                ):
                    raw = f"p50/lat-{latency}/{target}/rate-100.rep{rep}.json"
                    cpu = f"p50/lat-{latency}/{target}/rate-100.rep{rep}.cpu.csv"
                    (run_dir / raw).parent.mkdir(parents=True, exist_ok=True)
                    (run_dir / raw).write_text(
                        json.dumps(
                            _oha_doc(
                                50.0 + p50_extra,
                                50.2 + p90_extra,
                                50.4 + p99_extra,
                                100.0,
                                {"200": 6000},
                            )
                        ),
                        encoding="utf-8",
                    )
                    _write_cpu(run_dir / cpu, [10.0, 12.0], 20 * 1024)
                    manifest.append(
                        {
                            "kind": "p50",
                            "target": target,
                            "rate": 100,
                            "repetition": rep,
                            "connections": 64,
                            "mock_latency_ms": latency,
                            "duration_secs": 60,
                            "raw": raw,
                            "cpu": cpu,
                        }
                    )
        if memories is None:
            memories = [
                round((1000 + (10 * i / 10 if rising else 0)) * 1024) for i in range(11)
            ]
        fds = [100 + i for i in range(11)]
        soak_cpu = "soak/lumewarp.cpu.csv"
        _write_cpu_v2(run_dir / soak_cpu, memories, fds)
        Path(str(run_dir / soak_cpu) + ".meta.json").write_text(
            json.dumps({"pid": 1, "nofile_soft": 1048576, "nofile_hard": 1048576}),
            encoding="utf-8",
        )
        (run_dir / "soak/lumewarp.json").write_text(
            json.dumps(_oha_doc(50.0, 51.0, 52.0, 1000.0, {"200": 3600000})),
            encoding="utf-8",
        )
        manifest.append(
            {
                "kind": "soak",
                "target": "lumewarp",
                "rate": 1000,
                "repetition": 1,
                "duration_secs": 3600,
                "raw": "soak/lumewarp.json",
                "cpu": soak_cpu,
            }
        )
        return build_results(run_dir, {"config": {"soak": {"max_slope_mb_h": 5}}}, manifest)

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-p50-") as tmp:
        results = soak_case(tmp, rising=True)
        p50 = results["p50"]
        check(p50["rate"] == 100, "p50 rate")
        check(p50["repetitions"] == 3, "p50 repetitions")
        check(sorted(p50["latencies"]) == ["0", "50"], "p50 groups by latency")
        lw0 = p50["latencies"]["0"]["targets"]["lumewarp"]
        lw50 = p50["latencies"]["50"]["targets"]["lumewarp"]
        check(lw0["overhead_ms"]["p50"] == 0.02, "latency 0 p50 overhead")
        check(lw0["overhead_ms"]["p90"] == 0.1, "latency 0 p90 overhead")
        check(lw0["overhead_ms"]["p99"] == 0.2, "latency 0 p99 overhead")
        check(lw50["overhead_ms"]["p50"] == 0.05, "latency 50 p50 overhead")
        check(lw0["overhead_comparable"] is True, "p50 row comparable")

        soak = results["soak"]
        check(soak["target"] == "lumewarp", "soak target")
        check(soak["memory"]["kind"] == "pss", "soak memory kind")
        check(soak["memory"]["start_mb"] == 1000.0, "soak start memory")
        check(soak["memory"]["end_mb"] == 1010.0, "soak end memory")
        check(soak["memory"]["max_mb"] == 1010.0, "soak max memory")
        check(abs(soak["memory"]["slope_mb_h"] - 10.0) < 0.01, "soak whole slope 10 MB/h")
        check(
            abs(soak["memory"]["slope_last_75pct_mb_h"] - 10.0) < 0.01,
            "soak last-75% slope 10 MB/h",
        )
        check(soak["memory"]["threshold_mb_h"] == 5.0, "soak threshold from meta")
        check(soak["memory"]["flag"] is True, "soak flags above threshold")
        check(soak["fds"] == {"start": 100, "end": 110, "max": 110}, "soak fd stats")
        check(soak["nofile"] == {"soft": 1048576, "hard": 1048576}, "soak nofile sidecar")
        check(any(f["scenario"] == "soak" for f in results["flags"]), "soak flag listed")

        summary = render_summary(results)
        check("## p50" in summary, "p50 section rendered")
        check("| 0 | lumewarp | 50.02 |" in summary, "p50 row rendered")
        check("## Soak" in summary, "soak section rendered")
        check("slope last 75% MB/h" in summary, "soak slope column rendered")
        check("`soak`" in summary, "soak flag rendered")

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-soak-flat-") as tmp:
        results = soak_case(tmp, rising=False)
        soak = results["soak"]
        check(soak["memory"]["slope_mb_h"] == 0.0, "flat soak whole slope 0")
        check(soak["memory"]["slope_last_75pct_mb_h"] == 0.0, "flat soak last slope 0")
        check(soak["memory"]["flag"] is False, "flat soak not flagged")
        check(not any(f["scenario"] == "soak" for f in results["flags"]), "no soak flag")

    # Pin the window: flat for the first 25% and then rising must be fitted on
    # the rise (last 75%), while the reverse (early rise then flat) must not be
    # flagged. A last-quarter window would miss the first case and a first-25%
    # window would flag the second.
    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-soak-late-") as tmp:
        late = [1000 * 1024] * 3 + [round((1000 + (i - 2) * 5) * 1024) for i in range(3, 11)]
        results = soak_case(tmp, memories=late)
        soak = results["soak"]
        check(
            soak["memory"]["slope_last_75pct_mb_h"] > 5.0,
            "late rise is fitted over the last 75%",
        )
        check(soak["memory"]["flag"] is True, "late rise is flagged")
    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-soak-early-") as tmp:
        early = [round((1000 + i * 5) * 1024) for i in range(3)] + [1010 * 1024] * 8
        results = soak_case(tmp, memories=early)
        soak = results["soak"]
        check(
            abs(soak["memory"]["slope_last_75pct_mb_h"] or 0.0) < 0.01,
            "early rise leaves the last 75% flat",
        )
        check(soak["memory"]["flag"] is False, "early rise is not flagged")
    return assertions


def _selftest_sse50k() -> int:
    """sse50k phases, error/concurrency flags and the engine sidecars."""
    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        if not condition:
            raise AssertionError(label)
        assertions += 1

    def run_case(
        tmp: str, errors: int, peak: int, concurrency: int, mem_mb: int = 100, in_flight: int | None = None
    ) -> dict[str, Any]:
        run_dir = Path(tmp)
        raw = {
            "requests": 1000 + errors,
            "errors": errors,
            "errors_by_kind": {
                "connect": 0,
                "status": errors,
                "timeout": 0,
                "body": 0,
                "other": 0,
            },
            "peak_open_streams": peak,
            "peak_in_flight": in_flight if in_flight is not None else peak,
            "retries": 3,
            "ttft_ms": {"p50": 10.0, "p90": 11.0, "p99": 12.0, "max": 13.0},
            "total_ms": {"p50": 100.0, "p90": 110.0, "p99": 120.0, "max": 130.0},
            "steady_ttft": {
                "requests": 200,
                "errors": 0,
                "rps": 20.0,
                "duration_secs": 30.0,
                "ttft_ms": {"p50": 6.0, "p90": 7.0, "p99": 8.0, "max": 9.0},
            },
            "phases": {
                "ramp": {
                    "requests": 400,
                    "errors": errors,
                    "errors_by_kind": {"connect": 0, "status": errors, "timeout": 0, "body": 0, "other": 0},
                    "ttft_ms": {"p50": 20.0, "p90": 21.0, "p99": 22.0, "max": 23.0},
                    "total_ms": {"p50": 100.0, "p90": 110.0, "p99": 120.0, "max": 130.0},
                    "peak_open_streams": max(peak - 1, 0),
                    "duration_secs": 20.0,
                    "rps": 20.0,
                },
                "steady": {
                    "requests": 600,
                    "errors": 0,
                    "errors_by_kind": {"connect": 0, "status": 0, "timeout": 0, "body": 0, "other": 0},
                    "ttft_ms": {"p50": 10.0, "p90": 11.0, "p99": 12.0, "max": 13.0},
                    "total_ms": {"p50": 100.0, "p90": 110.0, "p99": 120.0, "max": 130.0},
                    "peak_open_streams": peak,
                    "duration_secs": 30.0,
                    "rps": 20.0,
                },
                "drain": {
                    "requests": 0,
                    "errors": 0,
                    "errors_by_kind": {"connect": 0, "status": 0, "timeout": 0, "body": 0, "other": 0},
                    "ttft_ms": {"p50": 0.0, "p90": 0.0, "p99": 0.0, "max": 0.0},
                    "total_ms": {"p50": 0.0, "p90": 0.0, "p99": 0.0, "max": 0.0},
                    "peak_open_streams": 0,
                    "open_at_start": peak,
                    "duration_secs": 10.0,
                    "rps": 0.0,
                },
            },
        }
        (run_dir / "sse50k").mkdir(parents=True, exist_ok=True)
        (run_dir / "sse50k/lumewarp.json").write_text(json.dumps(raw), encoding="utf-8")
        _write_cpu_v2(
            run_dir / "sse50k/lumewarp.cpu.csv",
            [mem_mb * 1024] * 5,
            [1000, 3000, 2000, 1500, 1000],
        )
        manifest = [
            {
                "kind": "sse50k",
                "target": "lumewarp",
                "concurrency": concurrency,
                "ramp_secs": 20,
                "hold_secs": 30,
                "stream_ms": 50000,
                "source_ips": ["127.0.0.2", "127.0.0.3"],
                "raw": "sse50k/lumewarp.json",
                "cpu": "sse50k/lumewarp.cpu.csv",
            }
        ]
        return build_results(run_dir, {"profile": "sse50k"}, manifest)

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-sse50k-") as tmp:
        results = run_case(tmp, errors=0, peak=10000, concurrency=10000, in_flight=10050)
        section = results["sse50k"]
        check(section["peak_open_streams"] == 10000, "sse50k peak")
        check(section["peak_in_flight"] == 10050, "sse50k in-flight peak kept")
        check(section["retries"] == 3, "sse50k retries")
        check(section["ok"] is True, "healthy sse50k is ok")
        check(section["ttft_source"] == "steady_probe", "sse50k uses the hold probe")
        check(section["ttft_ms"]["p99"] == 8.0, "steady probe p99 is the sse50k TTFT")
        check(section["all_ttft_ms"]["p99"] == 12.0, "all-streams TTFT kept as context")
        check(section["phases"]["steady"]["ttft_ms"]["p99"] == 12.0, "phase p99")
        check(section["phases"]["drain"]["duration_secs"] == 10.0, "drain phase duration")
        check(section["phases"]["drain"]["open_at_start"] == 10000, "drain population")
        check(section["fds"]["max"] == 3000, "sse50k fd max")
        check(section["memory"]["max_mb"] == 100.0, "sse50k pss max")
        check(section["memory"]["target_mb"] == 2048, "sse50k memory target")
        check(section["errors_by_kind"]["status"] == 0, "sse50k error kinds")
        check(not any(f["scenario"] == "sse50k" for f in results["flags"]), "no sse50k flag")
        summary = render_summary(results)
        check("## 50k streams" in summary, "sse50k section rendered")
        check("| 10000 | 20 | 30 | 50.0 |" in summary, "sse50k row rendered")
        check("| 10000 | 10050 |" in summary, "sse50k in-flight column rendered")
        check("| steady | 600 | 0 | 10000 |" in summary, "phase row rendered")
        check("| drain | 0 | 0 | 10000 |" in summary, "drain row rendered")
        check("TTFT source: `steady_probe`" in summary, "TTFT source rendered")

        # The old attempt count can equal the concurrency while the gateway
        # established fewer streams (connections stuck before headers); the
        # gate must use the established count.
        with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-sse50k-stuck-") as tmp_stuck:
            results = run_case(tmp_stuck, errors=0, peak=9990, concurrency=10000, in_flight=10000)
            check(results["sse50k"]["ok"] is False, "stuck connections fail the gate")
            reasons = " ".join(
                reason
                for flag in results["flags"]
                for reason in flag.get("reasons", [])
            )
            check("9990 < requested concurrency 10000" in reasons, "stuck reason")

        # Peak PSS above the 2 GiB target is a check, not just a recorded number.
        with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-sse50k-mem-") as tmp_mem:
            results = run_case(tmp_mem, errors=0, peak=10000, concurrency=10000, mem_mb=3000)
            check(results["sse50k"]["ok"] is False, "memory over target fails")
            reasons = " ".join(
                reason
                for flag in results["flags"]
                for reason in flag.get("reasons", [])
            )
            check("3000 MiB > 2048 MiB" in reasons, "memory reason")

        # Engine sidecars surface in results and the summary header.
        (Path(tmp) / "litellm-run.json").write_text(
            json.dumps(
                {
                    "mode": "quickstart",
                    "image": "docker.litellm.ai/berriai/litellm:v1.111.0",
                    "image_digest": "sha256:abc",
                    "spend_logs": 42,
                    "cpuset": "0-3",
                    "workers": 4,
                }
            ),
            encoding="utf-8",
        )
        (Path(tmp) / "lumewarp-run.json").write_text(
            json.dumps({"mode": "control-plane", "usage_events": 99, "cpuset": "0-3"}),
            encoding="utf-8",
        )
        results = build_results(
            Path(tmp),
            {"profile": "sse50k"},
            [
                {
                    "kind": "sse50k",
                    "target": "lumewarp",
                    "concurrency": 10000,
                    "ramp_secs": 20,
                    "hold_secs": 30,
                    "stream_ms": 50000,
                    "source_ips": [],
                    "raw": "sse50k/lumewarp.json",
                    "cpu": "sse50k/lumewarp.cpu.csv",
                }
            ],
        )
        check(results["litellm"]["spend_logs"] == 42, "litellm sidecar")
        check(results["lumewarp"]["usage_events"] == 99, "lumewarp sidecar")
        summary = render_summary(results)
        check("42 spend rows" in summary, "spend rows in summary")
        check("99 usage rows" in summary, "usage rows in summary")
        check("sha256:abc" in summary, "digest in summary")

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-sse50k-bad-") as tmp:
        results = run_case(tmp, errors=3, peak=9990, concurrency=10000)
        section = results["sse50k"]
        check(section["ok"] is False, "bad sse50k not ok")
        reasons = [reason for flag in results["flags"] if flag["scenario"] == "sse50k" for reason in flag["reasons"]]
        check(any("3 error" in reason for reason in reasons), "errors flagged")
        check(any("9990 <" in reason for reason in reasons), "short peak flagged")
        check("⚠" in render_summary(results), "bad sse50k row flagged")

    return assertions


def _write_cpu_cgroup(
    path: Path, mem_kb: list[int], step_s: int = 360, sidecar: bool = True
) -> None:
    """A cgroup_sampler CSV: `mem_kb` (anon) and an empty `fd_count`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        fh.write("elapsed_s,cpu_pct,mem_kb,mem_current_kb,nprocs,fd_count\n")
        for i, mem in enumerate(mem_kb):
            fh.write(f"{(i + 1) * step_s}.000,50.00,{mem},{mem + 4096},3,\n")
    if sidecar:
        Path(str(path) + ".meta.json").write_text(
            json.dumps(
                {
                    "mem_kind": "cgroup_anon",
                    "source": "cgroup_v2",
                    "cgroup_dir": "/sys/fs/cgroup/system.slice/docker-x.scope",
                    "container": "selftest",
                    "nofile_soft": None,
                    "nofile_hard": None,
                }
            ),
            encoding="utf-8",
        )


def _selftest_cgroup_anon() -> int:
    """cgroup_sampler CSVs: anon memory label, soak slope, sse50k 2 GiB, fd n/a."""
    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        if not condition:
            raise AssertionError(label)
        assertions += 1

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-cgroup-") as tmp:
        run_dir = Path(tmp)

        csv_path = run_dir / "nonstream/litellm/rate-100.rep1.cpu.csv"
        _write_cpu_cgroup(csv_path, [100 * 1024, 300 * 1024], step_s=1)
        cpu = read_cpu(csv_path)
        check(cpu["mem_kind"] == "cgroup_anon", "cgroup csv kind from sidecar")
        check(cpu["max_mem_mb"] == 300.0, "cgroup anon max MiB")
        check(cpu["avg_mem_mb"] == 200.0, "cgroup anon avg MiB")
        check(cpu["avg_pct"] == 50.0, "cgroup cpu avg")
        check(_mem_cell(cpu, cpu["mem_kind"]) == "300.0 (anon)", "cgroup cell labelled anon")
        kind, samples = read_samples(csv_path)
        check(kind == "cgroup_anon", "read_samples kind")
        check(all(sample["fd"] is None for sample in samples), "empty fd_count is None")

        bare = run_dir / "bare.cpu.csv"
        _write_cpu_cgroup(bare, [10 * 1024], sidecar=False)
        check(read_cpu(bare)["mem_kind"] == "cgroup_anon", "mem_kb without sidecar is cgroup_anon")

        # The LiteLLM `docker stats` CSV still parses: CPU only, no memory.
        stats = run_dir / "docker-stats.cpu.csv"
        stats.write_text("elapsed_s,cpu_pct\n1.0,120.5\n2.0,80.5\n", encoding="utf-8")
        cpu = read_cpu(stats)
        check(cpu["avg_pct"] == 100.5 and cpu["max_mem_mb"] is None, "docker stats csv")
        check(cpu["mem_kind"] is None, "docker stats has no memory kind")

        # Soak on a container: the slope applies to anon, fd stats are n/a.
        soak_cpu = "soak/lumewarp.cpu.csv"
        _write_cpu_cgroup(run_dir / soak_cpu, [round((1000 + i) * 1024) for i in range(11)])
        (run_dir / "soak/lumewarp.json").write_text(
            json.dumps(_oha_doc(50.0, 51.0, 52.0, 1000.0, {"200": 3600000})), encoding="utf-8"
        )
        results = build_results(
            run_dir,
            {"config": {"soak": {"max_slope_mb_h": 5}}},
            [
                {
                    "kind": "soak",
                    "target": "lumewarp",
                    "rate": 1000,
                    "repetition": 1,
                    "duration_secs": 3600,
                    "raw": "soak/lumewarp.json",
                    "cpu": soak_cpu,
                }
            ],
        )
        soak = results["soak"]
        check(soak["memory"]["kind"] == "cgroup_anon", "soak cgroup kind")
        check(abs(soak["memory"]["slope_mb_h"] - 10.0) < 0.01, "soak cgroup slope 10 MB/h")
        check(soak["memory"]["flag"] is True, "soak cgroup slope flagged")
        check(soak["fds"] == {"start": None, "end": None, "max": None}, "soak cgroup fds null")
        check(soak["nofile"] == {"soft": None, "hard": None}, "soak cgroup nofile null")
        summary = render_summary(results)
        check("container cgroup's `anon`" in summary, "soak anon wording")
        check("Memory is PSS" not in summary, "soak not labelled PSS")
        check(summary.count("| n/a |") == 1, "soak fd n/a")

    with tempfile.TemporaryDirectory(prefix="lumewarp-bench-selftest-cgroup-sse50k-") as tmp:
        run_dir = Path(tmp)
        (run_dir / "sse50k").mkdir(parents=True, exist_ok=True)
        (run_dir / "sse50k/lumewarp.json").write_text(
            json.dumps({"requests": 100, "errors": 0, "peak_open_streams": 100}), encoding="utf-8"
        )
        _write_cpu_cgroup(run_dir / "sse50k/lumewarp.cpu.csv", [3000 * 1024] * 3, step_s=1)
        results = build_results(
            run_dir,
            {"profile": "sse50k"},
            [
                {
                    "kind": "sse50k",
                    "target": "lumewarp",
                    "concurrency": 100,
                    "raw": "sse50k/lumewarp.json",
                    "cpu": "sse50k/lumewarp.cpu.csv",
                }
            ],
        )
        section = results["sse50k"]
        check(section["memory"]["kind"] == "cgroup_anon", "sse50k cgroup kind")
        check(section["memory"]["max_mb"] == 3000.0, "sse50k anon max")
        check(section["fds"]["max"] is None, "sse50k cgroup fd null")
        check(section["ok"] is False, "sse50k anon over 2 GiB fails")
        reasons = [r for f in results["flags"] if f["scenario"] == "sse50k" for r in f["reasons"]]
        check("peak anon 3000 MiB > 2048 MiB for 100 streams" in reasons, "sse50k anon reason")
        summary = render_summary(results)
        check("2 GiB anon target" in summary, "sse50k anon target wording")
        check("| anon max MiB | fd max |" in summary, "sse50k anon column")
        check("| n/a | ⚠ |" in summary, "sse50k fd n/a")
    return assertions


def run_selftest() -> int:
    assertions = (
        _selftest_main_case()
        + _selftest_a6_404()
        + _selftest_messages()
        + _selftest_rewrite()
        + _selftest_p50_soak()
        + _selftest_sse50k()
        + _selftest_cgroup_anon()
    )
    print(f"selftest: OK ({assertions} assertions)")
    return 0


# --------------------------------------------------------------------------- #


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Aggregate one Lumewarp bench run")
    parser.add_argument("--run-dir", help="directory written by bench/scripts/run.sh")
    parser.add_argument("--selftest", action="store_true", help="run built-in synthetic checks and exit")
    args = parser.parse_args(argv)

    if args.selftest:
        return run_selftest()
    if not args.run_dir:
        parser.error("--run-dir is required (or use --selftest)")

    run_dir = Path(args.run_dir)
    try:
        meta = _load_json(run_dir / "meta.json")
        manifest = load_manifest(run_dir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"aggregate: {exc}", file=sys.stderr)
        return 1

    results = build_results(run_dir, meta, manifest)
    results_path, summary_path = write_outputs(run_dir, results)
    print(f"wrote {results_path}")
    print(f"wrote {summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
