#!/usr/bin/env python3
"""Sample CPU% and memory of a Docker container from its cgroup v2 files.

Used by the bench for every container target (LiteLLM, and Lumewarp in the
`container` runtime). It reads the container's cgroup directly, so the numbers
cover every process in the container without entering it:

- `cpu_pct`        delta(`cpu.stat` usage_usec) / delta(wall µs) * 100
                   (100 = one core, like proc_sampler)
- `mem_kb`         `anon` from `memory.stat` / 1024: process memory without
                   page cache (`mem_kind` "cgroup_anon" in the sidecar)
- `mem_current_kb` `memory.current` / 1024 (includes page cache), for context
- `nprocs`         lines of `cgroup.procs`, summed over child cgroups
- `fd_count`       always empty: not available without entering the container

The cgroup directory is resolved from `docker inspect` (id and State.Pid):
`<root>/system.slice/docker-<id>.scope` first (systemd driver), then the
`0::/path` line of `/proc/<pid>/cgroup`. The sampler exits 1 with a message on
stderr when no candidate has `cpu.stat` and `memory.stat`; it never writes
zeros for a cgroup it cannot read.

Stdlib only; run as
`python3 -I cgroup_sampler.py --container NAME --out file.csv`.
Writes the CSV header, then one row per interval (the first after one interval,
so the first CPU value is a real delta) until SIGTERM/SIGINT, then exits 0. It
also exits 0 when the cgroup disappears (container removed) after at least one
sample. `<out>.meta.json` records the source; the nofile fields are null.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HEADER = "elapsed_s,cpu_pct,mem_kb,mem_current_kb,nprocs,fd_count"
MEM_KIND = "cgroup_anon"

_stop = False


def _handle_signal(_signum: int, _frame: object) -> None:
    global _stop
    _stop = True


class CgroupGone(Exception):
    """The cgroup directory (or one of its files) no longer exists."""


def _fail(message: str) -> int:
    print(f"cgroup_sampler: {message}", file=sys.stderr)
    return 1


def docker_inspect(container: str) -> tuple[str, int]:
    """Return (full id, State.Pid) of a running container, or raise RuntimeError."""
    try:
        proc = subprocess.run(
            ["docker", "inspect", "-f", "{{.Id}} {{.State.Pid}}", container],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"docker inspect {container} failed: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            f"docker inspect {container} failed: {proc.stderr.strip() or proc.returncode}"
        )
    parts = proc.stdout.split()
    if len(parts) != 2:
        raise RuntimeError(f"unexpected docker inspect output: {proc.stdout.strip()!r}")
    try:
        pid = int(parts[1])
    except ValueError as exc:
        raise RuntimeError(f"unexpected docker inspect pid: {parts[1]!r}") from exc
    return parts[0], pid


def _usable(path: Path) -> bool:
    return (path / "cpu.stat").is_file() and (path / "memory.stat").is_file()


def resolve_cgroup_dir(
    root: Path, container_id: str, pid: int, proc_root: Path = Path("/proc")
) -> tuple[Path | None, list[str]]:
    """Find the container's cgroup v2 dir. Returns (dir or None, tried paths)."""
    tried: list[str] = []
    candidate = root / "system.slice" / f"docker-{container_id}.scope"
    tried.append(str(candidate))
    if _usable(candidate):
        return candidate, tried
    if pid > 0:
        try:
            text = (proc_root / str(pid) / "cgroup").read_text(encoding="utf-8")
        except OSError as exc:
            tried.append(f"{proc_root}/{pid}/cgroup ({exc.strerror or exc})")
            text = ""
        for line in text.splitlines():
            if line.startswith("0::"):
                rel = line[3:].strip().lstrip("/")
                candidate = root / rel if rel else root
                # State.Pid is in the daemon's pid namespace: with Docker
                # Desktop or a remote daemon it names an unrelated local
                # process, so only a path naming this container counts.
                if container_id not in rel:
                    tried.append(f"{candidate} (does not name the container)")
                    continue
                tried.append(str(candidate))
                if _usable(candidate):
                    return candidate, tried
    else:
        tried.append(f"State.Pid {pid} (container not running)")
    return None, tried


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise CgroupGone(str(path)) from exc
    except OSError as exc:
        # ENODEV: the cgroup was removed while the file was open/looked up.
        if exc.errno == 19:
            raise CgroupGone(str(path)) from exc
        raise


