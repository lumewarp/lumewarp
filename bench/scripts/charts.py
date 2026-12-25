#!/usr/bin/env python3
"""Extract compact benchmark data and render deterministic light/dark SVG charts.

Stdlib-only Python 3.10+ script.

Usage:
    charts.py extract --full DIR --p50 DIR --soak DIR [-o docs/public/charts/data/bench.json]
    charts.py render [--data docs/public/charts/data/bench.json] [--out-dir docs/public/charts] [--check]
    charts.py --selftest
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

DEFAULT_DATA_PATH = Path("docs/public/charts/data/bench.json")
DEFAULT_OUT_DIR = Path("docs/public/charts")

CHART_WIDTH = 688
LOG_FLOOR_MS = 0.01
SOAK_DOWNSAMPLE_SECS = 30.0
FONT_STACK = (
    '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif'
)

CHART_NAMES = (
    "overhead-p99",
    "throughput",
    "low-load",
    "resources",
    "soak-memory",
)
# Rendered only when bench.json has the /v1/messages scenarios (BENCH_MESSAGES=1),
# which add LiteLLM's Rust gateway as a third gateway.
MESSAGES_CHART_NAMES = (
    "messages-overhead-p99",
    "messages-throughput",
)
MESSAGES_TARGETS = ("direct", "lumewarp", "litellm", "litellm-rust")
RUST = "litellm-rust"

PALETTES: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#ffffff",
        "text": "#3c3c43",
        "muted": "#67676c",
        "grid": "#e2e2e3",
        "lumewarp": "#3a5ccc",
        "litellm": "#b4690e",
        "litellm_rust": "#1f7a4d",
        "reference": "#929295",
        "error": "#b8272c",
    },
    "dark": {
        "bg": "#1b1b1f",
        "text": "#dfdfd6",
        "muted": "#98989f",
        "grid": "#2e2e32",
        "lumewarp": "#5c73e7",
        "litellm": "#ffb547",
        "litellm_rust": "#4fc28a",
        "reference": "#6a6a71",
        "error": "#f66f81",
    },
}


class ChartError(Exception):
    """Raised on missing inputs, invalid schema, or render errors."""


def _fmt(val: float) -> str:
    """Deterministic float formatting for SVG coordinates."""
    s = f"{val:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _fmt_ms(val: float) -> str:
    """Human-readable latency value in ms or s."""
    if val >= 1000.0:
        return f"{val / 1000.0:.1f} s"
    if val >= 100.0:
        return f"{val:.0f} ms"
    if val >= 10.0:
        return f"{val:.1f} ms"
    return f"{val:.2f} ms"


def _fmt_rps(val: float) -> str:
    """Human-readable RPS label."""
    return f"{round(val):,}"


def _fmt_rate_tick(rate: int) -> str:
    if rate >= 1000 and rate % 1000 == 0:
        return f"{rate // 1000}k"
    return str(rate)


def _fmt_mem_kind(kind: str | None) -> str:
    if not kind:
        return "mem"
    if kind == "pss":
        return "PSS"
    if kind == "cgroup_anon":
        return "anon"
    return kind


def _parse_cpuset_count(cpuset: str | None) -> int | None:
    """Parse a Linux cpuset string like '0-3' or '0-1,4-5' into a core count."""
    if not cpuset:
        return None
    total = 0
    for part in str(cpuset).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError:
                return None
            if hi < lo:
                return None
            total += hi - lo + 1
        else:
            try:
                int(part)
            except ValueError:
                return None
            total += 1
    return total if total > 0 else None


def _short_version(git_describe: str) -> str:
    """Extract release tag like 'v0.5.0' from 'v0.5.0-13-gf2cb7f9'."""
    m = re.match(r"^(v\d+\.\d+\.\d+)", git_describe or "")
    return m.group(1) if m else (git_describe or "unknown")


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ChartError(f"missing required file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ChartError(f"failed to read JSON {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ChartError(f"expected JSON object in {path}")
    return data


def _require_key(obj: dict[str, Any], key: str, context: str) -> Any:
    if key not in obj or obj[key] is None:
        raise ChartError(f"missing required field '{key}' in {context}")
    return obj[key]


def _load_run_meta(run_dir: Path, results: dict[str, Any]) -> dict[str, Any]:
    meta = results.get("meta")
    if isinstance(meta, dict) and meta:
        return meta
    meta_path = run_dir / "meta.json"
    if meta_path.is_file():
        return _load_json(meta_path)
    raise ChartError(f"missing 'meta' in {run_dir / 'results.json'} and no {meta_path}")


def _extract_target_entry(entry: dict[str, Any], context: str) -> dict[str, Any]:
    latency = entry.get("latency_ms") or {}
    overhead = entry.get("overhead_ms")
    cpu = entry.get("cpu") or {}
    out: dict[str, Any] = {
        "rps": round(float(_require_key(entry, "rps", context)), 3),
        "error_rate": round(float(entry.get("error_rate", 0.0)), 6),
        "latency_ms": {
            "p50": round(float(latency["p50"]), 3) if latency.get("p50") is not None else None,
            "p90": round(float(latency["p90"]), 3) if latency.get("p90") is not None else None,
            "p99": round(float(latency["p99"]), 3) if latency.get("p99") is not None else None,
        },
        "overhead_ms": (
            {
                "p50": round(float(overhead["p50"]), 3) if overhead.get("p50") is not None else None,
                "p90": round(float(overhead["p90"]), 3) if overhead.get("p90") is not None else None,
                "p99": round(float(overhead["p99"]), 3) if overhead.get("p99") is not None else None,
            }
            if isinstance(overhead, dict)
            else None
        ),
        "saturated": bool(entry.get("saturated", False)),
        "overhead_comparable": bool(entry.get("overhead_comparable", True)),
        "cpu": {
            "avg_pct": round(float(cpu["avg_pct"]), 2) if cpu.get("avg_pct") is not None else None,
            "max_pct": round(float(cpu["max_pct"]), 2) if cpu.get("max_pct") is not None else None,
            "avg_mem_mb": round(float(cpu["avg_mem_mb"]), 1) if cpu.get("avg_mem_mb") is not None else None,
            "max_mem_mb": round(float(cpu["max_mem_mb"]), 1) if cpu.get("max_mem_mb") is not None else None,
        },
        "mem_kind": entry.get("mem_kind"),
    }
    return out


def _extract_stream_entry(entry: dict[str, Any], context: str) -> dict[str, Any]:
    ttft = entry.get("ttft_ms") or {}
    overhead = entry.get("overhead_ms")
    cpu = entry.get("cpu") or {}
    return {
        "rps": round(float(_require_key(entry, "rps", context)), 3),
        "error_rate": round(float(entry.get("error_rate", 0.0)), 6),
        "ttft_ms": {
            "p50": round(float(ttft["p50"]), 3) if ttft.get("p50") is not None else None,
            "p90": round(float(ttft["p90"]), 3) if ttft.get("p90") is not None else None,
            "p99": round(float(ttft["p99"]), 3) if ttft.get("p99") is not None else None,
        },
        "overhead_ms": (
            {
                "ttft_p50": round(float(overhead["ttft_p50"]), 3) if overhead.get("ttft_p50") is not None else None,
                "ttft_p99": round(float(overhead["ttft_p99"]), 3) if overhead.get("ttft_p99") is not None else None,
                "total_p50": round(float(overhead["total_p50"]), 3) if overhead.get("total_p50") is not None else None,
                "total_p99": round(float(overhead["total_p99"]), 3) if overhead.get("total_p99") is not None else None,
            }
            if isinstance(overhead, dict)
            else None
        ),
        "saturated": bool(entry.get("saturated", False)),
        "overhead_comparable": bool(entry.get("overhead_comparable", True)),
        "cpu": {
            "avg_pct": round(float(cpu["avg_pct"]), 2) if cpu.get("avg_pct") is not None else None,
            "max_pct": round(float(cpu["max_pct"]), 2) if cpu.get("max_pct") is not None else None,
            "avg_mem_mb": round(float(cpu["avg_mem_mb"]), 1) if cpu.get("avg_mem_mb") is not None else None,
            "max_mem_mb": round(float(cpu["max_mem_mb"]), 1) if cpu.get("max_mem_mb") is not None else None,
        },
        "mem_kind": entry.get("mem_kind"),
    }


def _downsample_soak_csv(csv_path: Path, step_secs: float = SOAK_DOWNSAMPLE_SECS) -> list[list[float]]:
    """Read 1 Hz soak CSV (supporting both pss_kb and mem_kb) and downsample to step_secs."""
    if not csv_path.is_file():
        raise ChartError(f"missing soak CSV file: {csv_path}")

    samples: list[tuple[float, float]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ChartError(f"empty soak CSV: {csv_path}")
        if "elapsed_s" not in reader.fieldnames:
            raise ChartError(f"soak CSV missing 'elapsed_s' column: {csv_path}")
        if "pss_kb" in reader.fieldnames:
            mem_col = "pss_kb"
        elif "mem_kb" in reader.fieldnames:
            mem_col = "mem_kb"
        else:
            raise ChartError(
                f"soak CSV missing memory column ('pss_kb' or 'mem_kb'): {csv_path}"
            )
        for row in reader:
            raw_t = row.get("elapsed_s", "").strip()
            raw_m = row.get(mem_col, "").strip()
            if not raw_t or not raw_m:
                continue
            try:
                t_s = float(raw_t)
                mem_mib = float(raw_m) / 1024.0
            except ValueError as exc:
                raise ChartError(f"invalid numeric row in {csv_path}: {exc}") from exc
            samples.append((t_s, mem_mib))

    if not samples:
        raise ChartError(f"no valid samples in soak CSV: {csv_path}")

    samples.sort(key=lambda pair: pair[0])
    # Downsample by picking the sample closest to each step_secs mark, always keeping first & last.
    result: list[list[float]] = []
    max_t = samples[-1][0]
    targets: list[float] = []
    t = 0.0
    while t < max_t:
        targets.append(t)
        t += step_secs
    targets.append(max_t)

    idx = 0
    n = len(samples)
    seen_indices: set[int] = set()
    for target in targets:
        while idx + 1 < n and abs(samples[idx + 1][0] - target) <= abs(samples[idx][0] - target):
            idx += 1
        if idx not in seen_indices:
            seen_indices.add(idx)
            s_t, s_m = samples[idx]
            result.append([round(s_t / 60.0, 2), round(s_m, 2)])

    return result


def _extract_rate_section(raw: Any, name: str, extract) -> dict[str, dict[str, Any]]:
    """Extract an optional rate- or concurrency-keyed section with MESSAGES_TARGETS."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    for key in sorted(raw.keys(), key=lambda k: int(k)):
        entries = raw[key]
        if not isinstance(entries, dict):
            continue
        row = {
            target: extract(entries[target], f"{name}[{key}][{target}]")
            for target in MESSAGES_TARGETS
            if isinstance(entries.get(target), dict)
        }
        if row:
            out[str(key)] = row
    return out


