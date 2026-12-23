#!/usr/bin/env python3
"""Write <run-dir>/meta.json: machine info, versions and knobs for one bench run.

Called by bench/scripts/run.sh once all servers are healthy. Stdlib only.

`schema_version` 2 adds the CPU layout, the machine fingerprint, the socket /
open-file limits and the p50/soak profile knobs. The fingerprint is a short
hash of (CPU model, core count, total memory, kernel major.minor, cpusets);
two runs are only comparable when it matches.

LiteLLM records its mode, image reference and resolved digest, and both
gateways record the CPU set they ran on. `sse50k` is its own profile with its
own config block.

`schema_version` 3 adds `config.runtime` (`host`, `container` or `docker`,
where `docker` is the fully containerized bench runner). In the container and
docker runtimes the Lumewarp gateway and control-plane image references and
digests are recorded under `config` and `versions`, and `binaries.lumewarp` is
omitted (the gateway binary lives in the image). The runtime is not part of the
machine fingerprint; compare.py refuses mixed runtimes on its own.

`machine.nproc` is the host CPU count (`/proc/cpuinfo` `processor` lines, then
`os.cpu_count()`), while `machine.affinity_cpus` is this process's affinity
count (`os.sched_getaffinity`, then `os.cpu_count()`). They are equal on a host
run; inside a container with a restricted cpuset they differ. Git info comes
from `BENCH_GIT_SHA`/`BENCH_GIT_DESCRIBE`/`BENCH_GIT_DIRTY` when they are set,
otherwise from `git` (nulls when git fails).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 3


def _read_first(path: str, prefix: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(prefix):
                    return line.split(":", 1)[1].strip() if ":" in line else line.strip()
    except OSError:
        pass
    return None


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _cpu_model() -> str:
    model = _read_first("/proc/cpuinfo", "model name")
    return model or platform.processor() or "unknown"


def _cpuinfo_processors(path: str = "/proc/cpuinfo") -> int | None:
    try:
        with open(path, encoding="utf-8") as fh:
            count = sum(1 for line in fh if line.startswith("processor"))
    except OSError:
        return None
    return count or None


def _host_cpu_count() -> int:
    """Host CPU count: /proc/cpuinfo still lists host CPUs inside a cpuset container."""
    return _cpuinfo_processors() or os.cpu_count() or 1


def _affinity_cpus() -> int:
    getter = getattr(os, "sched_getaffinity", None)
    if getter is not None:
        try:
            return len(getter(0))
        except OSError:
            pass
    return os.cpu_count() or 1


def _mem_total_mb() -> int | None:
    value = _read_first("/proc/meminfo", "MemTotal:")
    if not value:
        return None
    try:
        return int(value.split()[0]) // 1024
    except (IndexError, ValueError):
        return None


def _kernel_major_minor(release: str) -> str:
    parts = release.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else release


def _governor() -> str | None:
    # WSL2 and containers usually expose no cpufreq; then the field is null.
    for path in (
        "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor",
        "/sys/devices/system/cpu/cpufreq/policy0/scaling_governor",
    ):
        value = _read_text(path)
        if value:
            return value
    return None


def _int_file(path: str) -> int | None:
    value = _read_text(path)
    try:
        return int(value.split()[0])
    except (IndexError, ValueError):
        return None


def _ip_local_port_range() -> dict[str, int] | None:
    value = _read_text("/proc/sys/net/ipv4/ip_local_port_range")
    parts = value.split()
    try:
        return {"min": int(parts[0]), "max": int(parts[1])}
    except (IndexError, ValueError):
        return None


def _nofile() -> dict[str, int | None]:
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (ImportError, OSError, ValueError):
        return {"soft": None, "hard": None}

    def _value(limit: int) -> int | None:
        return int(limit) if isinstance(limit, int) else None

    return {"soft": _value(soft), "hard": _value(hard)}


def _os_name() -> str:
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return f"{platform.system()} {platform.release()}"


def _run(args: list[str], cwd: Path | None = None) -> str:
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=15)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _git_info(repo: Path) -> dict[str, object]:
    if any(
        key in os.environ for key in ("BENCH_GIT_SHA", "BENCH_GIT_DESCRIBE", "BENCH_GIT_DIRTY")
    ):
        # The docker runner image has no .git; its build passes the git info in.
        return {
            "sha": os.environ.get("BENCH_GIT_SHA") or None,
            "describe": os.environ.get("BENCH_GIT_DESCRIBE") or None,
            "dirty": os.environ.get("BENCH_GIT_DIRTY", "").strip() == "1",
        }
    sha = _run(["git", "rev-parse", "--short", "HEAD"], repo)
    describe = _run(["git", "describe", "--always", "--dirty"], repo)
    dirty = bool(_run(["git", "status", "--porcelain"], repo))
    return {"sha": sha or None, "describe": describe or None, "dirty": dirty}


def _binary_info(path: Path) -> dict[str, object]:
    info: dict[str, object] = {"path": str(path), "exists": path.is_file()}
    if path.is_file():
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        info["sha256"] = digest.hexdigest()
        info["mtime"] = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    return info


def _parse_pairs(value: str) -> dict[str, int]:
    pairs: dict[str, int] = {}
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        key, _, val = item.partition(":")
        pairs[key] = int(val)
    return pairs


def _parse_list(value: str) -> list[int]:
    return [int(part) for part in value.replace(",", " ").split() if part]


def _machine_fingerprint(machine: dict[str, object]) -> str:
    """Short hash of the properties that make two runs comparable.

    CPU model, core count, total memory, kernel major.minor and the CPU sets.
    Version strings, load averages and the run timestamp are deliberately out.
    """
    payload = {
        "cpu_model": machine.get("cpu_model"),
        "cores": machine.get("nproc"),
        "mem_total_mb": machine.get("mem_total_mb"),
        "kernel": machine.get("kernel_major_minor"),
        "cpusets": machine.get("cpusets"),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument(
        "--profile",
        required=True,
        choices=("quick", "full", "p50", "soak", "sse50k"),
    )
    parser.add_argument(
        "--cpuset-mode",
        choices=("on", "disabled"),
        default="disabled",
        help="whether servers and the load generator were pinned with taskset",
    )
    parser.add_argument("--cpuset-gateway", default="")
    parser.add_argument("--cpuset-upstream", default="")
    parser.add_argument("--cpuset-load", default="")
    parser.add_argument("--cpuset-db", default="")
    parser.add_argument("--cpuset-cp", default="")
    parser.add_argument(
        "--auth",
        required=True,
        choices=("on", "off"),
        help="whether a per-run bearer key was configured on both gateways",
    )
    parser.add_argument("--started-at", required=True, help="ISO-8601 UTC start time")
    parser.add_argument("--repo-root", required=True, type=Path)
    parser.add_argument("--mock-port", type=int, required=True)
    parser.add_argument("--lumewarp-port", type=int, required=True)
    parser.add_argument("--litellm-port", type=int, required=True)
    parser.add_argument("--mock-latency-ms", type=int, required=True)
    parser.add_argument("--mock-stream-chunks", type=int, required=True)
    parser.add_argument("--mock-chunk-interval-ms", type=int, required=True)
    parser.add_argument("--litellm-version", required=True)
    parser.add_argument(
        "--litellm-mode",
        choices=("quickstart", "nodb"),
        default="nodb",
        help="quickstart (Docker + Postgres + virtual key) or the old no-DB mode",
    )
    parser.add_argument("--litellm-image", default="", help="resolved image reference")
    parser.add_argument(
        "--litellm-image-digest",
        default="",
        help="repo@sha256 digest (or image id) the quickstart container ran",
    )
    parser.add_argument(
        "--litellm-cpuset", default="", help="CPU set the LiteLLM gateway ran on"
    )
    parser.add_argument(
        "--lumewarp-mode",
        choices=("standalone", "control-plane"),
        default="standalone",
    )
    parser.add_argument(
        "--lumewarp-cpuset", default="", help="CPU set the Lumewarp gateway ran on"
    )
    parser.add_argument("--litellm-workers", type=int, required=True)
    parser.add_argument("--duration-secs", type=int, required=True)
    parser.add_argument("--warmup-secs", type=int, required=True)
    parser.add_argument("--repeat", type=int, required=True)
    parser.add_argument("--rates", required=True, help="space/comma separated target RPS")
    parser.add_argument("--stream-concurrencies", required=True)
    parser.add_argument("--connections", required=True, help="rate:conns,rate:conns")
    parser.add_argument("--rewrite", type=int, default=0)
    parser.add_argument(
        "--policy",
        default="off",
        choices=("off", "cheapest-first"),
        help="router policy both gateways ran (cheapest-first: same policy on both)",
    )
    parser.add_argument("--embed-bytes", type=int, default=0)
    parser.add_argument("--embed-rates", default="")
    parser.add_argument("--p50-rate", type=int, default=100)
    parser.add_argument("--p50-duration-secs", type=int, default=0)
    parser.add_argument("--p50-latencies", default="")
    parser.add_argument("--p50-repetitions", type=int, default=0)
    parser.add_argument("--soak-rate", type=int, default=0)
    parser.add_argument("--soak-duration-secs", type=int, default=0)
    parser.add_argument("--soak-max-slope-mb-h", type=float, default=0.0)
    parser.add_argument("--sse50k-concurrency", type=int, default=0)
    parser.add_argument("--sse50k-ramp-secs", type=int, default=0)
    parser.add_argument("--sse50k-hold-secs", type=int, default=0)
    parser.add_argument("--sse50k-stream-ms", type=int, default=0)
    parser.add_argument("--sse50k-probe-rps", type=int, default=0)
    parser.add_argument("--sse50k-source-ips", default="")
    parser.add_argument("--request-body", required=True)
    parser.add_argument("--mock-bin", required=True, type=Path)
    parser.add_argument("--sse-bench-bin", required=True, type=Path)
    parser.add_argument(
        "--lumewarp-bin",
        type=Path,
        default=None,
        help="gateway binary (required in host runtime; unused in container/docker runtime)",
    )
    parser.add_argument(
        "--runtime",
        choices=("host", "container", "docker"),
        default="host",
        help="whether the gateways ran as host processes, containers or the docker runner",
    )
    parser.add_argument(
        "--lumewarp-gateway-image",
        default="",
        help="gateway image reference (container/docker runtime)",
    )
    parser.add_argument(
        "--lumewarp-gateway-image-digest",
        default="",
        help="repo@sha256 digest (or image id) of the gateway image",
    )
    parser.add_argument(
        "--lumewarp-cp-image",
        default="",
        help="control-plane image reference (container/docker runtime)",
    )
    parser.add_argument(
        "--lumewarp-cp-image-digest",
        default="",
        help="repo@sha256 digest (or image id) of the control-plane image",
    )
    args = parser.parse_args(argv)
    if args.runtime == "host" and args.lumewarp_bin is None:
        parser.error("--lumewarp-bin is required in host runtime")

    kernel = platform.release()
    cpusets = {
        "mode": args.cpuset_mode,
        "gateway": args.cpuset_gateway or None,
        "upstream": args.cpuset_upstream or None,
        "load": args.cpuset_load or None,
        "db": args.cpuset_db or None,
        "cp": args.cpuset_cp or None,
    }
    machine: dict[str, object] = {
        "nproc": _host_cpu_count(),
        "affinity_cpus": _affinity_cpus(),
        "cpu_model": _cpu_model(),
        "kernel": kernel,
        "kernel_major_minor": _kernel_major_minor(kernel),
        "os": _os_name(),
        "mem_total_mb": _mem_total_mb(),
        "cpusets": cpusets,
        "governor": _governor(),
        "nofile": _nofile(),
        "ip_local_port_range": _ip_local_port_range(),
        "somaxconn": _int_file("/proc/sys/net/core/somaxconn"),
    }
    machine["machine_fingerprint"] = _machine_fingerprint(machine)

    config: dict[str, object] = {
        "runtime": args.runtime,
        "ports": {
            "mock": args.mock_port,
            "lumewarp": args.lumewarp_port,
            "litellm": args.litellm_port,
        },
        "mock_latency_ms": args.mock_latency_ms,
        "mock_stream_chunks": args.mock_stream_chunks,
        "mock_chunk_interval_ms": args.mock_chunk_interval_ms,
        "litellm_mode": args.litellm_mode,
        "litellm_cpuset": args.litellm_cpuset or None,
        "litellm_image": args.litellm_image or None,
        "litellm_image_digest": args.litellm_image_digest or None,
        "lumewarp_mode": args.lumewarp_mode,
        "lumewarp_cpuset": args.lumewarp_cpuset or None,
        "litellm_workers": args.litellm_workers,
        "duration_secs": args.duration_secs,
        "warmup_secs": args.warmup_secs,
        "repetitions": args.repeat,
        "rates": _parse_list(args.rates),
        "stream_concurrencies": _parse_list(args.stream_concurrencies),
        "connections": _parse_pairs(args.connections),
        "rewrite": bool(args.rewrite),
        "policy": args.policy,
        "embed_bytes": args.embed_bytes,
        "embed_rates": _parse_list(args.embed_rates) if args.embed_bytes else [],
    }
    image_fields: dict[str, object] = {}
    if args.runtime in ("container", "docker"):
        image_fields = {
            "lumewarp_gateway_image": args.lumewarp_gateway_image or None,
            "lumewarp_gateway_image_digest": args.lumewarp_gateway_image_digest or None,
            "lumewarp_cp_image": args.lumewarp_cp_image or None,
            "lumewarp_cp_image_digest": args.lumewarp_cp_image_digest or None,
        }
        config.update(image_fields)
    if args.profile == "p50":
        config["p50"] = {
            "rate": args.p50_rate,
            "duration_secs": args.p50_duration_secs,
            "repetitions": args.p50_repetitions,
            "latencies": _parse_list(args.p50_latencies),
        }
    elif args.profile == "soak":
        config["soak"] = {
            "rate": args.soak_rate,
            "duration_secs": args.soak_duration_secs,
            "max_slope_mb_h": args.soak_max_slope_mb_h,
        }
    elif args.profile == "sse50k":
        config["sse50k"] = {
            "concurrency": args.sse50k_concurrency,
            "ramp_secs": args.sse50k_ramp_secs,
            "hold_secs": args.sse50k_hold_secs,
            "stream_ms": args.sse50k_stream_ms,
            "probe_rps": args.sse50k_probe_rps,
            "source_ips": args.sse50k_source_ips.split(),
        }

    binaries: dict[str, object] = {}
    if args.runtime == "host":
        binaries["lumewarp"] = _binary_info(args.lumewarp_bin)
    binaries["mock_upstream"] = _binary_info(args.mock_bin)
    binaries["sse_bench"] = _binary_info(args.sse_bench_bin)

    meta = {
        "schema_version": SCHEMA_VERSION,
        "run_id": args.run_id,
        "profile": args.profile,
        "auth": args.auth,
        "started_at": args.started_at,
        "finished_at": datetime.now(tz=timezone.utc).isoformat(),
        "machine": machine,
        "git": _git_info(args.repo_root),
        "versions": {
            "litellm": args.litellm_version,
            "litellm_image": args.litellm_image or None,
            "litellm_image_digest": args.litellm_image_digest or None,
            "oha": _run(["oha", "--version"]),
            "python": _run(["python3", "--version"]),
            "rustc": _run(["rustc", "--version"]),
            "cargo": _run(["cargo", "--version"]),
            **image_fields,
        },
        "binaries": binaries,
        "config": config,
        "request": {"model": "mock", "body": json.loads(args.request_body)},
    }
    out = args.run_dir / "meta.json"
    out.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