def _keyed(text: str, key: str, path: Path) -> int:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == key:
            return int(parts[1])
    raise ValueError(f"{path} has no `{key}` line")


def read_usage_usec(cgroup: Path) -> int:
    path = cgroup / "cpu.stat"
    return _keyed(_read(path), "usage_usec", path)


def read_anon_bytes(cgroup: Path) -> int:
    path = cgroup / "memory.stat"
    return _keyed(_read(path), "anon", path)


def read_current_bytes(cgroup: Path) -> int:
    return int(_read(cgroup / "memory.current").strip())


def count_procs(cgroup: Path) -> int:
    """Processes in the cgroup and its descendants (cgroup.procs is per level)."""
    total = sum(1 for line in _read(cgroup / "cgroup.procs").splitlines() if line.strip())
    try:
        children = [entry for entry in os.scandir(cgroup) if entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError as exc:
        raise CgroupGone(str(cgroup)) from exc
    for child in children:
        try:
            total += count_procs(Path(child.path))
        except CgroupGone:
            continue
    return total


def sample(cgroup: Path) -> tuple[int, int, int, int]:
    """(usage_usec, anon bytes, memory.current bytes, nprocs)."""
    return (
        read_usage_usec(cgroup),
        read_anon_bytes(cgroup),
        read_current_bytes(cgroup),
        count_procs(cgroup),
    )


def _sleep_until(deadline: float) -> None:
    # Small slices so SIGTERM is handled promptly.
    while not _stop and time.monotonic() < deadline:
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--container", required=True, help="container name or id")
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    parser.add_argument("--out", required=True, help="CSV output path")
    parser.add_argument("--cgroup-root", default="/sys/fs/cgroup", help="cgroup v2 mount point")
    parser.add_argument(
        "--cgroup-dir",
        help="use this cgroup dir directly instead of resolving the container (tests)",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0:
        return _fail("--interval must be > 0")

    if args.cgroup_dir:
        cgroup = Path(args.cgroup_dir)
        if not _usable(cgroup):
            return _fail(f"{cgroup} has no cpu.stat/memory.stat (not a cgroup v2 dir?)")
    else:
        try:
            container_id, pid = docker_inspect(args.container)
        except RuntimeError as exc:
            return _fail(str(exc))
        found, tried = resolve_cgroup_dir(Path(args.cgroup_root), container_id, pid)
        if found is None:
            return _fail(
                f"no cgroup v2 dir with cpu.stat and memory.stat for container "
                f"{args.container} ({container_id[:12]}); tried: " + ", ".join(tried)
            )
        cgroup = found

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        prev_usage, _anon, _current, _nprocs = sample(cgroup)
    except (CgroupGone, OSError, ValueError) as exc:
        return _fail(f"cannot read {cgroup}: {exc}")

    try:
        Path(args.out + ".meta.json").write_text(
            json.dumps(
                {
                    "mem_kind": MEM_KIND,
                    "source": "cgroup_v2",
                    "cgroup_dir": str(cgroup),
                    "container": args.container,
                    "nofile_soft": None,
                    "nofile_hard": None,
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )
            + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        return _fail(f"cannot write {args.out}.meta.json: {exc}")

    start = time.monotonic()
    prev_time = start
    rows = 0
    with open(args.out, "w", encoding="utf-8") as out:
        out.write(HEADER + "\n")
        out.flush()
        while True:
            _sleep_until(prev_time + args.interval)
            if _stop:
                break
            try:
                usage, anon, current, nprocs = sample(cgroup)
            except CgroupGone:
                if rows:
                    break  # container gone after real samples: a normal end
                return _fail(f"{cgroup} disappeared before the first sample")
            except (OSError, ValueError) as exc:
                return _fail(f"cannot read {cgroup}: {exc}")
            now = time.monotonic()
            wall_us = (now - prev_time) * 1_000_000.0
            cpu_pct = max(0.0, (usage - prev_usage) / wall_us * 100.0) if wall_us > 0 else 0.0
            out.write(
                f"{now - start:.3f},{cpu_pct:.2f},{anon // 1024},{current // 1024},{nprocs},\n"
            )
            out.flush()
            rows += 1
            prev_usage = usage
            prev_time = now
    return 0


if __name__ == "__main__":
    sys.exit(main())