def extract_bench_data(full_dir: Path, p50_dir: Path, soak_dir: Path) -> dict[str, Any]:
    """Extract a compact, deterministic benchmark dataset from the three run directories."""
    full_res = _load_json(full_dir / "results.json")
    p50_res = _load_json(p50_dir / "results.json")
    soak_res = _load_json(soak_dir / "results.json")

    full_meta = _load_run_meta(full_dir, full_res)
    p50_meta = _load_run_meta(p50_dir, p50_res)
    soak_meta = _load_run_meta(soak_dir, soak_res)

    # Nonstream
    raw_nonstream = _require_key(full_res, "nonstream", f"{full_dir}/results.json")
    if not isinstance(raw_nonstream, dict) or not raw_nonstream:
        raise ChartError(f"empty 'nonstream' in {full_dir}/results.json")
    nonstream: dict[str, dict[str, Any]] = {}
    for rate_key in sorted(raw_nonstream.keys(), key=lambda k: int(k)):
        targets = raw_nonstream[rate_key]
        if not isinstance(targets, dict):
            raise ChartError(f"invalid nonstream[{rate_key}] in {full_dir}/results.json")
        nonstream[str(rate_key)] = {}
        for target in ("direct", "lumewarp", "litellm"):
            if target in targets and isinstance(targets[target], dict):
                nonstream[str(rate_key)][target] = _extract_target_entry(
                    targets[target], f"nonstream[{rate_key}][{target}]"
                )

    # Stream (optional in synthetic fixtures, extracted when present)
    raw_stream = full_res.get("stream") or {}
    stream: dict[str, dict[str, Any]] = {}
    if isinstance(raw_stream, dict):
        for conc_key in sorted(raw_stream.keys(), key=lambda k: int(k)):
            targets = raw_stream[conc_key]
            if not isinstance(targets, dict):
                continue
            stream[str(conc_key)] = {}
            for target in ("direct", "lumewarp", "litellm"):
                if target in targets and isinstance(targets[target], dict):
                    stream[str(conc_key)][target] = _extract_stream_entry(
                        targets[target], f"stream[{conc_key}][{target}]"
                    )

    # /v1/messages (optional, informational): adds LiteLLM's Rust gateway.
    messages_nonstream = _extract_rate_section(
        full_res.get("messages_nonstream"), "messages_nonstream", _extract_target_entry
    )
    messages_stream = _extract_rate_section(
        full_res.get("messages_stream"), "messages_stream", _extract_stream_entry
    )

    # p50
    raw_p50 = _require_key(p50_res, "p50", f"{p50_dir}/results.json")
    raw_latencies = _require_key(raw_p50, "latencies", f"{p50_dir}/results.json p50")
    p50_latencies: dict[str, dict[str, Any]] = {}
    for lat_key in sorted(raw_latencies.keys(), key=lambda k: int(k)):
        lat_obj = raw_latencies[lat_key]
        targets = _require_key(lat_obj, "targets", f"p50.latencies[{lat_key}]")
        p50_latencies[str(lat_key)] = {}
        for target in ("direct", "lumewarp", "litellm"):
            if target in targets and isinstance(targets[target], dict):
                p50_latencies[str(lat_key)][target] = _extract_target_entry(
                    targets[target], f"p50.latencies[{lat_key}][{target}]"
                )

    p50_out = {
        "rate": int(raw_p50.get("rate", 100)),
        "duration_secs": int(raw_p50.get("duration_secs", 600)),
        "repetitions": int(raw_p50.get("repetitions", 3)),
        "latencies": p50_latencies,
    }

    # Soak
    raw_soak = _require_key(soak_res, "soak", f"{soak_dir}/results.json")
    raw_soak_mem = _require_key(raw_soak, "memory", f"{soak_dir}/results.json soak")
    cpu_rel = raw_soak.get("cpu") or "soak/lumewarp.cpu.csv"
    soak_series = _downsample_soak_csv(soak_dir / cpu_rel)

    soak_out = {
        "rate": int(raw_soak.get("rate", 1000)),
        "duration_secs": int(raw_soak.get("duration_secs", 3600)),
        "rps": round(float(raw_soak.get("rps", 0.0)), 3),
        "error_rate": round(float(raw_soak.get("error_rate", 0.0)), 6),
        "responses": int(raw_soak.get("responses", 0)),
        "memory": {
            "kind": raw_soak_mem.get("kind", "pss"),
            "start_mb": round(float(_require_key(raw_soak_mem, "start_mb", "soak.memory")), 2),
            "end_mb": round(float(_require_key(raw_soak_mem, "end_mb", "soak.memory")), 2),
            "max_mb": round(float(_require_key(raw_soak_mem, "max_mb", "soak.memory")), 2),
            "slope_mb_h": round(float(raw_soak_mem.get("slope_mb_h", 0.0)), 3),
            "slope_last_75pct_mb_h": round(
                float(_require_key(raw_soak_mem, "slope_last_75pct_mb_h", "soak.memory")), 3
            ),
            "threshold_mb_h": round(float(raw_soak_mem.get("threshold_mb_h", 5.0)), 2),
            "flag": bool(raw_soak_mem.get("flag", False)),
        },
        "series": soak_series,
    }

    # Meta
    git_info = full_meta.get("git") or {}
    versions = full_meta.get("versions") or {}
    machine = full_meta.get("machine") or {}
    config = full_meta.get("config") or {}
    cpusets = machine.get("cpusets") or {}

    dates = [
        str(m.get("started_at", ""))[:10]
        for m in (full_meta, p50_meta, soak_meta)
        if m.get("started_at")
    ]
    latest_date = max(dates) if dates else "unknown"

    gateway_cores = (
        _parse_cpuset_count(cpusets.get("gateway"))
        or _parse_cpuset_count(config.get("lumewarp_cpuset"))
        or config.get("litellm_workers")
        or machine.get("nproc")
        or 4
    )

    meta_out = {
        "git_describe": str(git_info.get("describe") or "unknown"),
        "git_sha": str(git_info.get("sha") or "unknown"),
        "litellm_version": str(versions.get("litellm") or "unknown"),
        "machine": {
            "cpu_model": str(machine.get("cpu_model") or "unknown"),
            "nproc": int(machine.get("nproc") or 0),
            "os": str(machine.get("os") or "unknown"),
            "kernel": str(machine.get("kernel") or "unknown"),
            "gateway_cores": int(gateway_cores),
        },
        "runtime": str(config.get("runtime") or "host"),
        "run_ids": {
            "full": str(full_meta.get("run_id") or full_dir.name),
            "p50": str(p50_meta.get("run_id") or p50_dir.name),
            "soak": str(soak_meta.get("run_id") or soak_dir.name),
        },
        "started_at": latest_date,
        "modes": {
            "lumewarp": str(config.get("lumewarp_mode") or "unknown"),
            "litellm": str(config.get("litellm_mode") or "unknown"),
        },
    }

    raw_messages = full_res.get("messages")
    if isinstance(raw_messages, dict) and raw_messages.get("ran"):
        rust = raw_messages.get("litellm_rust") or {}
        meta_out["messages"] = {
            "model": str(raw_messages.get("model") or "unknown"),
            "litellm_rust": {
                "env": str(rust.get("env") or "unknown"),
                "gateway_header": str(rust.get("gateway_header") or "unknown"),
            },
        }

    out: dict[str, Any] = {
        "meta": meta_out,
        "nonstream": nonstream,
        "stream": stream,
        "p50": p50_out,
        "soak": soak_out,
    }
    if messages_nonstream:
        out["messages_nonstream"] = messages_nonstream
    if messages_stream:
        out["messages_stream"] = messages_stream
    return out


def _footer_text(meta: dict[str, Any]) -> str:
    ver = _short_version(str(meta.get("git_describe", "")))
    ll_ver = str(meta.get("litellm_version", "unknown"))
    date = str(meta.get("started_at", "unknown"))
    machine = meta.get("machine") or {}
    cpu = str(machine.get("cpu_model", "unknown"))
    cores = int(machine.get("gateway_cores", 4))
    return f"{ver} \u00b7 LiteLLM {ll_ver} \u00b7 {date} \u00b7 {cpu}, {cores} gateway cores"


def _svg_open(
    chart_id: str,
    height: int,
    title: str,
    desc: str,
    palette: dict[str, str],
    extra_defs: str = "",
) -> list[str]:
    title_id = f"{chart_id}-title"
    desc_id = f"{chart_id}-desc"
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{CHART_WIDTH}" height="{height}" '
        f'viewBox="0 0 {CHART_WIDTH} {height}" role="img" '
        f'aria-labelledby="{title_id} {desc_id}">',
        f"  <title id=\"{title_id}\">{escape(title)}</title>",
        f"  <desc id=\"{desc_id}\">{escape(desc)}</desc>",
        "  <style>",
        f"    text {{ font-family: {FONT_STACK}; }}",
        f"    .title {{ font-size: 14px; font-weight: 600; fill: {palette['text']}; }}",
        f"    .axis-label {{ font-size: 12px; fill: {palette['muted']}; }}",
        f"    .tick {{ font-size: 11px; fill: {palette['muted']}; }}",
        f"    .legend {{ font-size: 12px; fill: {palette['text']}; }}",
        f"    .data-label {{ font-size: 11px; font-weight: 500; }}",
        f"    .note {{ font-size: 10.5px; fill: {palette['muted']}; }}",
        f"    .footer {{ font-size: 10.5px; fill: {palette['muted']}; }}",
        "  </style>",
    ]
    if extra_defs:
        lines.append("  <defs>")
        lines.append(extra_defs)
        lines.append("  </defs>")
    lines.append(
        f'  <rect x="0" y="0" width="{CHART_WIDTH}" height="{height}" rx="8" fill="{palette["bg"]}"/>'
    )
    return lines


def _has_rust(rows: dict[str, Any]) -> bool:
    return any(isinstance(row, dict) and RUST in row for row in rows.values())


def _diamond(x: float, y: float, fill: str, color: str) -> str:
    pts = f"{_fmt(x)},{_fmt(y - 5)} {_fmt(x + 5)},{_fmt(y)} {_fmt(x)},{_fmt(y + 5)} {_fmt(x - 5)},{_fmt(y)}"
    return f'  <polygon points="{pts}" fill="{fill}" stroke="{color}" stroke-width="1.5"/>'


def _three_way_legend(p: dict[str, str], last: str) -> list[str]:
    """Legend row under the title: Lumewarp, LiteLLM Rust, LiteLLM Python, then `last`."""
    lines = [
        f'  <line x1="24" y1="44" x2="44" y2="44" stroke="{p["lumewarp"]}" stroke-width="1.5"/>',
        f'  <circle cx="34" cy="44" r="3.5" fill="{p["lumewarp"]}"/>',
        '  <text x="50" y="48" class="legend">Lumewarp</text>',
        f'  <line x1="124" y1="44" x2="144" y2="44" stroke="{p["litellm_rust"]}" stroke-width="1.5" stroke-dasharray="2 3"/>',
        _diamond(134.0, 44.0, p["litellm_rust"], p["litellm_rust"]),
        '  <text x="150" y="48" class="legend">LiteLLM Rust</text>',
        f'  <line x1="244" y1="44" x2="264" y2="44" stroke="{p["litellm"]}" stroke-width="1.5" stroke-dasharray="5 3"/>',
        f'  <rect x="251" y="41" width="6" height="6" fill="{p["litellm"]}"/>',
        '  <text x="270" y="48" class="legend">LiteLLM Python</text>',
    ]
    if last == "saturated":
        lines += [
            f'  <rect x="382" y="40.5" width="7" height="7" fill="{p["bg"]}" stroke="{p["muted"]}" stroke-width="1.5"/>',
            '  <text x="395" y="48" class="legend">Saturated</text>',
        ]
    else:
        lines += [
            f'  <line x1="382" y1="44" x2="402" y2="44" stroke="{p["reference"]}" stroke-width="1.5" stroke-dasharray="3 3"/>',
            '  <text x="408" y="48" class="legend">Ideal</text>',
        ]
    return lines


