#!/usr/bin/env python3
"""Compare two groups of bench run directories (A/B).

    python3 -I bench/scripts/compare.py A_RUN_DIR... --vs B_RUN_DIR... \\
        [--force] [--json] [--selftest]

Each group is a set of run directories produced by `run.sh` (one directory per
A/B repetition). The tool loads `results.json` and `meta.json`, refuses to
compare when the machine fingerprint, any CPU set, the profile or the runtime
(`config.runtime`, host or container; a schema-2 meta without it counts as
host) differs (`--force` overrides with a warning), and prints a markdown table with the
median and min-max range per scenario for the gateway overhead p50/p99, RPS,
CPU, memory and the extra `sse50k`/`soak` fields. Delta is B - A; Delta% is B
vs A. A p99 delta is marked as a regression only when it is above +10 % and
more than +0.1 ms, so sub-0.1 ms jitter cannot mark a run.

Stdlib only; the run directories are read, never modified.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any

SECTIONS = ("nonstream", "stream", "p50", "sse50k", "soak")
TARGETS = ("lumewarp", "lumewarp-rewrite")
REGRESSION_PCT = 10.0
REGRESSION_ABS_MS = 0.1
P99_METRICS = {"ovh p99 ms", "ttft ovh p99 ms", "ttft p99 ms"}
METRIC_ORDER = {
    "nonstream": [
        "ovh p50 ms",
        "ovh p99 ms",
        "rps",
        "err %",
        "cpu avg %",
        "cpu max %",
        "mem max MiB",
    ],
    "stream": [
        "ttft ovh p50 ms",
        "ttft ovh p99 ms",
        "rps",
        "err %",
        "cpu avg %",
        "cpu max %",
        "mem max MiB",
    ],
    "p50": [
        "ovh p50 ms",
        "ovh p99 ms",
        "rps",
        "err %",
        "cpu avg %",
        "cpu max %",
        "mem max MiB",
    ],
    "sse50k": [
        "ttft p50 ms",
        "ttft p99 ms",
        "total p99 ms",
        "steady rps",
        "requests",
        "peak streams",
        "err %",
        "cpu avg %",
        "cpu max %",
        "mem max MiB",
        "fd max",
    ],
    "soak": [
        "rps",
        "err %",
        "mem start MiB",
        "mem end MiB",
        "mem max MiB",
        "slope whole MB/h",
        "slope 75% MB/h",
        "fds max",
    ],
}


# --------------------------------------------------------------------------- #
# Loading and compatibility
# --------------------------------------------------------------------------- #


class CompatibilityError(RuntimeError):
    pass


def _load(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        value = json.load(fh)
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def load_run(run_dir: Path) -> dict[str, Any]:
    run_dir = run_dir.resolve()
    results = _load(run_dir / "results.json")
    meta = _load(run_dir / "meta.json")
    build = None
    build_path = run_dir / "ab-build.json"
    if build_path.is_file():
        try:
            build = _load(build_path)
        except (OSError, ValueError, json.JSONDecodeError):
            build = None
    return {
        "dir": str(run_dir),
        "name": run_dir.name,
        "results": results,
        "meta": meta,
        "build": build,
    }


def _machine(run: dict[str, Any]) -> dict[str, Any]:
    return run["meta"].get("machine") or {}


def _fingerprint(run: dict[str, Any]) -> str | None:
    return _machine(run).get("machine_fingerprint")


def _profile(run: dict[str, Any]) -> str | None:
    return run["meta"].get("profile")


def _runtime(run: dict[str, Any]) -> str:
    """`config.runtime` (schema 3); schema-2 meta predates it and ran on the host."""
    config = run["meta"].get("config") or {}
    return str(config.get("runtime") or "host")


def _cpusets(run: dict[str, Any]) -> dict[str, Any]:
    """Machine cpuset layout plus the per-gateway sets recorded for the run."""
    machine = dict(_machine(run).get("cpusets") or {})
    config = run["meta"].get("config") or {}
    for key in ("litellm_cpuset", "lumewarp_cpuset"):
        if config.get(key) is not None:
            machine[key] = config[key]
    return machine


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def check_compatibility(
    runs_a: list[dict[str, Any]], runs_b: list[dict[str, Any]], *, force: bool = False
) -> dict[str, Any]:
    """Refuse mismatched resources; returns the group facts and warnings.

    Raises CompatibilityError unless `force`; forcing returns the warnings so the
    caller can print them.
    """
    runs = runs_a + runs_b
    if not runs:
        raise CompatibilityError("no runs")
    fingerprints = sorted({str(_fingerprint(run)) for run in runs})
    profiles = sorted({str(_profile(run)) for run in runs})
    cpusets = sorted({_canonical(_cpusets(run)) for run in runs})
    runtimes = sorted({_runtime(run) for run in runs})
    errors: list[str] = []
    if len(fingerprints) > 1:
        errors.append(f"machine_fingerprint differs: {', '.join(fingerprints)}")
    if len(profiles) > 1:
        errors.append(f"profile differs: {', '.join(profiles)}")
    if len(cpusets) > 1:
        errors.append("cpusets differ: " + " | ".join(cpusets))
    if len(runtimes) > 1:
        errors.append(f"runtime differs: {', '.join(runtimes)}")
    warnings: list[str] = []
    for key in (
        "mock_latency_ms",
        "rates",
        "duration_secs",
        "stream_concurrencies",
        "repetitions",
        "policy",
    ):
        values = sorted(
            {_canonical((run["meta"].get("config") or {}).get(key)) for run in runs}
        )
        if len(values) > 1:
            warnings.append(f"config.{key} differs between runs: {', '.join(values)}")
    if errors:
        if not force:
            raise CompatibilityError("; ".join(errors))
        warnings.append("forced across mismatched resources: " + "; ".join(errors))
    return {
        "fingerprints": fingerprints,
        "profiles": profiles,
        "cpusets": [json.loads(item) for item in cpusets],
        "runtimes": runtimes,
        "warnings": warnings,
        "forced": bool(errors and force),
    }


def _group_facts(runs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "runs": [run["dir"] for run in runs],
        "names": [run["name"] for run in runs],
        "builds": [run.get("build") for run in runs],
        "fingerprint": _fingerprint(runs[0]) if runs else None,
        "profile": _profile(runs[0]) if runs else None,
        "cpusets": _cpusets(runs[0]) if runs else {},
        "runtime": _runtime(runs[0]) if runs else None,
    }


# --------------------------------------------------------------------------- #
# Scenario extraction
# --------------------------------------------------------------------------- #


def _row(section: dict[str, Any] | None, target: str) -> dict[str, Any] | None:
    if not isinstance(section, dict):
        return None
    row = section.get(target)
    return row if isinstance(row, dict) else None


def _scenarios(results: dict[str, Any]) -> list[dict[str, Any]]:
    """(scenario, load, target, kind, row) for the gateway rows of one run."""
    out: list[dict[str, Any]] = []
    for rate, group in (results.get("nonstream") or {}).items():
        for target in TARGETS:
            row = _row(group, target)
            if row is not None:
                out.append(
                    {
                        "scenario": f"non-stream {rate} RPS",
                        "load": str(rate),
                        "target": target,
                        "kind": "nonstream",
                        "row": row,
                    }
                )
    for concurrency, group in (results.get("stream") or {}).items():
        for target in TARGETS:
            row = _row(group, target)
            if row is not None:
                out.append(
                    {
                        "scenario": f"stream c={concurrency}",
                        "load": str(concurrency),
                        "target": target,
                        "kind": "stream",
                        "row": row,
                    }
                )
    p50 = results.get("p50") or {}
    for latency, group in sorted((p50.get("latencies") or {}).items(), key=lambda kv: str(kv[0])):
        for target in TARGETS:
            row = _row((group or {}).get("targets"), target)
            if row is not None:
                out.append(
                    {
                        "scenario": f"p50 latency {latency} ms",
                        "load": str(latency),
                        "target": target,
                        "kind": "p50",
                        "row": row,
                    }
                )
    sse50k = results.get("sse50k")
    if isinstance(sse50k, dict):
        row = sse50k
        out.append(
            {
                "scenario": f"sse50k c={row.get('concurrency')}",
                "load": str(row.get("concurrency")),
                "target": str(row.get("target") or "lumewarp"),
                "kind": "sse50k",
                "row": row,
            }
        )
    soak = results.get("soak")
    if isinstance(soak, dict):
        out.append(
            {
                "scenario": f"soak {soak.get('rate')} RPS",
                "load": str(soak.get("rate")),
                "target": str(soak.get("target") or "lumewarp"),
                "kind": "soak",
                "row": soak,
            }
        )
    return out


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _mem(row: dict[str, Any], key: str = "max_mem_mb") -> float | None:
    cpu = row.get("cpu") or {}
    memory = row.get("memory") or {}
    value = cpu.get(key)
    if value is None and key == "max_mem_mb":
        value = memory.get("max_mb")
    return _num(value)


def _metrics(kind: str, row: dict[str, Any]) -> dict[str, float | None]:
    """Flattened metrics for the comparison table, in display order."""
    out: dict[str, float | None] = {}
    cpu = row.get("cpu") or {}
    err = _num(row.get("error_rate"))
    out_err = round((err or 0.0) * 100.0, 3) if err is not None else None
    if kind in ("nonstream", "p50"):
        overhead = row.get("overhead_ms") or {}
        out["ovh p50 ms"] = _num(overhead.get("p50"))
        out["ovh p99 ms"] = _num(overhead.get("p99"))
        out["rps"] = _num(row.get("rps"))
        out["err %"] = out_err
        out["cpu avg %"] = _num(cpu.get("avg_pct"))
        out["cpu max %"] = _num(cpu.get("max_pct"))
        out["mem max MiB"] = _mem(row)
    elif kind == "stream":
        overhead = row.get("overhead_ms") or {}
        out["ttft ovh p50 ms"] = _num(overhead.get("ttft_p50"))
        out["ttft ovh p99 ms"] = _num(overhead.get("ttft_p99"))
        out["rps"] = _num(row.get("rps"))
        out["err %"] = out_err
        out["cpu avg %"] = _num(cpu.get("avg_pct"))
        out["cpu max %"] = _num(cpu.get("max_pct"))
        out["mem max MiB"] = _mem(row)
    elif kind == "sse50k":
        ttft = row.get("ttft_ms") or {}
        total = row.get("total_ms") or {}
        phases = row.get("phases") or {}
        steady = (phases.get("steady") or {}).get("rps")
        if steady is None:
            steady = (phases.get("ramp") or {}).get("rps")
        out["ttft p50 ms"] = _num(ttft.get("p50"))
        out["ttft p99 ms"] = _num(ttft.get("p99"))
        out["total p99 ms"] = _num(total.get("p99"))
        out["steady rps"] = _num(steady)
        out["requests"] = _num(row.get("requests"))
        out["peak streams"] = _num(row.get("peak_open_streams"))
        out["err %"] = out_err
        out["cpu avg %"] = _num(cpu.get("avg_pct"))
        out["cpu max %"] = _num(cpu.get("max_pct"))
        out["mem max MiB"] = _mem(row)
        out["fd max"] = _num((row.get("fds") or {}).get("max"))
    elif kind == "soak":
        memory = row.get("memory") or {}
        out["rps"] = _num(row.get("rps"))
        out["err %"] = out_err
        out["mem start MiB"] = _num(memory.get("start_mb"))
        out["mem end MiB"] = _num(memory.get("end_mb"))
        out["mem max MiB"] = _num(memory.get("max_mb"))
        out["slope whole MB/h"] = _num(memory.get("slope_mb_h"))
        out["slope 75% MB/h"] = _num(memory.get("slope_last_75pct_mb_h"))
        out["fds max"] = _num((row.get("fds") or {}).get("max"))
    return out


def _stats(values: list[float | None]) -> dict[str, Any]:
    vals = sorted(float(value) for value in values if value is not None)
    if not vals:
        return {"median": None, "min": None, "max": None, "n": 0}
    return {
        "median": round(statistics.median(vals), 3),
        "min": round(vals[0], 3),
        "max": round(vals[-1], 3),
        "n": len(vals),
    }


def _scenario_key(item: dict[str, Any]) -> tuple[str, str, str]:
    return (item["scenario"], item["target"], item["kind"])


def build_comparison(
    runs_a: list[dict[str, Any]], runs_b: list[dict[str, Any]]
) -> dict[str, Any]:
    """Group the two sides and compute per-metric medians, ranges and deltas."""
    rows_a: dict[tuple[str, str, str], dict[str, Any]] = {}
    rows_b: dict[tuple[str, str, str], dict[str, Any]] = {}
    for run in runs_a:
        for item in _scenarios(run["results"]):
            rows_a.setdefault(_scenario_key(item), item)
    for run in runs_b:
        for item in _scenarios(run["results"]):
            rows_b.setdefault(_scenario_key(item), item)

    # Per-run metric values, not just the first row: ranges need every run.
    values_a: dict[tuple[str, str, str], dict[str, list[float | None]]] = {}
    values_b: dict[tuple[str, str, str], dict[str, list[float | None]]] = {}
    for run in runs_a:
        for item in _scenarios(run["results"]):
            key = _scenario_key(item)
            bucket = values_a.setdefault(key, {})
            for metric, value in _metrics(item["kind"], item["row"]).items():
                bucket.setdefault(metric, []).append(value)
    for run in runs_b:
        for item in _scenarios(run["results"]):
            key = _scenario_key(item)
            bucket = values_b.setdefault(key, {})
            for metric, value in _metrics(item["kind"], item["row"]).items():
                bucket.setdefault(metric, []).append(value)

    order: dict[str, int] = {name: index for index, name in enumerate(SECTIONS)}
    keys = sorted(
        set(values_a) | set(values_b),
        key=lambda key: (order.get(key[2], 99), key[0], key[1]),
    )
    scenarios: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    for key in keys:
        scenario, target, kind = key
        a_metrics = values_a.get(key, {})
        b_metrics = values_b.get(key, {})
        metrics: dict[str, Any] = {}
        names = list(METRIC_ORDER.get(kind, []))
        for name in list(a_metrics) + list(b_metrics):
            if name not in names:
                names.append(name)
        for name in names:
            if name not in a_metrics and name not in b_metrics:
                continue
            a = _stats(a_metrics.get(name, []))
            b = _stats(b_metrics.get(name, []))
            delta = (
                round(b["median"] - a["median"], 3)
                if a["median"] is not None and b["median"] is not None
                else None
            )
            delta_pct = (
                round((b["median"] - a["median"]) / abs(a["median"]) * 100.0, 2)
                if a["median"] not in (None, 0) and b["median"] is not None
                else None
            )
            regression = bool(
                name in P99_METRICS
                and delta_pct is not None
                and delta_pct > REGRESSION_PCT
                and delta is not None
                and delta > REGRESSION_ABS_MS
            )
            metrics[name] = {
                "a": a,
                "b": b,
                "delta": delta,
                "delta_pct": delta_pct,
                "regression": regression,
            }
            if regression:
                regressions.append(
                    {
                        "scenario": scenario,
                        "target": target,
                        "metric": name,
                        "delta": delta,
                        "delta_pct": delta_pct,
                    }
                )
        scenarios.append(
            {"scenario": scenario, "load": key[0], "target": target, "kind": kind, "metrics": metrics}
        )
    return {
        "a": _group_facts(runs_a),
        "b": _group_facts(runs_b),
        "scenarios": scenarios,
        "regressions": regressions,
    }


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def _fmt_value(value: float | None, digits: int) -> str:
    if value is None:
        return "–"
    return f"{value:.{digits}f}"


def _digits(metric: str) -> int:
    if metric in ("requests", "peak streams", "fd max", "fds max", "rps", "steady rps"):
        return 0
    if metric in ("cpu avg %", "cpu max %", "mem max MiB", "mem start MiB", "mem end MiB"):
        return 1
    if "slope" in metric:
        return 2
    if metric == "err %":
        return 2
    return 2


def _fmt_stats(stats: dict[str, Any], metric: str) -> str:
    digits = _digits(metric)
    if stats["median"] is None:
        return "–"
    median = _fmt_value(stats["median"], digits)
    if stats["n"] and stats["min"] is not None and stats["max"] is not None:
        low = _fmt_value(stats["min"], digits)
        high = _fmt_value(stats["max"], digits)
        if stats["n"] > 1 and low != high:
            return f"{median} [{low}–{high}]"
        if stats["n"] > 1:
            return f"{median} [n={stats['n']}]"
    return median


def _builds_label(group: dict[str, Any]) -> str:
    labels: list[str] = []
    for build in group.get("builds") or []:
        if isinstance(build, dict) and build.get("ref") is not None:
            sha = str(build.get("commit") or "")[:8]
            label = f"{build['ref']}@{sha}" if sha else str(build["ref"])
            if label not in labels:
                labels.append(label)
    return ", ".join(labels)


def render_markdown(comparison: dict[str, Any], compatibility: dict[str, Any]) -> str:
    lines = ["# A/B comparison", ""]
    a, b = comparison["a"], comparison["b"]
    a_label = _builds_label(a)
    b_label = _builds_label(b)
    lines.append(f"- A: {a_label or 'group A'} ({len(a['runs'])} run(s))")
    lines.append(f"- B: {b_label or 'group B'} ({len(b['runs'])} run(s))")
    lines.append(f"- profile: {a.get('profile')} / {b.get('profile')}")
    lines.append(f"- runtime: {a.get('runtime')} / {b.get('runtime')}")
    lines.append(
        f"- machine fingerprint: {a.get('fingerprint')} / {b.get('fingerprint')}"
    )
    lines.append(f"- A cpusets: `{_canonical(a.get('cpusets'))}`")
    lines.append(f"- B cpusets: `{_canonical(b.get('cpusets'))}`")
    for warning in compatibility.get("warnings") or []:
        lines.append(f"- ⚠ {warning}")
    lines.append("")
    lines.append(
        "Δ is B − A; Δ% is relative to A. Values are the median across the group's runs, "
        "with the min–max range in brackets. A p99 delta above +10 % and more than "
        "+0.1 ms is marked."
    )
    lines.append("")
    lines.append("| scenario | target | metric | A | B | Δ | Δ% | note |")
    lines.append("|---|---|---|---:|---:|---:|---:|---|")
    for scenario in comparison["scenarios"]:
        for metric, row in scenario["metrics"].items():
            note = "⚠ regression" if row["regression"] else ""
            lines.append(
                f"| {scenario['scenario']} | {scenario['target']} | {metric} | "
                f"{_fmt_stats(row['a'], metric)} | {_fmt_stats(row['b'], metric)} | "
                f"{_fmt_value(row['delta'], _digits(metric))} | "
                f"{('+' if (row['delta_pct'] or 0) > 0 else '')}{_fmt_value(row['delta_pct'], 1)}"
                f"{'' if row['delta_pct'] is None else '%'} | {note} |"
            )
    lines.append("")
    if comparison["regressions"]:
        lines.append("## Regressions")
        lines.append("")
        for item in comparison["regressions"]:
            lines.append(
                f"- {item['scenario']} ({item['target']}): {item['metric']} "
                f"Δ {item['delta_pct']:+.1f}% ({item['delta']:+.3f} ms)"
            )
    else:
        lines.append("No p99 regression above +10 % and +0.1 ms.")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Self-test
# --------------------------------------------------------------------------- #


def _write_run(
    root: Path,
    *,
    fingerprint: str = "fp-match",
    cpusets: dict[str, Any] | None = None,
    profile: str = "quick",
    p99: float = 1.0,
    rps: float = 1000.0,
    schema_version: int = 3,
    runtime: str | None = "host",
) -> dict[str, Any]:
    cpusets = cpusets or {
        "mode": "on",
        "gateway": "0-3",
        "upstream": "4-5",
        "load": "7-21",
        "db": "6",
    }
    root.mkdir(parents=True, exist_ok=True)
    meta = {
        "schema_version": schema_version,
        "run_id": root.name,
        "profile": profile,
        "auth": "off",
        "machine": {
            "nproc": 22,
            "cpu_model": "Synthetic",
            "kernel": "0.0",
            "cpusets": cpusets,
            "machine_fingerprint": fingerprint,
        },
        "config": {"mock_latency_ms": 50, "rates": [1000], "duration_secs": 15, "repetitions": 1},
    }
    if runtime is not None:
        meta["config"]["runtime"] = runtime
    results = {
        "nonstream": {
            "1000": {
                "lumewarp": {
                    "overhead_ms": {"p50": 0.1, "p90": 0.2, "p99": p99},
                    "rps": rps,
                    "error_rate": 0.0,
                    "cpu": {"avg_pct": 20.0, "max_pct": 30.0, "max_mem_mb": 20.0},
                }
            }
        },
        "stream": {
            "100": {
                "lumewarp": {
                    "overhead_ms": {"ttft_p50": 0.2, "ttft_p99": p99 * 2},
                    "rps": 400.0,
                    "error_rate": 0.0,
                    "cpu": {"avg_pct": 10.0, "max_pct": 20.0, "max_mem_mb": 18.0},
                }
            }
        },
        "p50": {
            "latencies": {
                "0": {
                    "targets": {
                        "lumewarp": {
                            "overhead_ms": {"p50": 0.2, "p90": 0.3, "p99": p99 / 2},
                            "rps": 100.0,
                            "error_rate": 0.0,
                            "cpu": {"avg_pct": 5.0, "max_pct": 8.0, "max_mem_mb": 12.0},
                        }
                    }
                }
            }
        },
        "sse50k": {
            "target": "lumewarp",
            "concurrency": 10000,
            "requests": 10000,
            "peak_open_streams": 10000,
            "error_rate": 0.0,
            "ttft_ms": {"p50": 52.0, "p99": p99 * 50},
            "total_ms": {"p99": 50100.0},
            "phases": {"steady": {"rps": 1800.0}},
            "cpu": {"avg_pct": 30.0, "max_pct": 50.0, "max_mem_mb": 370.0},
            "memory": {"max_mb": 370.0},
            "fds": {"max": 20000},
        },
        "soak": {
            "target": "lumewarp",
            "rate": 1000,
            "rps": 1000.0,
            "error_rate": 0.0,
            "memory": {
                "start_mb": 10.0,
                "end_mb": 12.0,
                "max_mb": 12.0,
                "slope_mb_h": 1.0,
                "slope_last_75pct_mb_h": 0.5,
            },
            "fds": {"start": 14, "end": 600, "max": 600},
        },
    }
    (root / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (root / "results.json").write_text(json.dumps(results), encoding="utf-8")
    (root / "ab-build.json").write_text(
        json.dumps({"ref": root.name, "commit": "deadbeef", "side": "a"}), encoding="utf-8"
    )
    return load_run(root)


def _selftest() -> int:
    import tempfile

    assertions = 0

    def check(condition: bool, label: str) -> None:
        nonlocal assertions
        if not condition:
            raise AssertionError(label)
        assertions += 1

    with tempfile.TemporaryDirectory(prefix="lw-compare-selftest-") as tmp:
        root = Path(tmp)
        a = _write_run(root / "a", p99=1.0)
        b = _write_run(root / "b", p99=1.2)
        compatibility = check_compatibility([a], [b])
        check(compatibility["warnings"] == [], "matched runs have no warnings")
        comparison = build_comparison([a], [b])
        scenarios = {(s["scenario"], s["target"]): s for s in comparison["scenarios"]}
        check(("non-stream 1000 RPS", "lumewarp") in scenarios, "nonstream scenario")
        check(("stream c=100", "lumewarp") in scenarios, "stream scenario")
        check(("p50 latency 0 ms", "lumewarp") in scenarios, "p50 scenario")
        check(("sse50k c=10000", "lumewarp") in scenarios, "sse50k scenario")
        check(("soak 1000 RPS", "lumewarp") in scenarios, "soak scenario")
        p99_row = scenarios[("non-stream 1000 RPS", "lumewarp")]["metrics"]["ovh p99 ms"]
        check(p99_row["a"]["median"] == 1.0, "A p99 median")
        check(p99_row["b"]["median"] == 1.2, "B p99 median")
        check(p99_row["delta_pct"] == 20.0, "p99 delta percent")
        check(p99_row["regression"] is True, "p99 regression marked")
        check(len(comparison["regressions"]) >= 1, "regressions list")
        markdown = render_markdown(comparison, compatibility)
        check("⚠ regression" in markdown, "markdown marks the regression")
        check("## Regressions" in markdown, "regressions section")
        check("| non-stream 1000 RPS | lumewarp | ovh p99 ms |" in markdown, "table row")
        check("sse50k c=10000" in markdown, "sse50k row rendered")
        check("soak 1000 RPS" in markdown, "soak row rendered")
        json_text = json.dumps(comparison)
        check("regressions" in json_text, "json has regressions")

        # A large relative move below the 0.1 ms absolute floor is jitter and
        # must not be marked as a regression.
        tiny_a = _write_run(root / "tiny-a", p99=0.01)
        tiny_b = _write_run(root / "tiny-b", p99=0.02)
        tiny = build_comparison([tiny_a], [tiny_b])
        tiny_row = {
            s["scenario"]: s for s in tiny["scenarios"] if s["target"] == "lumewarp"
        }[("non-stream 1000 RPS")]["metrics"]["ovh p99 ms"]
        check(tiny_row["delta_pct"] == 100.0, "tiny delta percent")
        check(abs(tiny_row["delta"] - 0.01) < 1e-9, "tiny absolute delta")
        check(tiny_row["regression"] is False, "sub-0.1 ms move is not a regression")

        # Ranges across multiple runs.
        a2 = _write_run(root / "a2", p99=1.4)
        comparison2 = build_comparison([a, a2], [b])
        p99_row2 = {
            s["scenario"]: s for s in comparison2["scenarios"] if s["target"] == "lumewarp"
        }[("non-stream 1000 RPS")]["metrics"]["ovh p99 ms"]
        check(p99_row2["a"]["n"] == 2, "two A runs in the range")
        check(p99_row2["a"]["min"] == 1.0 and p99_row2["a"]["max"] == 1.4, "A min-max")

        # Mismatches refuse; --force only warns.
        for label, kwargs in (
            ("fingerprint", {"fingerprint": "fp-other"}),
            (
                "cpuset",
                {
                    "cpusets": {
                        "mode": "on",
                        "gateway": "4-7",
                        "upstream": "8-9",
                        "load": "10-21",
                        "db": "6",
                    }
                },
            ),
            ("profile", {"profile": "full"}),
            ("runtime", {"runtime": "container"}),
        ):
            other = _write_run(root / f"bad-{label}", p99=1.2, **kwargs)
            try:
                check_compatibility([a], [other])
            except CompatibilityError as err:
                check(label in str(err) or "differs" in str(err), f"{label} refusal message")
            else:
                raise AssertionError(f"{label} mismatch was not refused")
            forced = check_compatibility([a], [other], force=True)
            check(forced["forced"] is True, f"{label} force flag")
            check(any("forced" in w for w in forced["warnings"]), f"{label} force warning")

        # A schema-2 meta without config.runtime counts as host.
        legacy = _write_run(root / "schema2", p99=1.2, schema_version=2, runtime=None)
        check(
            check_compatibility([a], [legacy])["runtimes"] == ["host"],
            "schema 2 meta counts as host runtime",
        )

        # A configuration difference is a warning, not a refusal.
        run = _write_run(root / "config-diff", p99=1.2)
        run["meta"]["config"]["duration_secs"] = 30
        compatibility3 = check_compatibility([a], [run])
        check(any("duration_secs" in w for w in compatibility3["warnings"]), "config warning")

        # A missing metric/group is rendered as a dash, not a crash.
        empty = _write_run(root / "empty", p99=1.2)
        empty["results"]["sse50k"] = None
        comparison3 = build_comparison([a], [empty])
        check(
            any(s["scenario"].startswith("sse50k") for s in comparison3["scenarios"]),
            "missing sse50k still has a scenario row",
        )
    print(f"selftest: OK ({assertions} assertions)")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare two groups of bench run directories (A/B).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("runs_a", nargs="*", help="A group: run directories (results.json + meta.json)")
    parser.add_argument("--vs", nargs="+", default=None, help="B group: run directories")
    parser.add_argument(
        "--force",
        action="store_true",
        help="compare despite a mismatched fingerprint, cpuset, profile or runtime (warning only)",
    )
    parser.add_argument("--json", action="store_true", help="print the comparison as JSON")
    parser.add_argument("--selftest", action="store_true", help="run the synthetic self-test")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.runs_a or not args.vs:
        print("compare: ERROR: give A directories and --vs B directories", file=sys.stderr)
        return 2
    try:
        runs_a = [load_run(Path(path)) for path in args.runs_a]
        runs_b = [load_run(Path(path)) for path in args.vs]
    except (OSError, ValueError, json.JSONDecodeError) as err:
        print(f"compare: ERROR: {err}", file=sys.stderr)
        return 2
    try:
        compatibility = check_compatibility(runs_a, runs_b, force=args.force)
    except CompatibilityError as err:
        print(f"compare: refusing to compare: {err}", file=sys.stderr)
        print("compare: pass --force to compare anyway (not recommended)", file=sys.stderr)
        return 2
    for warning in compatibility["warnings"]:
        print(f"compare: warning: {warning}", file=sys.stderr)
    comparison = build_comparison(runs_a, runs_b)
    comparison["compatibility"] = compatibility
    if args.json:
        print(json.dumps(comparison, indent=2))
    else:
        print(render_markdown(comparison, compatibility))
    return 0


if __name__ == "__main__":
    sys.exit(main())