def _render_overhead_p99(
    data: dict[str, Any],
    theme: str,
    section: str = "nonstream",
    chart: str = "overhead-p99",
) -> str:
    p = PALETTES[theme]
    nonstream = _require_key(data, section, "bench.json")
    rates = sorted((int(k) for k in nonstream.keys()))
    if not rates:
        raise ChartError(f"{section} has no rates")
    has_rust = _has_rust(nonstream)

    height = 376
    px0, px1 = 72.0, 656.0
    py0, py1 = 56.0, 280.0
    if has_rust:
        # A legend row under the title pushes the plot down.
        height += 16
        py0 += 16.0
        py1 += 16.0

    # Determine log10 bounds
    all_vals: list[float] = []
    for r in rates:
        for t in ("lumewarp", "litellm", RUST):
            entry = nonstream[str(r)].get(t)
            if entry and entry.get("overhead_ms") and entry["overhead_ms"].get("p99") is not None:
                all_vals.append(float(entry["overhead_ms"]["p99"]))

    y_min = LOG_FLOOR_MS
    max_val = max(all_vals) if all_vals else 1000.0
    max_exp = max(2, math.ceil(math.log10(max(max_val, 1.0))))
    y_max = 10.0 ** max_exp
    min_exp = int(round(math.log10(y_min)))

    def x_pos(idx: int) -> float:
        if len(rates) == 1:
            return (px0 + px1) / 2.0
        pad = 48.0
        return (px0 + pad) + idx * ((px1 - px0 - 2 * pad) / (len(rates) - 1))

    def y_pos(val: float) -> float:
        clamped = max(val, y_min)
        log_v = math.log10(clamped)
        frac = (log_v - min_exp) / (max_exp - min_exp)
        return py1 - frac * (py1 - py0)

    # Build description with key numbers
    lw_max_r = str(rates[-1])
    lw_last = nonstream[lw_max_r].get("lumewarp", {})
    ll_last = nonstream[lw_max_r].get("litellm", {})
    lw_v = (lw_last.get("overhead_ms") or {}).get("p99")
    ll_v = (ll_last.get("overhead_ms") or {}).get("p99")
    lw_str = _fmt_ms(lw_v) if lw_v is not None else "n/a"
    ll_str = _fmt_ms(ll_v) if ll_v is not None else "n/a"
    desc = (
        f"Log-scale p99 latency overhead from {rates[0]} to {rates[-1]} RPS. "
        f"At {rates[-1]} RPS, Lumewarp adds {lw_str} while LiteLLM adds {ll_str}"
        f"{' (saturated)' if ll_last.get('saturated') or ll_last.get('overhead_comparable') is False else ''}. "
        f"Values at or below {LOG_FLOOR_MS} ms (measurement noise) are clamped to the {LOG_FLOOR_MS} ms floor."
    )
    title = "p99 Latency Overhead vs. Offered Load"
    if has_rust:
        title = "/v1/messages: p99 Latency Overhead vs. Offered Load"
        parts = []
        for name, key in (("Lumewarp", "lumewarp"), ("LiteLLM Rust", RUST), ("LiteLLM Python", "litellm")):
            row: list[str] = []
            for r in rates:
                entry = nonstream[str(r)].get(key) or {}
                v = (entry.get("overhead_ms") or {}).get("p99")
                if v is None:
                    continue
                sat = entry.get("saturated") or entry.get("overhead_comparable") is False
                row.append(f"{_fmt_ms(v)} at {r}{' (saturated)' if sat else ''}")
            parts.append(f"{name}: {', '.join(row)}")
        desc = (
            f"Log-scale p99 latency overhead of POST /v1/messages from {rates[0]} to {rates[-1]} RPS. "
            + "; ".join(parts)
            + f". Values at or below {LOG_FLOOR_MS} ms are clamped to the {LOG_FLOOR_MS} ms floor."
        )

    lines = _svg_open(
        f"{chart}-{theme}",
        height,
        title,
        desc,
        p,
    )

    # Title
    lines.append(f'  <text x="24" y="28" class="title">{escape(title)}</text>')

    # Legend (top-right, or a row under the title with three gateways)
    if has_rust:
        lines.extend(_three_way_legend(p, "saturated"))
    else:
        lines.extend([
            f'  <line x1="408" y1="24" x2="428" y2="24" stroke="{p["lumewarp"]}" stroke-width="1.5"/>',
            f'  <circle cx="418" cy="24" r="3.5" fill="{p["lumewarp"]}"/>',
            '  <text x="434" y="28" class="legend">Lumewarp</text>',
            f'  <line x1="504" y1="24" x2="524" y2="24" stroke="{p["litellm"]}" stroke-width="1.5" stroke-dasharray="5 3"/>',
            f'  <rect x="511" y="21" width="6" height="6" fill="{p["litellm"]}"/>',
            '  <text x="530" y="28" class="legend">LiteLLM</text>',
            f'  <rect x="588" y="20.5" width="7" height="7" fill="{p["bg"]}" stroke="{p["muted"]}" stroke-width="1.5"/>',
            '  <text x="601" y="28" class="legend">Saturated</text>',
        ])

    # Horizontal gridlines & Y ticks
    for exp in range(min_exp, max_exp + 1):
        val = 10.0 ** exp
        y = y_pos(val)
        lines.append(
            f'  <line x1="{_fmt(px0)}" y1="{_fmt(y)}" x2="{_fmt(px1)}" y2="{_fmt(y)}" '
            f'stroke="{p["grid"]}" stroke-width="1"/>'
        )
        if val >= 1000:
            lbl = f"{int(val // 1000)}k"
        elif val >= 1:
            lbl = f"{int(val)}"
        else:
            lbl = f"{val:g}"
        lines.append(
            f'  <text x="{_fmt(px0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" class="tick">{lbl}</text>'
        )

    # Axes
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py1)}" x2="{_fmt(px1)}" y2="{_fmt(py1)}" '
        f'stroke="{p["muted"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py0)}" x2="{_fmt(px0)}" y2="{_fmt(py1)}" '
        f'stroke="{p["muted"]}" stroke-width="1"/>'
    )

    # X ticks
    for i, r in enumerate(rates):
        x = x_pos(i)
        lines.append(
            f'  <line x1="{_fmt(x)}" y1="{_fmt(py1)}" x2="{_fmt(x)}" y2="{_fmt(py1 + 4)}" '
            f'stroke="{p["muted"]}" stroke-width="1"/>'
        )
        lines.append(
            f'  <text x="{_fmt(x)}" y="{_fmt(py1 + 18)}" text-anchor="middle" class="tick">{_fmt_rate_tick(r)}</text>'
        )

    # Axis labels
    lines.append(
        f'  <text x="{_fmt((px0 + px1) / 2)}" y="{_fmt(py1 + 36)}" text-anchor="middle" class="axis-label">Offered load (RPS)</text>'
    )
    lines.append(
        f'  <text x="20" y="{_fmt((py0 + py1) / 2)}" text-anchor="middle" class="axis-label" '
        f'transform="rotate(-90 20 {_fmt((py0 + py1) / 2)})">p99 overhead (ms, log10)</text>'
    )

    # Plot series
    series = [("lumewarp", p["lumewarp"], ""), ("litellm", p["litellm"], "6 3")]
    if has_rust:
        series.append((RUST, p["litellm_rust"], "2 3"))
    points: dict[str, list[tuple[int, float, float, float, bool]]] = {}
    for target, _, _ in series:
        pts: list[tuple[int, float, float, float, bool]] = []
        for i, r in enumerate(rates):
            entry = nonstream[str(r)].get(target)
            if not entry:
                continue
            ov = entry.get("overhead_ms")
            if not isinstance(ov, dict) or ov.get("p99") is None:
                continue
            raw_v = float(ov["p99"])
            sat = bool(entry.get("saturated", False)) or not bool(
                entry.get("overhead_comparable", True)
            )
            pts.append((i, x_pos(i), y_pos(raw_v), raw_v, sat))
        points[target] = pts

    for target, color, dash in series:
        pts = points[target]
        if len(pts) >= 2:
            d_str = " ".join(f"{_fmt(x)},{_fmt(y)}" for _, x, y, _, _ in pts)
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
            lines.append(
                f'  <polyline fill="none" stroke="{color}" stroke-width="1.5"{dash_attr} points="{d_str}"/>'
            )

        for i, x, y, raw_v, sat in pts:
            fill = p["bg"] if sat else color
            if target == "lumewarp":
                lines.append(
                    f'  <circle cx="{_fmt(x)}" cy="{_fmt(y)}" r="4" fill="{fill}" '
                    f'stroke="{color}" stroke-width="1.5"/>'
                )
            elif target == RUST:
                lines.append(_diamond(x, y, fill, color))
            else:
                lines.append(
                    f'  <rect x="{_fmt(x - 4)}" y="{_fmt(y - 4)}" width="8" height="8" '
                    f'fill="{fill}" stroke="{color}" stroke-width="1.5"/>'
                )

            # Data label
            val_lbl = f"\u2264{LOG_FLOOR_MS:g} ms" if raw_v <= LOG_FLOOR_MS else _fmt_ms(raw_v)
            if target == "lumewarp":
                # Put label above marker
                ly = y - 10.0
                lines.append(
                    f'  <text x="{_fmt(x)}" y="{_fmt(ly)}" text-anchor="middle" '
                    f'class="data-label" fill="{color}">{escape(val_lbl)}</text>'
                )
                if sat:
                    lines.append(
                        f'  <text x="{_fmt(x)}" y="{_fmt(y + 16)}" text-anchor="middle" '
                        f'class="note" fill="{color}">saturated</text>'
                    )
                continue
            twin_key = RUST if target == "litellm" else "litellm"
            twin = next((q for q in points.get(twin_key, []) if q[0] == i), None)
            if twin is not None and abs(twin[2] - y) < 16.0:
                # Both LiteLLMs at about the same height: stack their labels
                # under the lower marker, the larger value first.
                base = max(y, twin[2]) + 18.0
                ly = base if raw_v >= twin[3] else base + 13.0
                lines.append(
                    f'  <text x="{_fmt(x)}" y="{_fmt(ly)}" text-anchor="middle" '
                    f'class="data-label" fill="{color}" stroke="{p["bg"]}" stroke-width="3" '
                    f'paint-order="stroke">{escape(val_lbl)}</text>'
                )
                continue
            # A LiteLLM near the top: put value above if room, else below
            def default_place(py: float) -> tuple[float, float]:
                if py - 14.0 >= py0 + 8.0:
                    return py - 10.0, py + 16.0
                return py + 18.0, py + 30.0

            ly, sat_y = default_place(y)
            if twin is not None and twin[2] < y and ly < y:
                # The twin sits higher: if a label above this marker would run
                # into the twin's marker or the labels under it, go below.
                t_ly, t_sat = default_place(twin[2])
                twin_bottom = twin[2] + 4.0
                if t_ly > twin[2]:
                    twin_bottom = max(twin_bottom, (t_sat if twin[4] else t_ly) + 3.0)
                if ly - 12.0 < twin_bottom:
                    ly, sat_y = y + 18.0, y + 30.0
            lines.append(
                f'  <text x="{_fmt(x)}" y="{_fmt(ly)}" text-anchor="middle" '
                f'class="data-label" fill="{color}">{escape(val_lbl)}</text>'
            )
            if sat:
                lines.append(
                    f'  <text x="{_fmt(x)}" y="{_fmt(sat_y)}" text-anchor="middle" '
                    f'class="note" fill="{p["muted"]}">saturated</text>'
                )

    # Footnote & footer
    if has_rust:
        note = (
            f"Log10 scale; values \u2264 {LOG_FLOOR_MS:g} ms clamped to the floor. "
            f"Hollow markers: saturated.{_rust_note(data)}"
        )
    else:
        note = (
            f"Log10 scale; values \u2264 {LOG_FLOOR_MS:g} ms (measurement noise) clamped to {LOG_FLOOR_MS:g} ms floor. "
            f"Hollow markers indicate saturated runs."
        )
    lines.append(f'  <text x="24" y="{height - 32}" class="note">{note}</text>')
    lines.append(
        f'  <text x="24" y="{height - 14}" class="footer">{escape(_footer_text(data["meta"]))}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _err_span(err: float, p: dict[str, str]) -> str:
    if err <= 0.01:
        return ""
    return f' <tspan class="note" fill="{p["error"]}">{err * 100:.1f}% err</tspan>'


def _rust_note(data: dict[str, Any]) -> str:
    env = ((data.get("meta") or {}).get("messages") or {}).get("litellm_rust", {}).get("env")
    return f" LiteLLM Rust: {escape(env or 'LITELLM_RUST_FIRST=true')}."


def _render_throughput(
    data: dict[str, Any],
    theme: str,
    section: str = "nonstream",
    chart: str = "throughput",
) -> str:
    p = PALETTES[theme]
    nonstream = _require_key(data, section, "bench.json")
    rates = sorted((int(k) for k in nonstream.keys()))
    if not rates:
        raise ChartError(f"{section} has no rates")
    has_rust = _has_rust(nonstream)

    height = 368
    px0, px1 = 72.0, 656.0
    py0, py1 = 56.0, 272.0
    if has_rust:
        height += 16
        py0 += 16.0
        py1 += 16.0

    max_rate = max(rates)
    y_max = max(1000.0, math.ceil(max_rate / 2000.0) * 2000.0)
    tick_step = y_max / 5.0

    def x_pos(idx: int) -> float:
        if len(rates) == 1:
            return (px0 + px1) / 2.0
        pad = 48.0
        return (px0 + pad) + idx * ((px1 - px0 - 2 * pad) / (len(rates) - 1))

    def y_pos(val: float) -> float:
        return py1 - (max(0.0, val) / y_max) * (py1 - py0)

    lw_max = nonstream[str(rates[-1])].get("lumewarp", {})
    ll_max = nonstream[str(rates[-1])].get("litellm", {})
    desc = (
        f"Achieved throughput vs. offered load from {rates[0]} to {rates[-1]} RPS. "
        f"At {rates[-1]} RPS, Lumewarp achieves {_fmt_rps(lw_max.get('rps', 0))} RPS "
        f"({lw_max.get('error_rate', 0) * 100:.1f}% errors) while LiteLLM achieves "
        f"{_fmt_rps(ll_max.get('rps', 0))} RPS ({ll_max.get('error_rate', 0) * 100:.1f}% errors)."
    )
    title = "Achieved Throughput vs. Offered Load"
    if has_rust:
        title = "/v1/messages: Achieved Throughput vs. Offered Load"
        parts = []
        for name, key in (("Lumewarp", "lumewarp"), ("LiteLLM Rust", RUST), ("LiteLLM Python", "litellm")):
            row = [
                f"{_fmt_rps(e.get('rps', 0))} at {r} ({e.get('error_rate', 0) * 100:.1f}% errors)"
                for r in rates
                if (e := nonstream[str(r)].get(key))
            ]
            parts.append(f"{name}: {', '.join(row)}")
        desc = (
            f"Achieved throughput of POST /v1/messages vs. offered load from {rates[0]} to {rates[-1]} RPS. "
            + "; ".join(parts)
            + "."
        )

    lines = _svg_open(
        f"{chart}-{theme}",
        height,
        title,
        desc,
        p,
    )

    lines.append(f'  <text x="24" y="28" class="title">{escape(title)}</text>')

    # Legend
    if has_rust:
        lines.extend(_three_way_legend(p, "ideal"))
    else:
        lines.extend([
            f'  <line x1="396" y1="24" x2="416" y2="24" stroke="{p["lumewarp"]}" stroke-width="1.5"/>',
            f'  <circle cx="406" cy="24" r="3.5" fill="{p["lumewarp"]}"/>',
            '  <text x="422" y="28" class="legend">Lumewarp</text>',
            f'  <line x1="492" y1="24" x2="512" y2="24" stroke="{p["litellm"]}" stroke-width="1.5" stroke-dasharray="5 3"/>',
            f'  <rect x="499" y="21" width="6" height="6" fill="{p["litellm"]}"/>',
            '  <text x="518" y="28" class="legend">LiteLLM</text>',
            f'  <line x1="576" y1="24" x2="596" y2="24" stroke="{p["reference"]}" stroke-width="1.5" stroke-dasharray="3 3"/>',
            '  <text x="602" y="28" class="legend">Ideal</text>',
        ])

    # Horizontal gridlines & Y ticks
    for step_i in range(6):
        val = step_i * tick_step
        y = y_pos(val)
        lines.append(
            f'  <line x1="{_fmt(px0)}" y1="{_fmt(y)}" x2="{_fmt(px1)}" y2="{_fmt(y)}" '
            f'stroke="{p["grid"]}" stroke-width="1"/>'
        )
        lbl = "0" if val == 0 else f"{val / 1000:g}k"
        lines.append(
            f'  <text x="{_fmt(px0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" class="tick">{lbl}</text>'
        )

    # Axes
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py1)}" x2="{_fmt(px1)}" y2="{_fmt(py1)}" '
        f'stroke="{p["muted"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py0)}" x2="{_fmt(px0)}" y2="{_fmt(py1)}" '
        f'stroke="{p["muted"]}" stroke-width="1"/>'
    )

    for i, r in enumerate(rates):
        x = x_pos(i)
        lines.append(
            f'  <line x1="{_fmt(x)}" y1="{_fmt(py1)}" x2="{_fmt(x)}" y2="{_fmt(py1 + 4)}" '
            f'stroke="{p["muted"]}" stroke-width="1"/>'
        )
        lines.append(
            f'  <text x="{_fmt(x)}" y="{_fmt(py1 + 18)}" text-anchor="middle" class="tick">{_fmt_rate_tick(r)}</text>'
        )

    lines.append(
        f'  <text x="{_fmt((px0 + px1) / 2)}" y="{_fmt(py1 + 36)}" text-anchor="middle" class="axis-label">Offered load (RPS)</text>'
    )
    lines.append(
        f'  <text x="20" y="{_fmt((py0 + py1) / 2)}" text-anchor="middle" class="axis-label" '
        f'transform="rotate(-90 20 {_fmt((py0 + py1) / 2)})">Achieved throughput (RPS)</text>'
    )

    # Ideal y=x reference line
    ideal_pts = " ".join(f"{_fmt(x_pos(i))},{_fmt(y_pos(float(r)))}" for i, r in enumerate(rates))
    lines.append(
        f'  <polyline fill="none" stroke="{p["reference"]}" stroke-width="1.5" '
        f'stroke-dasharray="4 4" points="{ideal_pts}"/>'
    )

    # Lumewarp & LiteLLM series
    series = [("lumewarp", p["lumewarp"], ""), ("litellm", p["litellm"], "6 3")]
    if has_rust:
        series.append((RUST, p["litellm_rust"], "2 3"))
    info: dict[str, dict[int, tuple[float, float, float]]] = {}
    for target, _, _ in series:
        info[target] = {}
        for i, r in enumerate(rates):
            entry = nonstream[str(r)].get(target)
            if entry:
                rps = float(entry["rps"])
                info[target][i] = (y_pos(rps), rps, float(entry.get("error_rate", 0.0)))

    def stacked_y(target: str, i: int) -> float | None:
        """Label y for both LiteLLMs at one rate, stacked above the pair, lower value first."""
        if not has_rust or i < 2 or i not in info["litellm"] or i not in info[RUST]:
            return None
        order = sorted(("litellm", RUST), key=lambda t: info[t][i][1])
        y = min(info["litellm"][i][0], info[RUST][i][0]) - 12.0
        return y - 14.0 * order.index(target)

    by_target: dict[str, dict[int, float]] = {}
    for target, color, dash in series:
        pts: list[tuple[float, float, float, float, bool]] = []
        idxs: list[int] = []
        for i, r in enumerate(rates):
            entry = nonstream[str(r)].get(target)
            if not entry:
                continue
            rps = float(entry["rps"])
            err = float(entry.get("error_rate", 0.0))
            sat = bool(entry.get("saturated", False))
            pts.append((x_pos(i), y_pos(rps), rps, err, sat))
            idxs.append(i)
        by_target[target] = {i: pt[2] for i, pt in zip(idxs, pts)}

        if len(pts) >= 2:
            d_str = " ".join(f"{_fmt(x)},{_fmt(y)}" for x, y, _, _, _ in pts)
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
            lines.append(
                f'  <polyline fill="none" stroke="{color}" stroke-width="1.5"{dash_attr} points="{d_str}"/>'
            )

        for idx_pt, (x, y, rps, err, sat) in enumerate(pts):
            fill = p["bg"] if sat else color
            if target == "lumewarp":
                lines.append(
                    f'  <circle cx="{_fmt(x)}" cy="{_fmt(y)}" r="4" fill="{fill}" '
                    f'stroke="{color}" stroke-width="1.5"/>'
                )
                # Label above-left so it doesn't collide with LiteLLM at 300 RPS
                lx = x - 6.0 if idx_pt > 0 else x
                anchor = "end" if idx_pt == len(pts) - 1 else "middle"
                ly = y - 10.0
                lines.append(
                    f'  <text x="{_fmt(lx)}" y="{_fmt(ly)}" text-anchor="{anchor}" '
                    f'class="data-label" fill="{color}">{_fmt_rps(rps)}</text>'
                )
                if err > 0.01:
                    lines.append(
                        f'  <text x="{_fmt(lx)}" y="{_fmt(ly - 13)}" text-anchor="{anchor}" '
                        f'class="note" fill="{p["error"]}">{err * 100:.1f}% err</text>'
                    )
            elif target == RUST:
                lines.append(_diamond(x, y, fill, color))
                i = idxs[idx_pt]
                lw = by_target.get("lumewarp", {}).get(i)
                if not sat and lw and abs(rps - lw) <= 0.02 * lw:
                    continue  # on top of Lumewarp, whose label already says it
                ly = stacked_y(RUST, i)
                ly = y - 12.0 if ly is None else ly
                err_span = _err_span(err, p)
                lines.append(
                    f'  <text x="{_fmt(x)}" y="{_fmt(ly)}" text-anchor="middle" '
                    f'class="data-label" fill="{color}" stroke="{p["bg"]}" stroke-width="3" '
                    f'paint-order="stroke">{_fmt_rps(rps)}{err_span}</text>'
                )
            else:
                lines.append(
                    f'  <rect x="{_fmt(x - 4)}" y="{_fmt(y - 4)}" width="8" height="8" '
                    f'fill="{fill}" stroke="{color}" stroke-width="1.5"/>'
                )
                ly = stacked_y("litellm", idxs[idx_pt])
                if ly is not None:
                    # Both LiteLLMs sit near the floor: stack their labels above the pair.
                    err_span = _err_span(err, p)
                    lines.append(
                        f'  <text x="{_fmt(x)}" y="{_fmt(ly)}" text-anchor="middle" '
                        f'class="data-label" fill="{color}" stroke="{p["bg"]}" stroke-width="3" '
                        f'paint-order="stroke">{_fmt_rps(rps)}{err_span}</text>'
                    )
                    continue
                # At the first rate both points coincide: label LiteLLM on the
                # left so the Lumewarp label above and line to the right stay clear.
                if idx_pt == 0 and err <= 0.01:
                    lx = x - 8.0
                    ly = y + 4.0
                    anchor = "end"
                elif idx_pt == 1 and err <= 0.01:
                    # Right of the marker, below the rising Lumewarp line.
                    lx = x + 8.0
                    ly = y + 4.0
                    anchor = "start"
                else:
                    lx = x
                    ly = y - 12.0
                    anchor = "middle"
                # A background-coloured halo keeps the label readable over the dashed line.
                lines.append(
                    f'  <text x="{_fmt(lx)}" y="{_fmt(ly)}" text-anchor="{anchor}" '
                    f'class="data-label" fill="{color}" stroke="{p["bg"]}" stroke-width="3" '
                    f'paint-order="stroke">{_fmt_rps(rps)}</text>'
                )
                if err > 0.01:
                    lines.append(
                        f'  <text x="{_fmt(lx)}" y="{_fmt(ly - 13)}" text-anchor="{anchor}" '
                        f'class="note" fill="{p["error"]}">{err * 100:.1f}% err</text>'
                    )

    lines.append(
        f'  <text x="24" y="{height - 32}" class="note">'
        f"Hollow markers indicate saturated runs; error rates shown where &gt; 1%."
        f"{_rust_note(data) if has_rust else ''}</text>"
    )
    lines.append(
        f'  <text x="24" y="{height - 14}" class="footer">{escape(_footer_text(data["meta"]))}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _render_low_load(data: dict[str, Any], theme: str) -> str:
    p = PALETTES[theme]
    p50_sec = _require_key(data, "p50", "bench.json")
    latencies = _require_key(p50_sec, "latencies", "bench.json p50")
    rate = int(p50_sec.get("rate", 100))

    lat_keys = sorted(latencies.keys(), key=lambda k: int(k))
    if not lat_keys:
        raise ChartError("p50.latencies is empty")

    # Collect bars: for each mock latency, (p50, p99) x (lumewarp, litellm)
    groups: list[tuple[str, list[tuple[str, float, float]]]] = []
    positive_vals: list[float] = []
    for lk in lat_keys:
        lw = latencies[lk].get("lumewarp") or {}
        ll = latencies[lk].get("litellm") or {}
        lw_ov = lw.get("overhead_ms") or {}
        ll_ov = ll.get("overhead_ms") or {}
        pairs: list[tuple[str, float, float]] = []
        for pct in ("p50", "p99"):
            if lw_ov.get(pct) is None or ll_ov.get(pct) is None:
                raise ChartError(f"low-load: overhead {pct} missing at mock latency {lk} ms")
            lw_v = float(lw_ov[pct])
            ll_v = float(ll_ov[pct])
            pairs.append((pct, lw_v, ll_v))
            if lw_v > 0:
                positive_vals.append(lw_v)
            if ll_v > 0:
                positive_vals.append(ll_v)
        groups.append((lk, pairs))

    max_v = max(positive_vals) if positive_vals else 10.0
    min_v = min(positive_vals) if positive_vals else 0.1
    use_log = (max_v / max(min_v, LOG_FLOOR_MS)) > 10.0

    height = 368
    px0, px1 = 72.0, 656.0
    py0, py1 = 56.0, 264.0

    if use_log:
        min_exp = min(-1, math.floor(math.log10(max(min_v, LOG_FLOOR_MS))))
        max_exp = max(1, math.ceil(math.log10(max(max_v, 1.0))))
        y_min = 10.0 ** min_exp

        def y_pos(val: float) -> float:
            clamped = max(val, y_min)
            frac = (math.log10(clamped) - min_exp) / (max_exp - min_exp)
            return py1 - frac * (py1 - py0)

        y_ticks = [10.0 ** e for e in range(min_exp, max_exp + 1)]
        scale_note = f"Log10 scale (max/min ratio > 10\u00d7); {rate} RPS, median of {p50_sec.get('repetitions', 3)} repetitions."
        y_axis_title = "Overhead (ms, log10)"
    else:
        y_max = max(1.0, math.ceil(max_v * 1.25))

        def y_pos(val: float) -> float:
            return py1 - (max(0.0, val) / y_max) * (py1 - py0)

        y_ticks = [y_max * i / 4.0 for i in range(5)]
        scale_note = f"Linear scale; {rate} RPS, median of {p50_sec.get('repetitions', 3)} repetitions."
        y_axis_title = "Overhead (ms)"

    # Build desc
    desc_parts = []
    for lk, pairs in groups:
        p50_lw, p50_ll = pairs[0][1], pairs[0][2]
        p99_lw, p99_ll = pairs[1][1], pairs[1][2]
        desc_parts.append(
            f"{lk} ms mock: Lumewarp p50 {p50_lw:.2f} ms / p99 {p99_lw:.2f} ms vs "
            f"LiteLLM p50 {p50_ll:.2f} ms / p99 {p99_ll:.2f} ms"
        )
    desc = f"Low-load latency overhead at {rate} RPS. " + "; ".join(desc_parts) + "."

    hatch_id = f"ll-hatch-lowload-{theme}"
    extra_defs = (
        f'    <pattern id="{hatch_id}" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">\n'
        f'      <rect width="6" height="6" fill="{p["litellm"]}" fill-opacity="0.22"/>\n'
        f'      <line x1="0" y1="0" x2="0" y2="6" stroke="{p["litellm"]}" stroke-width="2"/>\n'
        "    </pattern>"
    )

    lines = _svg_open(
        f"low-load-{theme}",
        height,
        f"Low-Load Latency Overhead ({rate} RPS)",
        desc,
        p,
        extra_defs=extra_defs,
    )

    lines.append(f'  <text x="24" y="28" class="title">Low-Load Latency Overhead ({rate} RPS)</text>')

    # Legend
    lines.extend([
        f'  <rect x="468" y="18" width="12" height="12" rx="2" fill="{p["lumewarp"]}"/>',
        '  <text x="486" y="28" class="legend">Lumewarp</text>',
        f'  <rect x="564" y="18" width="12" height="12" rx="2" fill="url(#{hatch_id})" stroke="{p["litellm"]}" stroke-width="1.25"/>',
        '  <text x="582" y="28" class="legend">LiteLLM</text>',
    ])

    # Horizontal gridlines & Y ticks
    for tv in y_ticks:
        y = y_pos(tv)
        lines.append(
            f'  <line x1="{_fmt(px0)}" y1="{_fmt(y)}" x2="{_fmt(px1)}" y2="{_fmt(y)}" '
            f'stroke="{p["grid"]}" stroke-width="1"/>'
        )
        lbl = f"{tv:g}"
        lines.append(
            f'  <text x="{_fmt(px0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" class="tick">{lbl}</text>'
        )

    # Axes
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py1)}" x2="{_fmt(px1)}" y2="{_fmt(py1)}" '
        f'stroke="{p["muted"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py0)}" x2="{_fmt(px0)}" y2="{_fmt(py1)}" '
        f'stroke="{p["muted"]}" stroke-width="1"/>'
    )

    # Grouped bars
    n_groups = len(groups)
    group_w = (px1 - px0) / n_groups
    bar_w = 40.0
    inner_gap = 8.0
    sub_gap = 28.0

    for gi, (lk, pairs) in enumerate(groups):
        gx_center = px0 + (gi + 0.5) * group_w
        if gi > 0:
            div_x = px0 + gi * group_w
            lines.append(
                f'  <line x1="{_fmt(div_x)}" y1="{_fmt(py0)}" x2="{_fmt(div_x)}" y2="{_fmt(py1)}" '
                f'stroke="{p["grid"]}" stroke-width="1" stroke-dasharray="3 3"/>'
            )

        pair_w = 2 * bar_w + inner_gap
        total_w = len(pairs) * pair_w + (len(pairs) - 1) * sub_gap
        start_x = gx_center - total_w / 2.0

        for pi, (pct, lw_v, ll_v) in enumerate(pairs):
            bx0 = start_x + pi * (pair_w + sub_gap)
            # Lumewarp bar
            lw_y = y_pos(lw_v)
            lw_h = max(2.0, py1 - lw_y)
            lines.append(
                f'  <rect x="{_fmt(bx0)}" y="{_fmt(lw_y)}" width="{_fmt(bar_w)}" height="{_fmt(lw_h)}" '
                f'rx="2" fill="{p["lumewarp"]}"/>'
            )
            lines.append(
                f'  <text x="{_fmt(bx0 + bar_w / 2)}" y="{_fmt(lw_y - 6)}" text-anchor="middle" '
                f'class="data-label" fill="{p["lumewarp"]}">{lw_v:.2f}</text>'
            )

            # LiteLLM bar
            bx1 = bx0 + bar_w + inner_gap
            ll_y = y_pos(ll_v)
            ll_h = max(2.0, py1 - ll_y)
            lines.append(
                f'  <rect x="{_fmt(bx1)}" y="{_fmt(ll_y)}" width="{_fmt(bar_w)}" height="{_fmt(ll_h)}" '
                f'rx="2" fill="url(#{hatch_id})" stroke="{p["litellm"]}" stroke-width="1.25"/>'
            )
            lines.append(
                f'  <text x="{_fmt(bx1 + bar_w / 2)}" y="{_fmt(ll_y - 6)}" text-anchor="middle" '
                f'class="data-label" fill="{p["litellm"]}">{ll_v:.2f}</text>'
            )

            # Sub-group label (p50 / p99)
            lines.append(
                f'  <text x="{_fmt(bx0 + pair_w / 2)}" y="{_fmt(py1 + 16)}" text-anchor="middle" '
                f'class="tick">{pct}</text>'
            )

        # Group label (mock latency)
        lines.append(
            f'  <text x="{_fmt(gx_center)}" y="{_fmt(py1 + 36)}" text-anchor="middle" '
            f'class="axis-label">{lk} ms mock upstream</text>'
        )

    lines.append(
        f'  <text x="20" y="{_fmt((py0 + py1) / 2)}" text-anchor="middle" class="axis-label" '
        f'transform="rotate(-90 20 {_fmt((py0 + py1) / 2)})">{y_axis_title}</text>'
    )
    lines.append(f'  <text x="24" y="{height - 32}" class="note">{escape(scale_note)}</text>')
    lines.append(
        f'  <text x="24" y="{height - 14}" class="footer">{escape(_footer_text(data["meta"]))}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _highest_sustained_entry(
    nonstream: dict[str, dict[str, Any]], target: str
) -> tuple[int, dict[str, Any]]:
    rates = sorted(int(k) for k in nonstream.keys())
    sustained: list[tuple[int, dict[str, Any]]] = []
    fallback: list[tuple[int, dict[str, Any]]] = []
    for r in rates:
        entry = nonstream[str(r)].get(target)
        if not entry:
            continue
        fallback.append((r, entry))
        if not entry.get("saturated", False):
            sustained.append((r, entry))
    if sustained:
        return sustained[-1]
    if fallback:
        return fallback[0]
    raise ChartError(f"no nonstream data found for target '{target}'")


def _render_resources(data: dict[str, Any], theme: str) -> str:
    p = PALETTES[theme]
    nonstream = _require_key(data, "nonstream", "bench.json")
    lw_rate, lw_entry = _highest_sustained_entry(nonstream, "lumewarp")
    ll_rate, ll_entry = _highest_sustained_entry(nonstream, "litellm")

    lw_cpu = float((lw_entry.get("cpu") or {}).get("avg_pct") or 0.0)
    ll_cpu = float((ll_entry.get("cpu") or {}).get("avg_pct") or 0.0)
    lw_mem = float((lw_entry.get("cpu") or {}).get("max_mem_mb") or 0.0)
    ll_mem = float((ll_entry.get("cpu") or {}).get("max_mem_mb") or 0.0)
    lw_kind = _fmt_mem_kind(lw_entry.get("mem_kind"))
    ll_kind = _fmt_mem_kind(ll_entry.get("mem_kind"))

    cores = int((data.get("meta") or {}).get("machine", {}).get("gateway_cores", 4))
    cpu_cap = cores * 100.0

    height = 360
    py0, py1 = 72.0, 264.0

    hatch_id = f"ll-hatch-res-{theme}"
    extra_defs = (
        f'    <pattern id="{hatch_id}" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">\n'
        f'      <rect width="6" height="6" fill="{p["litellm"]}" fill-opacity="0.22"/>\n'
        f'      <line x1="0" y1="0" x2="0" y2="6" stroke="{p["litellm"]}" stroke-width="2"/>\n'
        "    </pattern>"
    )

    desc = (
        f"Resource usage at highest sustained offered load. "
        f"CPU (avg % of one core): Lumewarp {lw_cpu:.1f}% at {_fmt_rate_tick(lw_rate)} RPS, "
        f"LiteLLM {ll_cpu:.1f}% at {_fmt_rate_tick(ll_rate)} RPS ({cores}-core cap = {cpu_cap:.0f}%). "
        f"Peak memory: Lumewarp {lw_mem:.0f} MiB ({lw_kind}), LiteLLM {ll_mem:.0f} MiB ({ll_kind})."
    )

    lines = _svg_open(
        f"resources-{theme}",
        height,
        "Resource Usage at Peak Sustained Load",
        desc,
        p,
        extra_defs=extra_defs,
    )

    lines.append('  <text x="24" y="28" class="title">Resource Usage at Peak Sustained Load</text>')

    # Legend
    lines.extend([
        f'  <rect x="468" y="18" width="12" height="12" rx="2" fill="{p["lumewarp"]}"/>',
        '  <text x="486" y="28" class="legend">Lumewarp</text>',
        f'  <rect x="564" y="18" width="12" height="12" rx="2" fill="url(#{hatch_id})" stroke="{p["litellm"]}" stroke-width="1.25"/>',
        '  <text x="582" y="28" class="legend">LiteLLM</text>',
    ])

    # Panel 1: CPU
    c_x0, c_x1 = 64.0, 312.0
    cpu_ymax = max(cpu_cap, math.ceil(max(lw_cpu, ll_cpu, 100.0) / 100.0) * 100.0)
    # Give slight headroom above cpu_cap for labels
    cpu_scale_max = cpu_ymax * 1.12

    def cpu_y(val: float) -> float:
        return py1 - (max(0.0, val) / cpu_scale_max) * (py1 - py0)

    lines.append(
        f'  <text x="{_fmt((c_x0 + c_x1) / 2)}" y="56" text-anchor="middle" class="axis-label">CPU (% of 1 core, avg)</text>'
    )
    step = 100.0 if cpu_ymax <= 500 else 200.0
    v = 0.0
    while v <= cpu_ymax + 0.1:
        y = cpu_y(v)
        lines.append(
            f'  <line x1="{_fmt(c_x0)}" y1="{_fmt(y)}" x2="{_fmt(c_x1)}" y2="{_fmt(y)}" '
            f'stroke="{p["grid"]}" stroke-width="1"/>'
        )
        lines.append(
            f'  <text x="{_fmt(c_x0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" class="tick">{v:.0f}%</text>'
        )
        v += step

    # Core cap reference line
    cap_y = cpu_y(cpu_cap)
    lines.append(
        f'  <line x1="{_fmt(c_x0)}" y1="{_fmt(cap_y)}" x2="{_fmt(c_x1)}" y2="{_fmt(cap_y)}" '
        f'stroke="{p["reference"]}" stroke-width="1.25" stroke-dasharray="4 3"/>'
    )
    lines.append(
        f'  <text x="{_fmt(c_x0 + 4)}" y="{_fmt(cap_y - 4)}" text-anchor="start" class="note">{cores}-core cap</text>'
    )

    # Panel 1 axes
    lines.append(
        f'  <line x1="{_fmt(c_x0)}" y1="{_fmt(py1)}" x2="{_fmt(c_x1)}" y2="{_fmt(py1)}" stroke="{p["muted"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="{_fmt(c_x0)}" y1="{_fmt(py0)}" x2="{_fmt(c_x0)}" y2="{_fmt(py1)}" stroke="{p["muted"]}" stroke-width="1"/>'
    )

    bar_w = 56.0
    c_lw_x = c_x0 + 48.0
    c_ll_x = c_x1 - 48.0 - bar_w

    # Lumewarp CPU bar
    y_lw_c = cpu_y(lw_cpu)
    lines.append(
        f'  <rect x="{_fmt(c_lw_x)}" y="{_fmt(y_lw_c)}" width="{_fmt(bar_w)}" height="{_fmt(max(2.0, py1 - y_lw_c))}" '
        f'rx="2" fill="{p["lumewarp"]}"/>'
    )
    lines.append(
        f'  <text x="{_fmt(c_lw_x + bar_w / 2)}" y="{_fmt(y_lw_c - 6)}" text-anchor="middle" '
        f'class="data-label" fill="{p["lumewarp"]}">{lw_cpu:.1f}%</text>'
    )
    lines.append(
        f'  <text x="{_fmt(c_lw_x + bar_w / 2)}" y="{_fmt(py1 + 16)}" text-anchor="middle" class="tick">Lumewarp</text>'
    )
    lines.append(
        f'  <text x="{_fmt(c_lw_x + bar_w / 2)}" y="{_fmt(py1 + 30)}" text-anchor="middle" class="note">@ {_fmt_rate_tick(lw_rate)} RPS</text>'
    )

    # LiteLLM CPU bar
    y_ll_c = cpu_y(ll_cpu)
    lines.append(
        f'  <rect x="{_fmt(c_ll_x)}" y="{_fmt(y_ll_c)}" width="{_fmt(bar_w)}" height="{_fmt(max(2.0, py1 - y_ll_c))}" '
        f'rx="2" fill="url(#{hatch_id})" stroke="{p["litellm"]}" stroke-width="1.25"/>'
    )
    lines.append(
        f'  <text x="{_fmt(c_ll_x + bar_w / 2)}" y="{_fmt(y_ll_c - 6)}" text-anchor="middle" '
        f'class="data-label" fill="{p["litellm"]}">{ll_cpu:.1f}%</text>'
    )
    lines.append(
        f'  <text x="{_fmt(c_ll_x + bar_w / 2)}" y="{_fmt(py1 + 16)}" text-anchor="middle" class="tick">LiteLLM</text>'
    )
    lines.append(
        f'  <text x="{_fmt(c_ll_x + bar_w / 2)}" y="{_fmt(py1 + 30)}" text-anchor="middle" class="note">@ {_fmt_rate_tick(ll_rate)} RPS</text>'
    )

    # Panel 2: Memory
    m_x0, m_x1 = 408.0, 656.0
    mem_max = max(lw_mem, ll_mem, 100.0)
    if mem_max >= 2000:
        mem_tick_step = 2000.0
        mem_ymax = math.ceil(mem_max / 2000.0) * 2000.0
    elif mem_max >= 500:
        mem_tick_step = 500.0
        mem_ymax = math.ceil(mem_max / 500.0) * 500.0
    else:
        mem_tick_step = 100.0
        mem_ymax = math.ceil(mem_max / 100.0) * 100.0

    def mem_y(val: float) -> float:
        return py1 - (max(0.0, val) / mem_ymax) * (py1 - py0)

    lines.append(
        f'  <text x="{_fmt((m_x0 + m_x1) / 2)}" y="56" text-anchor="middle" class="axis-label">Peak Memory (MiB)</text>'
    )
    mv = 0.0
    while mv <= mem_ymax + 0.1:
        y = mem_y(mv)
        lines.append(
            f'  <line x1="{_fmt(m_x0)}" y1="{_fmt(y)}" x2="{_fmt(m_x1)}" y2="{_fmt(y)}" '
            f'stroke="{p["grid"]}" stroke-width="1"/>'
        )
        lbl = "0" if mv == 0 else (f"{mv / 1000:g}k" if mv >= 1000 else f"{mv:.0f}")
        lines.append(
            f'  <text x="{_fmt(m_x0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" class="tick">{lbl}</text>'
        )
        mv += mem_tick_step

    # Panel 2 axes
    lines.append(
        f'  <line x1="{_fmt(m_x0)}" y1="{_fmt(py1)}" x2="{_fmt(m_x1)}" y2="{_fmt(py1)}" stroke="{p["muted"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="{_fmt(m_x0)}" y1="{_fmt(py0)}" x2="{_fmt(m_x0)}" y2="{_fmt(py1)}" stroke="{p["muted"]}" stroke-width="1"/>'
    )

    m_lw_x = m_x0 + 48.0
    m_ll_x = m_x1 - 48.0 - bar_w

    # Lumewarp Memory bar
    y_lw_m = mem_y(lw_mem)
    lines.append(
        f'  <rect x="{_fmt(m_lw_x)}" y="{_fmt(y_lw_m)}" width="{_fmt(bar_w)}" height="{_fmt(max(2.0, py1 - y_lw_m))}" '
        f'rx="2" fill="{p["lumewarp"]}"/>'
    )
    lines.append(
        f'  <text x="{_fmt(m_lw_x + bar_w / 2)}" y="{_fmt(y_lw_m - 6)}" text-anchor="middle" '
        f'class="data-label" fill="{p["lumewarp"]}">{lw_mem:,.0f} MiB</text>'
    )
    lines.append(
        f'  <text x="{_fmt(m_lw_x + bar_w / 2)}" y="{_fmt(py1 + 16)}" text-anchor="middle" class="tick">Lumewarp</text>'
    )
    lines.append(
        f'  <text x="{_fmt(m_lw_x + bar_w / 2)}" y="{_fmt(py1 + 30)}" text-anchor="middle" class="note">{escape(lw_kind)}</text>'
    )

    # LiteLLM Memory bar
    y_ll_m = mem_y(ll_mem)
    lines.append(
        f'  <rect x="{_fmt(m_ll_x)}" y="{_fmt(y_ll_m)}" width="{_fmt(bar_w)}" height="{_fmt(max(2.0, py1 - y_ll_m))}" '
        f'rx="2" fill="url(#{hatch_id})" stroke="{p["litellm"]}" stroke-width="1.25"/>'
    )
    lines.append(
        f'  <text x="{_fmt(m_ll_x + bar_w / 2)}" y="{_fmt(y_ll_m - 6)}" text-anchor="middle" '
        f'class="data-label" fill="{p["litellm"]}">{ll_mem:,.0f} MiB</text>'
    )
    lines.append(
        f'  <text x="{_fmt(m_ll_x + bar_w / 2)}" y="{_fmt(py1 + 16)}" text-anchor="middle" class="tick">LiteLLM</text>'
    )
    lines.append(
        f'  <text x="{_fmt(m_ll_x + bar_w / 2)}" y="{_fmt(py1 + 30)}" text-anchor="middle" class="note">{escape(ll_kind)}</text>'
    )

    lines.append(
        f'  <text x="24" y="{height - 32}" class="note">'
        f"CPU is avg % of one core; memory is peak MiB at each gateway&apos;s highest sustained offered load.</text>"
    )
    lines.append(
        f'  <text x="24" y="{height - 14}" class="footer">{escape(_footer_text(data["meta"]))}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _render_soak_memory(data: dict[str, Any], theme: str) -> str:
    p = PALETTES[theme]
    soak = _require_key(data, "soak", "bench.json")
    mem = _require_key(soak, "memory", "bench.json soak")
    series = _require_key(soak, "series", "bench.json soak")
    if not isinstance(series, list) or len(series) < 2:
        raise ChartError("soak.series must contain at least 2 points")

    rate = int(soak.get("rate", 1000))
    dur_min = max(1.0, float(soak.get("duration_secs", 3600)) / 60.0)
    kind = _fmt_mem_kind(mem.get("kind"))
    start_mb = float(mem["start_mb"])
    end_mb = float(mem["end_mb"])
    max_mb = float(mem["max_mb"])
    slope_75 = float(mem["slope_last_75pct_mb_h"])
    threshold = float(mem.get("threshold_mb_h", 5.0))

    height = 360
    px0, px1 = 72.0, 656.0
    py0, py1 = 56.0, 264.0

    y_max = max(10.0, math.ceil(max(max_mb, end_mb, start_mb) * 1.25 / 10.0) * 10.0)
    y_step = 10.0 if y_max <= 60 else math.ceil(y_max / 40.0) * 10.0

    def x_pos(t_min: float) -> float:
        return px0 + (min(max(t_min, 0.0), dur_min) / dur_min) * (px1 - px0)

    def y_pos(mb: float) -> float:
        return py1 - (max(0.0, mb) / y_max) * (py1 - py0)

    desc = (
        f"Lumewarp {kind} memory over a {dur_min:.0f}-minute soak at {_fmt_rate_tick(rate)} RPS: "
        f"{start_mb:.1f} MiB at start to {end_mb:.1f} MiB at end (max {max_mb:.1f} MiB), "
        f"last-75% slope {slope_75:.2f} MB/h (gate < {threshold:g} MB/h)."
    )

    lines = _svg_open(
        f"soak-memory-{theme}",
        height,
        f"Lumewarp Memory Stability ({dur_min:.0f}-Min Soak, {_fmt_rate_tick(rate)} RPS)",
        desc,
        p,
    )

    lines.append(
        f'  <text x="24" y="28" class="title">Lumewarp Memory Stability ({dur_min:.0f}-Min Soak, {_fmt_rate_tick(rate)} RPS)</text>'
    )

    # Legend
    lines.extend([
        f'  <line x1="428" y1="24" x2="448" y2="24" stroke="{p["lumewarp"]}" stroke-width="1.5"/>',
        f'  <text x="454" y="28" class="legend">Lumewarp ({escape(kind)})</text>',
        f'  <line x1="558" y1="24" x2="578" y2="24" stroke="{p["reference"]}" stroke-width="1.5" stroke-dasharray="4 3"/>',
        '  <text x="584" y="28" class="legend">75% window</text>',
    ])

    # Horizontal gridlines & Y ticks
    yv = 0.0
    while yv <= y_max + 0.1:
        y = y_pos(yv)
        lines.append(
            f'  <line x1="{_fmt(px0)}" y1="{_fmt(y)}" x2="{_fmt(px1)}" y2="{_fmt(y)}" '
            f'stroke="{p["grid"]}" stroke-width="1"/>'
        )
        lines.append(
            f'  <text x="{_fmt(px0 - 8)}" y="{_fmt(y + 4)}" text-anchor="end" class="tick">{yv:.0f}</text>'
        )
        yv += y_step

    # Vertical dashed line at 25% elapsed (start of last-75% slope window)
    win_start_min = dur_min * 0.25
    win_x = x_pos(win_start_min)
    lines.append(
        f'  <line x1="{_fmt(win_x)}" y1="{_fmt(py0)}" x2="{_fmt(win_x)}" y2="{_fmt(py1)}" '
        f'stroke="{p["reference"]}" stroke-width="1.25" stroke-dasharray="4 3"/>'
    )

    # Axes
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py1)}" x2="{_fmt(px1)}" y2="{_fmt(py1)}" stroke="{p["muted"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="{_fmt(px0)}" y1="{_fmt(py0)}" x2="{_fmt(px0)}" y2="{_fmt(py1)}" stroke="{p["muted"]}" stroke-width="1"/>'
    )

    # X ticks (every 10 min for 60 min)
    x_step = 10.0 if dur_min >= 40 else max(1.0, round(dur_min / 6.0))
    xt = 0.0
    while xt <= dur_min + 0.01:
        x = x_pos(xt)
        lines.append(
            f'  <line x1="{_fmt(x)}" y1="{_fmt(py1)}" x2="{_fmt(x)}" y2="{_fmt(py1 + 4)}" stroke="{p["muted"]}" stroke-width="1"/>'
        )
        lines.append(
            f'  <text x="{_fmt(x)}" y="{_fmt(py1 + 18)}" text-anchor="middle" class="tick">{xt:.0f}</text>'
        )
        xt += x_step

    lines.append(
        f'  <text x="{_fmt((px0 + px1) / 2)}" y="{_fmt(py1 + 36)}" text-anchor="middle" class="axis-label">Elapsed time (minutes)</text>'
    )
    lines.append(
        f'  <text x="20" y="{_fmt((py0 + py1) / 2)}" text-anchor="middle" class="axis-label" '
        f'transform="rotate(-90 20 {_fmt((py0 + py1) / 2)})">Memory (MiB, {escape(kind)})</text>'
    )

    # Memory polyline
    pts_str = " ".join(f"{_fmt(x_pos(float(pt[0])))},{_fmt(y_pos(float(pt[1])))}" for pt in series)
    lines.append(
        f'  <polyline fill="none" stroke="{p["lumewarp"]}" stroke-width="1.5" points="{pts_str}"/>'
    )

    # Start and end markers
    sx, sy = x_pos(float(series[0][0])), y_pos(float(series[0][1]))
    ex, ey = x_pos(float(series[-1][0])), y_pos(float(series[-1][1]))
    lines.append(
        f'  <circle cx="{_fmt(sx)}" cy="{_fmt(sy)}" r="3.5" fill="{p["lumewarp"]}"/>'
    )
    lines.append(
        f'  <text x="{_fmt(sx + 8)}" y="{_fmt(sy + 4)}" text-anchor="start" '
        f'class="data-label" fill="{p["lumewarp"]}">{start_mb:.1f} MiB</text>'
    )
    lines.append(
        f'  <circle cx="{_fmt(ex)}" cy="{_fmt(ey)}" r="3.5" fill="{p["lumewarp"]}"/>'
    )
    lines.append(
        f'  <text x="{_fmt(ex - 6)}" y="{_fmt(ey - 10)}" text-anchor="end" '
        f'class="data-label" fill="{p["lumewarp"]}">{end_mb:.1f} MiB</text>'
    )

    # Last-75% slope annotation
    sign = "+" if slope_75 >= 0 else ""
    lines.append(
        f'  <text x="{_fmt(win_x + 8)}" y="{_fmt(py0 + 16)}" text-anchor="start" '
        f'class="data-label" fill="{p["text"]}">'
        f"Last-75% slope: {sign}{slope_75:.2f} MB/h (gate &lt; {threshold:g} MB/h)</text>"
    )

    total_reqs = int(soak.get("responses") or round(soak.get("rps", 0) * soak.get("duration_secs", 0)))
    err_pct = float(soak.get("error_rate", 0.0)) * 100.0
    lines.append(
        f'  <text x="24" y="{height - 32}" class="note">'
        f"Downsampled to 30 s intervals; {err_pct:g}% errors across {total_reqs:,} requests.</text>"
    )
    lines.append(
        f'  <text x="24" y="{height - 14}" class="footer">{escape(_footer_text(data["meta"]))}</text>'
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


RENDERERS = {
    "overhead-p99": _render_overhead_p99,
    "throughput": _render_throughput,
    "low-load": _render_low_load,
    "resources": _render_resources,
    "soak-memory": _render_soak_memory,
    "messages-overhead-p99": lambda data, theme: _render_overhead_p99(
        data, theme, "messages_nonstream", "messages-overhead-p99"
    ),
    "messages-throughput": lambda data, theme: _render_throughput(
        data, theme, "messages_nonstream", "messages-throughput"
    ),
}


def chart_names(data: dict[str, Any]) -> tuple[str, ...]:
    """The charts bench.json supports: the messages pair only when it has those scenarios."""
    if data.get("messages_nonstream"):
        return CHART_NAMES + MESSAGES_CHART_NAMES
    return CHART_NAMES


def render_all(data: dict[str, Any]) -> dict[str, str]:
    """Render every chart in light and dark variants, returning {filename: svg_text}."""
    outputs: dict[str, str] = {}
    for name in chart_names(data):
        fn = RENDERERS[name]
        for theme in ("light", "dark"):
            outputs[f"{name}-{theme}.svg"] = fn(data, theme)
    return outputs


def write_or_check_charts(
    data: dict[str, Any], out_dir: Path, check: bool = False
) -> list[str]:
    """Write rendered SVGs to out_dir, or verify them in check mode.

    Returns a list of mismatched/missing filenames (always empty when check=False).
    """
    rendered = render_all(data)
    if check:
        diffs: list[str] = []
        for fname in sorted(rendered.keys()):
            fpath = out_dir / fname
            if not fpath.is_file():
                diffs.append(f"{fname} (missing)")
                continue
            existing = fpath.read_text(encoding="utf-8")
            if existing != rendered[fname]:
                diffs.append(f"{fname} (differs)")
        if out_dir.is_dir():
            for stray in sorted(out_dir.glob("*.svg")):
                if stray.name not in rendered:
                    diffs.append(f"{stray.name} (unexpected)")
        return diffs

    out_dir.mkdir(parents=True, exist_ok=True)
    for fname, content in sorted(rendered.items()):
        (out_dir / fname).write_text(content, encoding="utf-8", newline="\n")
    return []


def _synthetic_messages() -> dict[str, dict[str, Any]]:
    """/v1/messages rows shaped like a real run: Rust holds 1000 RPS, then queues."""

    def row(rps: float, p99: float, err: float = 0.0, sat: bool = False) -> dict[str, Any]:
        return {
            "rps": rps,
            "error_rate": err,
            "latency_ms": {"p50": 51.0 + p99 / 2, "p90": 51.0 + p99, "p99": 52.0 + p99},
            "overhead_ms": {"p50": p99 / 2, "p90": p99, "p99": p99},
            "saturated": sat,
            "overhead_comparable": not sat,
            "cpu": {"avg_pct": 50.0, "max_pct": 60.0, "avg_mem_mb": 190.0, "max_mem_mb": 200.0},
            "mem_kind": "cgroup_anon",
        }

    return {
        "300": {"lumewarp": row(300.0, 0.14), "litellm": row(210.0, 9314.0, sat=True), RUST: row(300.0, 2.78)},
        "1000": {"lumewarp": row(1000.0, 0.06), "litellm": row(193.0, 24501.0, sat=True), RUST: row(1000.0, 5.37)},
        "5000": {
            "lumewarp": row(4997.0, 0.01),
            "litellm": row(196.0, 28822.0, 0.078, True),
            RUST: row(466.0, 24607.0, sat=True),
        },
        "10000": {
            "lumewarp": row(9990.0, 4.58),
            "litellm": row(330.0, 28996.0, 0.188, True),
            RUST: row(536.0, 27960.0, 0.074, True),
        },
    }


def _synthetic_fixture() -> dict[str, Any]:
    return {
        "meta": {
            "git_describe": "v0.5.0-1-gdeadbee",
            "git_sha": "deadbee",
            "litellm_version": "1.111.0",
            "machine": {
                "cpu_model": "Synthetic CPU",
                "nproc": 16,
                "os": "Linux",
                "kernel": "6.8",
                "gateway_cores": 4,
            },
            "runtime": "host",
            "run_ids": {"full": "syn-full", "p50": "syn-p50", "soak": "syn-soak"},
            "started_at": "2026-11-30",
            "modes": {"lumewarp": "control-plane", "litellm": "quickstart"},
            "messages": {
                "model": "claude-sonnet-4-5",
                "litellm_rust": {"env": "LITELLM_RUST_FIRST=true", "gateway_header": "rust"},
            },
        },
        "messages_nonstream": _synthetic_messages(),
        "nonstream": {
            "300": {
                "lumewarp": {
                    "rps": 300.0,
                    "error_rate": 0.0,
                    "latency_ms": {"p50": 51.0, "p90": 51.5, "p99": 52.0},
                    "overhead_ms": {"p50": 0.1, "p90": 0.1, "p99": 0.08},
                    "saturated": False,
                    "overhead_comparable": True,
                    "cpu": {"avg_pct": 15.0, "max_pct": 18.0, "avg_mem_mb": 180.0, "max_mem_mb": 181.0},
                    "mem_kind": "pss",
                },
                "litellm": {
                    "rps": 299.9,
                    "error_rate": 0.0,
                    "latency_ms": {"p50": 430.0, "p90": 540.0, "p99": 610.0},
                    "overhead_ms": {"p50": 380.0, "p90": 490.0, "p99": 560.0},
                    "saturated": False,
                    "overhead_comparable": True,
                    "cpu": {"avg_pct": 394.0, "max_pct": 400.0, "avg_mem_mb": 5090.0, "max_mem_mb": 5100.0},
                    "mem_kind": "cgroup_anon",
                },
            },
            "1000": {
                "lumewarp": {
                    "rps": 999.8,
                    "error_rate": 0.0,
                    "latency_ms": {"p50": 51.1, "p90": 51.6, "p99": 52.0},
                    "overhead_ms": {"p50": 0.1, "p90": 0.05, "p99": -0.02},
                    "saturated": False,
                    "overhead_comparable": True,
                    "cpu": {"avg_pct": 28.0, "max_pct": 31.0, "avg_mem_mb": 175.0, "max_mem_mb": 176.0},
                    "mem_kind": "pss",
                },
                "litellm": {
                    "rps": 327.0,
                    "error_rate": 0.0,
                    "latency_ms": {"p50": 10800.0, "p90": 18700.0, "p99": 20500.0},
                    "overhead_ms": {"p50": 10750.0, "p90": 18650.0, "p99": 20450.0},
                    "saturated": True,
                    "overhead_comparable": False,
                    "cpu": {"avg_pct": 396.0, "max_pct": 400.0, "avg_mem_mb": 5050.0, "max_mem_mb": 5070.0},
                    "mem_kind": "cgroup_anon",
                },
            },
            "5000": {
                "lumewarp": {
                    "rps": 4997.0,
                    "error_rate": 0.0,
                    "latency_ms": {"p50": 51.2, "p90": 51.8, "p99": 52.3},
                    "overhead_ms": {"p50": 0.15, "p90": 0.05, "p99": 0.03},
                    "saturated": False,
                    "overhead_comparable": True,
                    "cpu": {"avg_pct": 64.0, "max_pct": 70.0, "avg_mem_mb": 178.0, "max_mem_mb": 179.0},
                    "mem_kind": "pss",
                },
                "litellm": {
                    "rps": 304.0,
                    "error_rate": 0.064,
                    "latency_ms": {"p50": 18500.0, "p90": 26500.0, "p99": 28300.0},
                    "overhead_ms": {"p50": 18450.0, "p90": 26450.0, "p99": 28240.0},
                    "saturated": True,
                    "overhead_comparable": False,
                    "cpu": {"avg_pct": 392.0, "max_pct": 395.0, "avg_mem_mb": 5080.0, "max_mem_mb": 5085.0},
                    "mem_kind": "cgroup_anon",
                },
            },
            "10000": {
                "lumewarp": {
                    "rps": 9990.0,
                    "error_rate": 0.0,
                    "latency_ms": {"p50": 51.4, "p90": 51.9, "p99": 52.6},
                    "overhead_ms": {"p50": 0.14, "p90": 0.17, "p99": 0.36},
                    "saturated": False,
                    "overhead_comparable": True,
                    "cpu": {"avg_pct": 98.4, "max_pct": 105.0, "avg_mem_mb": 194.0, "max_mem_mb": 195.0},
                    "mem_kind": "pss",
                },
                "litellm": {
                    "rps": 461.0,
                    "error_rate": 0.386,
                    "latency_ms": {"p50": 19260.0, "p90": 26800.0, "p99": 28640.0},
                    "overhead_ms": {"p50": 19210.0, "p90": 26750.0, "p99": 28590.0},
                    "saturated": True,
                    "overhead_comparable": False,
                    "cpu": {"avg_pct": 390.0, "max_pct": 394.0, "avg_mem_mb": 5055.0, "max_mem_mb": 5068.0},
                    "mem_kind": "cgroup_anon",
                },
            },
        },
        "stream": {},
        "p50": {
            "rate": 100,
            "duration_secs": 600,
            "repetitions": 3,
            "latencies": {
                "0": {
                    "lumewarp": {"overhead_ms": {"p50": 0.52, "p90": 0.73, "p99": 0.89}},
                    "litellm": {"overhead_ms": {"p50": 7.22, "p90": 7.93, "p99": 9.26}},
                },
                "50": {
                    "lumewarp": {"overhead_ms": {"p50": 0.44, "p90": 0.57, "p99": 0.68}},
                    "litellm": {"overhead_ms": {"p50": 7.84, "p90": 9.93, "p99": 14.56}},
                },
            },
        },
        "soak": {
            "rate": 1000,
            "duration_secs": 3600,
            "rps": 1000.0,
            "error_rate": 0.0,
            "memory": {
                "kind": "pss",
                "start_mb": 8.6,
                "end_mb": 27.8,
                "max_mb": 28.3,
                "slope_mb_h": 4.27,
                "slope_last_75pct_mb_h": 3.40,
                "threshold_mb_h": 5.0,
                "flag": False,
            },
            "series": [[0.0, 8.6], [15.0, 24.5], [30.0, 26.0], [45.0, 27.0], [60.0, 27.8]],
        },
    }


def run_selftest() -> int:
    fixture = _synthetic_fixture()
    first = render_all(fixture)
    second = render_all(fixture)
    assert first == second, "render output is not deterministic"
    assert len(first) == 14, f"expected 14 SVGs, got {len(first)}"
    without_messages = {k: v for k, v in fixture.items() if k != "messages_nonstream"}
    assert len(render_all(without_messages)) == 10, "messages charts need messages_nonstream"

    ns = {"svg": "http://www.w3.org/2000/svg"}
    for fname, content in first.items():
        root = ET.fromstring(content)
        assert root.attrib.get("role") == "img", f"{fname} missing role=img"
        assert root.attrib.get("aria-labelledby"), f"{fname} missing aria-labelledby"
        assert root.attrib.get("width") == str(CHART_WIDTH), f"{fname} wrong width"
        assert root.find("svg:title", ns) is not None, f"{fname} missing <title>"
        assert root.find("svg:desc", ns) is not None, f"{fname} missing <desc>"
        assert "v0.5.0 \u00b7 LiteLLM 1.111.0 \u00b7 2026-11-30" in content, f"{fname} missing footer"

    assert "saturated" in first["overhead-p99-light.svg"], "missing saturated annotation"
    assert "\u22640.01 ms" in first["overhead-p99-light.svg"], "missing floor clamp label"
    for name in MESSAGES_CHART_NAMES:
        svg = first[f"{name}-light.svg"]
        assert "LiteLLM Rust" in svg and "LITELLM_RUST_FIRST=true" in svg, f"{name} missing Rust"
        assert "<polygon" in svg, f"{name} missing Rust markers"
    assert "18.8% err" in first["messages-throughput-light.svg"], "missing stacked error rate"

    with tempfile.TemporaryDirectory(prefix="lumewarp-charts-selftest-") as tmp:
        out_dir = Path(tmp)
        write_or_check_charts(fixture, out_dir, check=False)
        assert write_or_check_charts(fixture, out_dir, check=True) == []
        target = out_dir / "throughput-light.svg"
        target.write_text(target.read_text(encoding="utf-8") + "<!-- drift -->\n", encoding="utf-8")
        diffs = write_or_check_charts(fixture, out_dir, check=True)
        assert diffs == ["throughput-light.svg (differs)"], f"unexpected diffs: {diffs}"

    print("selftest: OK")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract benchmark JSON data and render deterministic SVG charts."
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run built-in self-test on synthetic fixture data.",
    )
    sub = parser.add_subparsers(dest="command")

    p_ext = sub.add_parser("extract", help="Extract compact bench.json from run directories.")
    p_ext.add_argument("--full", type=Path, required=True, help="Full benchmark run directory.")
    p_ext.add_argument("--p50", type=Path, required=True, help="p50 benchmark run directory.")
    p_ext.add_argument("--soak", type=Path, required=True, help="Soak benchmark run directory.")
    p_ext.add_argument(
        "-o",
        "--out",
        type=Path,
        default=DEFAULT_DATA_PATH,
        help=f"Output JSON path (default: {DEFAULT_DATA_PATH}).",
    )

    p_ren = sub.add_parser("render", help="Render light and dark SVG charts from bench.json.")
    p_ren.add_argument(
        "--data",
        type=Path,
        default=DEFAULT_DATA_PATH,
        help=f"Input JSON path (default: {DEFAULT_DATA_PATH}).",
    )
    p_ren.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output SVG directory (default: {DEFAULT_OUT_DIR}).",
    )
    p_ren.add_argument(
        "--check",
        action="store_true",
        help="Verify committed SVGs match freshly rendered output without writing.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.selftest:
            return run_selftest()
        if args.command == "extract":
            data = extract_bench_data(args.full, args.p50, args.soak)
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(
                json.dumps(data, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            return 0
        if args.command == "render":
            data = _load_json(args.data)
            diffs = write_or_check_charts(data, args.out_dir, check=args.check)
            if args.check and diffs:
                print("charts out of date:", file=sys.stderr)
                for item in diffs:
                    print(f"  - {item}", file=sys.stderr)
                return 1
            return 0
        parser.print_help(sys.stderr)
        return 2
    except ChartError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
