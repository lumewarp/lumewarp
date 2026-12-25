#!/usr/bin/env python3
"""Throwaway control-plane + database harness for the bench scripts.

    python3 bench/scripts/cp_harness.py up --state-dir DIR --gateway-port P \\
        --mock-url http://127.0.0.1:M/v1 \\
        [--cpuset-gateway SET] [--cpuset-db SET] [--cpuset-cp SET] \\
        [--pg-port N] [--keys N] [--embedding] [--auth-keys N] \\
        [--runtime host|container] [--gateway-image IMG] [--cp-image IMG]
    python3 bench/scripts/cp_harness.py down --state-dir DIR

`up` starts a throwaway `postgres:16` container, migrates and starts the control
plane (`uv run --frozen --project control-plane python -m lumewarp_control_plane
serve`), seeds one zone/org/team/upstream/model/key set through the API, bulk
inserts `--keys` extra keys in one SQL transaction (one revision bump and outbox
row), starts the release gateway in control-plane mode, waits until it applied
the current snapshot and answered a chat request, and writes `DIR/harness.json`.

`down` stops the gateway and control plane and removes the container; it is
idempotent and deletes nothing outside DIR. `up` also cleans up on SIGINT/SIGTERM.

`--runtime container` (default from `BENCH_RUNTIME`, else `host`) runs the
migration, control plane and gateway from the images given by `--cp-image` /
`--gateway-image` (defaults `LUMEWARP_CP_IMAGE` / `LUMEWARP_GATEWAY_IMAGE`; they
must exist locally, the harness never builds or pulls them). Every container uses
`--network host` (all binds stay on 127.0.0.1), `--label lumewarp-bench=1` and the
same cpusets; the gateway runs as the caller's uid:gid with its state directory
bind-mounted from DIR, so DIR stays deletable. Secrets are passed as `-e NAME`
with the value in the docker CLI's environment, never on the argv. `docker logs
-f` follows each container into DIR/logs. `harness.json` then records
`runtime`, `containers` and `images`, and `pids.cp`/`pids.gateway` are null.

The control plane is started with `LUMEWARP_ZONE=bench` and
`LUMEWARP_GATEWAY_ZONE_BENCH_TOKEN`; the gateway uses the same token and
`LUMEWARP_ENCRYPTION_KEY`, so upstream keys and usage reporting behave as in
production. `BENCH_SHARED_LIMITS_REDIS_URL` (optional) is passed to the gateway
as `--shared-limits-redis-url`; the rest of the CLI is the stable contract.

Stdlib only. Never touches the user's dev Postgres container or port 4000.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ZONE = "bench"
ZONE_TOKEN_ENV = f"LUMEWARP_GATEWAY_ZONE_{ZONE.upper().replace('-', '_')}_TOKEN"
PG_IMAGE = "postgres:16"
PG_USER = "lumewarp"
PG_PASSWORD = "lumewarp"
PG_DB = "lumewarp"
FORBIDDEN_PORTS = {4000, 9000, 5432, 8080, 8081}
HARNESS_FILE = "harness.json"
SESSION_COOKIE = "lumewarp_session"


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested; no side effects)
# --------------------------------------------------------------------------- #


def zone_token_env(zone: str) -> str:
    """The control-plane env var holding one zone's fixed gateway token."""
    return f"LUMEWARP_GATEWAY_ZONE_{zone.upper().replace('-', '_')}_TOKEN"


def percentiles(values: list[float], digits: int = 3) -> dict[str, float | None]:
    """Nearest-rank p50/p90/p99/max (same shape as the bench reports)."""
    vals = sorted(float(v) for v in values)
    if not vals:
        return {"p50": None, "p90": None, "p99": None, "max": None}
    out: dict[str, float | None] = {}
    for label, p in (("p50", 50), ("p90", 90), ("p99", 99)):
        rank = max(1, math.ceil(p / 100.0 * len(vals)))
        out[label] = round(vals[rank - 1], digits)
    out["max"] = round(vals[-1], digits)
    return out


def median(values: list[float], digits: int = 3) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return round(statistics.median(vals), digits) if vals else None


def parse_prometheus(text: str) -> dict[str, float]:
    """Parse `name` / `name{labels}` sample lines, ignoring HELP/TYPE/comments."""
    values: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z_:][A-Za-z0-9_:]*)(?:\{[^}]*\})?\s+([0-9eE+\-.]+)$", line)
        if not match:
            continue
        try:
            value = float(match.group(2))
        except ValueError:
            continue
        values.setdefault(match.group(1), value)
    return values


def parse_prometheus_value(text: str, name: str) -> float | None:
    return parse_prometheus(text).get(name)


def split_timings(
    t0: float, t_write: float, t_publish: float, t_apply: float
) -> dict[str, float]:
    """Milliseconds for one mutation, from perf_counter() samples.

    write_to_publish includes the API write and the compiler's publish; the sum
    publish_to_apply is the stream + ACK + snapshot apply.
    """
    return {
        "write_ms": round((t_write - t0) * 1000.0, 3),
        "write_to_publish_ms": round((t_publish - t0) * 1000.0, 3),
        "publish_to_apply_ms": round((t_apply - t_publish) * 1000.0, 3),
        "total_ms": round((t_apply - t0) * 1000.0, 3),
    }


def parse_session_cookie(set_cookie_headers: list[str]) -> str | None:
    """The `lumewarp_session` value from Set-Cookie headers, or None."""
    for header in set_cookie_headers:
        first = header.split(";", 1)[0]
        name, sep, value = first.partition("=")
        if sep and name.strip() == SESSION_COOKIE:
            return value.strip()
    return None


def summarize_oha(doc: dict) -> dict:
    """Latency in ms, achieved RPS and error rate from one oha JSON document."""
    latencies = doc.get("latencyPercentiles") or {}
    metrics = doc.get("metrics") or {}
    latency_ms = metrics.get("latency_ms") or {}
    statuses: dict[int, int] = {}
    for code, count in (doc.get("statusCodeDistribution") or {}).items():
        try:
            statuses[int(code)] = int(count)
        except (TypeError, ValueError):
            continue
    errors = {str(k): int(v) for k, v in (doc.get("errorDistribution") or {}).items()}
    deadline_aborts = errors.pop("aborted due to deadline", 0)
    other_errors = sum(errors.values())
    responses = sum(statuses.values())
    successful = sum(count for code, count in statuses.items() if 200 <= code < 300)
    considered = responses + other_errors
    error_rate = ((responses - successful) + other_errors) / considered if considered else 0.0

    def ms(value: object) -> float | None:
        try:
            return round(float(value) * 1000.0, 3)
        except (TypeError, ValueError):
            return None

    return {
        "latency_ms": {
            "p50": ms(latencies.get("p50")),
            "p90": ms(latencies.get("p90")),
            "p99": ms(latencies.get("p99")),
            "max": latency_ms.get("max"),
        },
        "rps": round(float(metrics.get("requests_per_sec") or 0.0), 3),
        "error_rate": round(error_rate, 6),
        "responses": responses,
        "deadline_aborts": deadline_aborts,
    }


def summarize_samples(path: Path) -> dict:
    """CPU% and memory (PSS/RSS) from a proc_sampler CSV, plus fd stats."""
    import csv

    empty = {
        "avg_pct": None,
        "max_pct": None,
        "avg_mem_mb": None,
        "max_mem_mb": None,
        "max_fd": None,
        "mem_kind": None,
        "samples": 0,
    }
    try:
        with path.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return empty
    cpu = [float(r["cpu_pct"]) for r in rows if r.get("cpu_pct") not in (None, "")]
    if rows and "pss_kb" in rows[0]:
        mem_col, mem_kind = "pss_kb", "pss"
    elif rows and "rss_kb" in rows[0]:
        mem_col, mem_kind = "rss_kb", "rss"
    else:
        mem_col, mem_kind = None, None
    mem = [int(r[mem_col]) for r in rows if mem_col and r.get(mem_col) not in (None, "")]
    fds = [int(r["fd_count"]) for r in rows if r.get("fd_count") not in (None, "")]
    if not cpu and not mem:
        return empty
    return {
        "avg_pct": round(statistics.fmean(cpu), 2) if cpu else None,
        "max_pct": round(max(cpu), 2) if cpu else None,
        "avg_mem_mb": round(statistics.fmean(mem) / 1024.0, 1) if mem else None,
        "max_mem_mb": round(max(mem) / 1024.0, 1) if mem else None,
        "max_fd": max(fds) if fds else None,
        "mem_kind": mem_kind,
        "samples": len(rows),
    }


def template_standalone_config(
    text: str, *, mock_port: int, gateway_port: int, admin_port: int
) -> str:
    """Point a bench YAML at the run's mock/gateway ports and a free admin port."""
    text = text.replace("127.0.0.1:9000", f"127.0.0.1:{mock_port}")
    text = text.replace("127.0.0.1:4000", f"127.0.0.1:{gateway_port}")
    listen = f"  listen: 127.0.0.1:{gateway_port}\n"
    if listen in text and "admin_listen:" not in text:
        text = text.replace(listen, listen + f"  admin_listen: 127.0.0.1:{admin_port}\n", 1)
    return text


def pinned_argv(cpuset: str | None, argv: list[str]) -> list[str]:
    return ["taskset", "-c", cpuset, *argv] if cpuset else argv


RUNTIMES = ("host", "container")
CONTAINER_LABEL = "lumewarp-bench=1"
GATEWAY_CONFIG_MOUNT = "/etc/lumewarp/local.yaml"
GATEWAY_STATE_MOUNT = "/var/lib/lumewarp/state"
GATEWAY_NOFILE = "1048576:1048576"
SHARED_LIMITS_ENV = "LUMEWARP_SHARED_LIMITS_REDIS_URL"
LLM_MIDDLEWARE_ENV = "LUMEWARP_LLM_MIDDLEWARE_DIR"
LLM_MIDDLEWARE_MOUNT = "/plugins/llm-middleware"


def default_runtime(env: dict[str, str] | None = None) -> str:
    """`BENCH_RUNTIME` from the environment, else `host` (validated later)."""
    env = os.environ if env is None else env
    return (env.get("BENCH_RUNTIME") or "").strip() or "host"


def host_uid_gid(env: dict[str, str] | None = None) -> tuple[int, int]:
    """Host uid/gid for sibling gateway containers (honours BENCH_HOST_UID/GID)."""
    env = os.environ if env is None else env
    uid_raw = (env.get("BENCH_HOST_UID") or "").strip()
    gid_raw = (env.get("BENCH_HOST_GID") or "").strip()
    uid = int(uid_raw) if uid_raw.isdigit() else os.getuid()
    gid = int(gid_raw) if gid_raw.isdigit() else os.getgid()
    return uid, gid


def env_flags(names) -> list[str]:
    """`-e NAME` pairs: docker copies each value from its own environment."""
    out: list[str] = []
    for name in names:
        if "=" in name:
            raise ValueError(f"env flag must be a bare name, not {name!r}")
        out += ["-e", name]
    return out


def docker_cp_argv(
    *, image: str, name: str, command: str, env_names, cpuset: str | None
) -> list[str]:
    """`docker run` argv for the control plane (`serve`, detached) or `migrate` (--rm)."""
    if command not in ("serve", "migrate"):
        raise ValueError(f"unknown control-plane command: {command!r}")
    argv = ["docker", "run"]
    argv += ["--rm"] if command == "migrate" else ["-d"]
    argv += ["--name", name, "--network", "host", "--label", CONTAINER_LABEL]
    if cpuset:
        argv += ["--cpuset-cpus", cpuset]
    argv += env_flags(env_names)
    argv += [image, command]
    return argv


def gateway_env_names(shared_limits_url: str | None) -> list[str]:
    names = [ZONE_TOKEN_ENV, "LUMEWARP_ENCRYPTION_KEY", "RUST_LOG"]
    if shared_limits_url:
        names.append(SHARED_LIMITS_ENV)
    return names


def docker_gateway_argv(
    *,
    image: str,
    name: str,
    uid: int,
    gid: int,
    cpuset: str | None,
    state_dir: Path,
    grpc_port: int,
    shared_limits_url: str | None,
    llm_middleware_dir: Path | None = None,
) -> list[str]:
    """`docker run -d` argv for the gateway; the Redis URL travels as env, not argv."""
    state_dir = Path(state_dir)
    argv = [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "--network",
        "host",
        "--label",
        CONTAINER_LABEL,
        "--user",
        f"{uid}:{gid}",
        "--ulimit",
        f"nofile={GATEWAY_NOFILE}",
    ]
    if cpuset:
        argv += ["--cpuset-cpus", cpuset]
    argv += env_flags(gateway_env_names(shared_limits_url))
    if llm_middleware_dir is not None:
        argv += [
            "-v",
            f"{Path(llm_middleware_dir).resolve()}:{LLM_MIDDLEWARE_MOUNT}:ro",
            "-e",
            f"{LLM_MIDDLEWARE_ENV}={LLM_MIDDLEWARE_MOUNT}",
        ]
    argv += [
        "-v",
        f"{state_dir / 'gateway.yaml'}:{GATEWAY_CONFIG_MOUNT}:ro",
        "-v",
        f"{state_dir / 'gateway-state'}:{GATEWAY_STATE_MOUNT}",
        image,
        "--control-plane",
        f"http://127.0.0.1:{grpc_port}",
        "--gateway-token-env",
        ZONE_TOKEN_ENV,
        "--state-dir",
        GATEWAY_STATE_MOUNT,
        "--zone",
        ZONE,
        "--local-config",
        GATEWAY_CONFIG_MOUNT,
    ]
    return argv


def runtime_fields(
    runtime: str,
    *,
    cp_container: str | None = None,
    gateway_container: str | None = None,
    cp_image: str | None = None,
    gateway_image: str | None = None,
    cp_pid: int | None = None,
    gateway_pid: int | None = None,
) -> dict:
    """The runtime-dependent part of harness.json."""
    container = runtime == "container"
    return {
        "runtime": runtime,
        "containers": {
            "cp": cp_container if container else None,
            "gateway": gateway_container if container else None,
        },
        "images": {
            "gateway": gateway_image if container else None,
            "cp": cp_image if container else None,
        },
        "pids": {
            "cp": None if container else cp_pid,
            "gateway": None if container else gateway_pid,
        },
    }


def free_port() -> int:
    """A free loopback port, never one of the reserved bench/development ports."""
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in FORBIDDEN_PORTS:
            return port


def port_free(port: int) -> bool:
    # SO_REUSEADDR, as the gateway's own listener uses: only a live listener
    # makes the port busy, not TIME_WAIT sockets a stopped run left behind.
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def wait_until(predicate, timeout: float, what: str, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as err:  # noqa: BLE001 - polled condition may fail transiently
            last = err
        time.sleep(interval)
    raise RuntimeError(f"timed out after {timeout:g}s waiting for {what} (last error: {last})")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


class CpError(RuntimeError):
    pass


def _http(
    method: str,
    url: str,
    *,
    body: object | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    params: dict[str, object] | None = None,
):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers=dict(headers or {}), method=method)
    if body is not None:
        request.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers, err.read()
    except urllib.error.URLError as err:
        raise OSError(str(err)) from err


def http_text(url: str, timeout: float = 5.0) -> str:
    status, _headers, body = _http("GET", url, timeout=timeout)
    if status != 200:
        raise RuntimeError(f"GET {url}: HTTP {status}: {body[:300]!r}")
    return body.decode("utf-8", "replace")


def http_json(url: str, timeout: float = 10.0) -> dict:
    status, _headers, body = _http("GET", url, timeout=timeout)
    if status != 200:
        raise RuntimeError(f"GET {url}: HTTP {status}: {body[:300]!r}")
    return json.loads(body)


def wait_http(
    url: str,
    timeout: float,
    *,
    process: subprocess.Popen | None = None,
    alive=None,
    what: str = "HTTP",
):
    """Poll `url` for HTTP 200. `alive()` returns None while the target runs, else a reason."""
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"{what} exited before becoming healthy (exit {process.returncode})")
        if alive is not None:
            reason = alive()
            if reason:
                raise RuntimeError(f"{what} exited before becoming healthy ({reason})")
        try:
            status, _headers, body = _http("GET", url, timeout=2)
            if status == 200:
                return
            last = f"HTTP {status}: {body[:200]!r}"
        except OSError as err:
            last = str(err)
        time.sleep(0.1)
    raise RuntimeError(f"{what} not healthy after {timeout:g}s at {url} ({last})")


class AdminSession:
    """A break-glass cookie session for the control plane API."""

    def __init__(self, api_base: str, cookie: str, csrf: str):
        self.api_base = api_base.rstrip("/")
        self.cookie = cookie
        self.csrf = csrf

    @classmethod
    def break_glass(cls, api_base: str, password: str) -> "AdminSession":
        api_base = api_base.rstrip("/")
        status, headers, body = _http(
            "POST", f"{api_base}/session/break-glass", body={"password": password}
        )
        if status != 204:
            raise CpError(f"break-glass login failed: HTTP {status}: {body[:500]!r}")
        cookie = parse_session_cookie(headers.get_all("Set-Cookie") or [])
        if not cookie:
            raise CpError("break-glass login did not set lumewarp_session")
        auth = {"cookie": f"{SESSION_COOKIE}={cookie}"}
        status, _headers, body = _http("GET", f"{api_base}/session", headers=auth)
        if status != 200:
            raise CpError(f"GET /session failed: HTTP {status}: {body[:500]!r}")
        info = json.loads(body)
        csrf = info.get("csrf_token")
        if not csrf:
            raise CpError("GET /session returned no csrf_token")
        return cls(api_base, cookie, csrf)

    @classmethod
    def from_harness(cls, data: dict) -> "AdminSession":
        auth = data.get("admin_auth") or {}
        if auth.get("kind") != "cookie" or not auth.get("cookie"):
            raise CpError("harness.json has no cookie admin_auth")
        return cls(auth["api_base"], auth["cookie"], auth["csrf"])

    def request(
        self,
        method: str,
        path: str,
        body: object | None = None,
        *,
        params: dict[str, object] | None = None,
        timeout: float = 60.0,
    ):
        url = f"{self.api_base}{path}"
        headers = {"cookie": f"{SESSION_COOKIE}={self.cookie}"}
        if method not in ("GET", "HEAD"):
            headers["X-Lumewarp-CSRF"] = self.csrf
        status, _headers, raw = _http(
            method, url, body=body, headers=headers, params=params, timeout=timeout
        )
        if status not in (200, 201, 204):
            raise CpError(f"{method} {path}: HTTP {status}: {raw[:800]!r}")
        return json.loads(raw) if raw else None

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, body: object, **kwargs):
        return self.request("POST", path, body, **kwargs)

    def put(self, path: str, body: object, **kwargs):
        return self.request("PUT", path, body, **kwargs)

    def patch(self, path: str, body: object, **kwargs):
        return self.request("PATCH", path, body, **kwargs)


# --------------------------------------------------------------------------- #
# Process / Docker helpers
# --------------------------------------------------------------------------- #


def _tail(path: Path, lines: int = 40) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


def _spawn(
    argv: list[str], env: dict[str, str], log_path: Path, cpuset: str | None, name: str
) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("ab")
    try:
        proc = subprocess.Popen(
            pinned_argv(cpuset, argv),
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log.close()
    if proc.poll() is not None:
        raise RuntimeError(f"{name} exited immediately:\n{_tail(log_path)}")
    return proc


def _stop_process(proc: subprocess.Popen | None, name: str, log_path: Path | None = None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=15)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        if log_path:
            print(f"cp_harness: warning: {name} did not stop\n{_tail(log_path)}", file=sys.stderr)


def _pid_matches(pid: int, needle: str) -> bool:
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode(
            "utf-8", "replace"
        )
    except OSError:
        return False
    return needle in cmdline


def _stop_pid(pid: int, needle: str, name: str) -> None:
    if not pid or not _pid_matches(pid, needle):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if not os.path.isdir(f"/proc/{pid}") or not _pid_matches(pid, needle):
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _docker(*args: str, timeout: float = 300.0, check: bool = True, input_text: str | None = None):
    result = subprocess.run(
        ["docker", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        input=input_text,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"docker {' '.join(args)} failed ({result.returncode}):\n{result.stdout}\n{result.stderr}"
        )
    return result


def _docker_rm(name: str) -> None:
    if not name:
        return
    result = _docker("rm", "-f", name, check=False, timeout=120)
    if result.returncode != 0 and "No such container" not in result.stderr:
        print(f"cp_harness: warning: docker rm -f {name}: {result.stderr.strip()}", file=sys.stderr)


def _docker_stop_rm(name: str) -> None:
    """`docker stop -t 5` then `docker rm -f`; a missing container is fine."""
    if not name:
        return
    try:
        _docker("stop", "-t", "5", name, check=False, timeout=60)
    except subprocess.TimeoutExpired:
        pass
    _docker_rm(name)


def container_alive(name: str) -> str | None:
    """None while the container runs, else why not (for wait_http's `alive`)."""
    result = _docker("inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", name, check=False, timeout=15)
    if result.returncode != 0:
        return f"container {name} is gone"
    running, _, code = result.stdout.strip().partition(" ")
    if running == "true":
        return None
    return f"container {name} exited (exit {code or '?'})"


def throttled(check, interval: float = 0.5):
    """Call `check` at most every `interval` seconds, repeating the last answer."""
    state = {"at": -1e9, "value": None}

    def wrapper():
        now = time.monotonic()
        if now - state["at"] >= interval:
            state["value"] = check()
            state["at"] = now
        return state["value"]

    return wrapper


def _follow_logs(name: str, log_path: Path) -> subprocess.Popen:
    """`docker logs -f NAME` appended to `log_path`, in its own process group."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("ab")
    try:
        return subprocess.Popen(
            ["docker", "logs", "-f", name],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log.close()


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #


def _write_private_json(path: Path, data: dict) -> None:
    """Write JSON readable only by the owner, from creation (no umask window)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")


class Harness:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.state_dir = Path(args.state_dir).resolve()
        self.logs = self.state_dir / "logs"
        self.pg_port = args.pg_port or free_port()
        self.http_port = free_port()
        self.grpc_port = free_port()
        self.metrics_port = free_port()
        self.admin_port = free_port()
        self.container = ""
        self.runtime = getattr(args, "runtime", None) or default_runtime()
        self.gateway_image = getattr(args, "gateway_image", None) or ""
        self.cp_image = getattr(args, "cp_image", None) or ""
        run_id = secrets.token_hex(4)
        self.cp_container_name = f"lw-bench-cp-{run_id}"
        self.gateway_container_name = f"lw-bench-gw-{run_id}"
        self.migrate_container_name = f"lw-bench-migrate-{run_id}"
        self.cp_container = ""
        self.gateway_container = ""
        self.log_followers: dict[str, subprocess.Popen] = {}
        self.cp_proc: subprocess.Popen | None = None
        self.gateway_proc: subprocess.Popen | None = None
        self.session: AdminSession | None = None
        self.seeded: dict[str, object] = {}
        self.api_keys: list[dict[str, str]] = []
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.break_glass_password = secrets.token_hex(24)
        self.secret_key = secrets.token_hex(24)
        self.encryption_key = secrets.token_hex(24)
        self.gateway_token = secrets.token_urlsafe(36)
        self.base_env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("LUMEWARP_", "OTEL_"))
        }
        self.cp_vars = {
            "LUMEWARP_DATABASE_URL": self.asyncpg_url,
            "LUMEWARP_BREAK_GLASS_PASSWORD": self.break_glass_password,
            "LUMEWARP_DEV_MODE": "true",
            "LUMEWARP_SESSION_COOKIE_SECURE": "false",
            "LUMEWARP_SECRET_KEY": self.secret_key,
            "LUMEWARP_ENCRYPTION_KEY": self.encryption_key,
            "LUMEWARP_ZONE": ZONE,
            ZONE_TOKEN_ENV: self.gateway_token,
            "LUMEWARP_HTTP_BIND": f"127.0.0.1:{self.http_port}",
            "LUMEWARP_GRPC_BIND": f"127.0.0.1:{self.grpc_port}",
            "LUMEWARP_METRICS_BIND": f"127.0.0.1:{self.metrics_port}",
        }
        self.cp_env = {**self.base_env, **self.cp_vars}
        llm_middleware = getattr(args, "llm_middleware_dir", None)
        self.llm_middleware_dir = Path(llm_middleware).resolve() if llm_middleware else None
        self.gateway_env = {
            **self.base_env,
            ZONE_TOKEN_ENV: self.gateway_token,
            "LUMEWARP_ENCRYPTION_KEY": self.encryption_key,
            "RUST_LOG": "info",
        }
        if self.llm_middleware_dir is not None and self.runtime == "host":
            self.gateway_env[LLM_MIDDLEWARE_ENV] = str(self.llm_middleware_dir)
        self.shared_limits_url = os.environ.get("BENCH_SHARED_LIMITS_REDIS_URL") or None
        if self.runtime == "container" and self.shared_limits_url:
            # Read by the gateway's clap `env`; keeps a password out of `ps`.
            self.gateway_env[SHARED_LIMITS_ENV] = self.shared_limits_url
        self.gateway_bin = Path(os.environ.get("LUMEWARP_BIN", ROOT / "gateway/target/release/lumewarp"))
        self.api_base = f"http://127.0.0.1:{self.http_port}/api/v1"
        self.gateway_url = f"http://127.0.0.1:{args.gateway_port}"
        self.admin_url = f"http://127.0.0.1:{self.admin_port}"

    @property
    def containerized(self) -> bool:
        return self.runtime == "container"

    @property
    def cp_cpuset(self) -> str | None:
        return self.args.cpuset_cp or self.args.cpuset_db

    @property
    def plain_url(self) -> str:
        return f"postgresql://{PG_USER}:{PG_PASSWORD}@127.0.0.1:{self.pg_port}/{PG_DB}"

    @property
    def asyncpg_url(self) -> str:
        return (
            f"postgresql+asyncpg://{PG_USER}:{PG_PASSWORD}@127.0.0.1:{self.pg_port}/{PG_DB}"
        )

    # lifecycle -------------------------------------------------------------

    def up(self) -> None:
        self._validate()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)
        existing = self.state_dir / HARNESS_FILE
        if existing.is_file():
            try:
                data = json.loads(existing.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            if not data.get("stopped_at"):
                raise RuntimeError(
                    f"{existing} exists and is not stopped; run `cp_harness.py down --state-dir "
                    f"{self.state_dir}` first"
                )
        try:
            self._start_db()
            self._migrate()
            self._start_cp()
            self.session = AdminSession.break_glass(self.api_base, self.break_glass_password)
            self._seed()
            if self.args.keys:
                self._bulk_keys(self.args.keys)
            expected_keys = self.args.auth_keys + self.args.keys
            self._wait_key_count(expected_keys, timeout=600 if self.args.keys >= 1000 else 180)
            self._write_gateway_config()
            self._start_gateway()
            self._wait_applied()
            self._wait_usage()
            self._write_harness()
        except Exception:
            self._print_logs()
            self.cleanup()
            raise

    def cleanup(self) -> None:
        if self.gateway_proc is not None:
            _stop_process(self.gateway_proc, "gateway", self.logs / "gateway.log")
            self.gateway_proc = None
        if self.gateway_container:
            _docker_stop_rm(self.gateway_container)
            self.gateway_container = ""
        if self.cp_proc is not None:
            _stop_process(self.cp_proc, "control plane", self.logs / "cp.log")
            self.cp_proc = None
        if self.cp_container:
            _docker_stop_rm(self.cp_container)
            self.cp_container = ""
        for role in list(self.log_followers):
            _stop_process(self.log_followers.pop(role), f"{role} log follower")
        if self.container:
            _docker_rm(self.container)
            self.container = ""

    def down(self) -> None:
        harness_path = self.state_dir / HARNESS_FILE
        if not harness_path.is_file():
            print(f"cp_harness: nothing to stop in {self.state_dir}")
            return
        data = json.loads(harness_path.read_text(encoding="utf-8"))
        if data.get("stopped_at"):
            print(f"cp_harness: already stopped ({data['stopped_at']})")
            return
        pids = data.get("pids") or {}
        _stop_pid(int(pids.get("gateway") or 0), str(self.state_dir / "gateway-state"), "gateway")
        _stop_pid(int(pids.get("gateway") or 0), "lumewarp", "gateway")
        containers = data.get("containers") or {}
        followers = data.get("log_followers") or {}
        _docker_stop_rm(str(containers.get("gateway") or ""))
        _stop_pid(int(pids.get("cp") or 0), "lumewarp_control_plane", "control plane")
        _docker_stop_rm(str(containers.get("cp") or ""))
        for role in ("gateway", "cp"):
            name = str(containers.get(role) or "")
            if name:
                _stop_pid(int(followers.get(role) or 0), name, f"{role} log follower")
        _docker_rm(str(data.get("pg_container") or ""))
        data.pop("admin_auth", None)
        data["stopped_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _write_private_json(harness_path, data)
        print(f"cp_harness: down ({self.state_dir})")

    def _validate(self) -> None:
        if self.runtime not in RUNTIMES:
            raise RuntimeError(f"--runtime must be one of {', '.join(RUNTIMES)}, not {self.runtime!r}")
        if self.containerized:
            self._validate_container()
        else:
            for tool in ("docker", "uv"):
                if not _which(tool):
                    raise RuntimeError(f"missing required tool: {tool}")
            if not self.gateway_bin.is_file():
                raise RuntimeError(f"gateway binary not found: {self.gateway_bin} (build it with cargo build --release)")
        if not (1 <= self.args.gateway_port <= 65535):
            raise RuntimeError("--gateway-port must be 1..65535")
        if not port_free(self.args.gateway_port):
            raise RuntimeError(f"--gateway-port {self.args.gateway_port} is already in use")
        if not port_free(self.pg_port):
            raise RuntimeError(f"--pg-port {self.pg_port} is already in use")
        for label, value in (
            ("--cpuset-gateway", self.args.cpuset_gateway),
            ("--cpuset-db", self.args.cpuset_db),
            ("--cpuset-cp", self.args.cpuset_cp),
        ):
            if value and not re.fullmatch(r"[0-9]+(?:-[0-9]+)?(?:,[0-9]+(?:-[0-9]+)?)*", value):
                raise RuntimeError(f"{label} is not a CPU list: {value!r}")
        if self.args.auth_keys < 1 or self.args.auth_keys > 30:
            raise RuntimeError("--auth-keys must be 1..30 (the API allows 30 creates per minute)")
        if self.args.keys < 0:
            raise RuntimeError("--keys must be >= 0")
        parsed = urllib.parse.urlsplit(self.args.mock_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise RuntimeError(f"--mock-url must be an http(s) URL: {self.args.mock_url!r}")

    def _validate_container(self) -> None:
        if not _which("docker"):
            raise RuntimeError("missing required tool: docker")
        for flag, env, image in (
            ("--gateway-image", "LUMEWARP_GATEWAY_IMAGE", self.gateway_image),
            ("--cp-image", "LUMEWARP_CP_IMAGE", self.cp_image),
        ):
            if not image:
                raise RuntimeError(f"--runtime container needs {flag} (or {env})")
            result = _docker("image", "inspect", "--format", "{{.Id}}", image, check=False, timeout=30)
            if result.returncode != 0:
                raise RuntimeError(
                    f"image {image} not found locally ({flag}); the harness does not build or pull images"
                )

    def _start_db(self) -> None:
        name = f"lw-bench-pg-{secrets.token_hex(4)}"
        args = [
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "lumewarp-bench=1",
        ]
        if self.args.cpuset_db:
            args += ["--cpuset-cpus", self.args.cpuset_db]
        args += [
            "-p",
            f"127.0.0.1:{self.pg_port}:5432",
            "-e",
            f"POSTGRES_USER={PG_USER}",
            "-e",
            f"POSTGRES_PASSWORD={PG_PASSWORD}",
            "-e",
            f"POSTGRES_DB={PG_DB}",
            PG_IMAGE,
        ]
        self.container = name  # before `docker run`, so an interrupt still removes it
        result = _docker(*args, timeout=120)
        (self.logs / "docker.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        wait_until(
            lambda: _docker(
                "exec", name, "pg_isready", "-U", PG_USER, "-d", PG_DB, check=False, timeout=10
            ).returncode
            == 0,
            120,
            f"postgres container {name}",
            interval=0.2,
        )

    def _migrate(self) -> None:
        if self.containerized:
            self._migrate_container()
            return
        log = self.logs / "migrate.log"
        result = subprocess.run(
            [
                "uv",
                "run",
                "--frozen",
                "--project",
                "control-plane",
                "python",
                "-m",
                "lumewarp_control_plane",
                "migrate",
            ],
            cwd=ROOT,
            env=self.cp_env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        log.write_text(result.stdout + result.stderr, encoding="utf-8")
        if result.returncode != 0:
            raise RuntimeError(f"control-plane migrate failed:\n{_tail(log)}")

    def _migrate_container(self) -> None:
        log = self.logs / "migrate.log"
        argv = docker_cp_argv(
            image=self.cp_image,
            name=self.migrate_container_name,
            command="migrate",
            env_names=list(self.cp_vars),
            cpuset=self.cp_cpuset,
        )
        try:
            result = subprocess.run(
                argv, cwd=ROOT, env=self.cp_env, capture_output=True, text=True, timeout=600
            )
        except subprocess.TimeoutExpired:
            _docker_rm(self.migrate_container_name)
            raise RuntimeError("control-plane migrate container timed out after 600s") from None
        log.write_text(result.stdout + result.stderr, encoding="utf-8")
        if result.returncode != 0:
            _docker_rm(self.migrate_container_name)
            raise RuntimeError(f"control-plane migrate failed:\n{_tail(log)}")

    def _run_detached(self, argv: list[str], env: dict[str, str], name: str, role: str, log_name: str) -> None:
        # Record the name first: an interrupt or timeout while `docker run -d`
        # is running may leave the container behind, and cleanup() removes it
        # by name (a missing name is tolerated).
        if role == "cp":
            self.cp_container = name
        else:
            self.gateway_container = name
        result = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"docker run {name} failed ({result.returncode}):\n{result.stderr.strip()}")
        self.log_followers[role] = _follow_logs(name, self.logs / log_name)

    def _start_cp_container(self) -> None:
        argv = docker_cp_argv(
            image=self.cp_image,
            name=self.cp_container_name,
            command="serve",
            env_names=list(self.cp_vars),
            cpuset=self.cp_cpuset,
        )
        self._run_detached(argv, self.cp_env, self.cp_container_name, "cp", "cp.log")
        wait_http(
            f"http://127.0.0.1:{self.http_port}/readyz",
            180,
            alive=throttled(lambda: container_alive(self.cp_container_name)),
            what="control plane /readyz",
        )

    def _start_cp(self) -> None:
        if self.containerized:
            self._start_cp_container()
            return
        argv = [
            "uv",
            "run",
            "--frozen",
            "--project",
            "control-plane",
            "python",
            "-m",
            "lumewarp_control_plane",
            "serve",
        ]
        self.cp_proc = _spawn(
            argv,
            self.cp_env,
            self.logs / "cp.log",
            self.cp_cpuset,
            "control plane",
        )
        wait_http(
            f"http://127.0.0.1:{self.http_port}/readyz",
            180,
            process=self.cp_proc,
            what="control plane /readyz",
        )

    def _seed(self) -> None:
        assert self.session is not None
        org = self.session.post("/orgs", {"name": "bench"})
        team = self.session.post(
            "/teams", {"name": "bench", "model_access": "all", "org_id": org["id"]}
        )
        upstream = self.session.post(
            "/upstreams",
            {
                "name": "mock",
                "kind": "openai_compatible",
                "base_url": self.args.mock_url,
                "api_key": "sk-mock",
                "zone": ZONE,
            },
        )
        llm = self.session.post(
            "/models",
            {
                "name": "mock",
                "model_type": "llm",
                "price_input_nano_usd_per_mtok": 1_000_000_000,
                "price_output_nano_usd_per_mtok": 2_000_000_000,
            },
        )
        self.session.put(
            f"/models/{llm['id']}/deployments/{ZONE}",
            {"upstream_id": upstream["id"], "upstream_model": "mock"},
        )
        embedding_id = None
        if self.args.embedding:
            embedding = self.session.post(
                "/models",
                {
                    "name": "mock-embedding",
                    "model_type": "embedding",
                    "price_input_nano_usd_per_mtok": 1_000_000_000,
                },
            )
            self.session.put(
                f"/models/{embedding['id']}/deployments/{ZONE}",
                {"upstream_id": upstream["id"], "upstream_model": "mock-embedding"},
            )
            embedding_id = embedding["id"]
        messages_id = None
        messages_model = getattr(self.args, "messages_model", None)
        if messages_model:
            # /v1/messages passes through natively only to a `vllm` upstream (an
            # `openai_compatible` one would translate it to /chat/completions).
            # Called name == upstream_model, so the response is not rewritten.
            vllm = self.session.post(
                "/upstreams",
                {
                    "name": "mock-vllm",
                    "kind": "vllm",
                    "base_url": self.args.mock_url,
                    "api_key": "sk-mock",
                    "zone": ZONE,
                },
            )
            messages = self.session.post(
                "/models",
                {
                    "name": messages_model,
                    "model_type": "llm",
                    "price_input_nano_usd_per_mtok": 1_000_000_000,
                    "price_output_nano_usd_per_mtok": 2_000_000_000,
                },
            )
            self.session.put(
                f"/models/{messages['id']}/deployments/{ZONE}",
                {"upstream_id": vllm["id"], "upstream_model": messages_model},
            )
            messages_id = messages["id"]
        service_account = self.session.post(
            f"/teams/{team['id']}/service-accounts", {"name": "bench"}
        )
        keys: list[dict[str, str]] = []
        for index in range(self.args.auth_keys):
            created = self.session.post(
                f"/teams/{team['id']}/keys",
                {"name": f"bench-{index}", "service_account_id": service_account["id"]},
            )
            keys.append(
                {
                    "id": created["key"]["id"],
                    "name": f"bench-{index}",
                    "secret": created["secret"],
                }
            )
        self.api_keys = [key["secret"] for key in keys]
        self.seeded = {
            "org_id": org["id"],
            "team_id": team["id"],
            "upstream_id": upstream["id"],
            "llm_model_id": llm["id"],
            "embedding_model_id": embedding_id,
            "messages_model_id": messages_id,
            "service_account_id": service_account["id"],
            "key_ids": [key["id"] for key in keys],
            "keys": keys,
        }

    def _bulk_keys(self, count: int) -> None:
        team = uuid.UUID(str(self.seeded["team_id"]))
        account = uuid.UUID(str(self.seeded["service_account_id"]))
        nonce = secrets.token_hex(4)
        sql = f"""
BEGIN;
INSERT INTO api_keys (
    id, team_id, zone, owner_kind, service_account_id, name, key_hash, display_prefix
)
SELECT gen_random_uuid(), '{team}', '{ZONE}', 'service_account', '{account}',
       'bulk-' || g,
       sha256(convert_to('lw-bench-bulk-{nonce}-' || g, 'UTF8')),
       'lwbulk{nonce}-' || g
FROM generate_series(1, {count}) AS g;
WITH bump AS (
    UPDATE zones SET source_revision = source_revision + 1
    WHERE id = '{ZONE}' AND archived_at IS NULL
    RETURNING source_revision
)
INSERT INTO config_outbox (zone, reason, source_revision)
SELECT '{ZONE}', 'bench.bulk_keys', source_revision FROM bump;
SELECT pg_notify('lumewarp_recompile', '{ZONE}');
COMMIT;
"""
        result = _docker(
            "exec",
            "-i",
            self.container,
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            PG_USER,
            "-d",
            PG_DB,
            input_text=sql,
            timeout=600,
        )
        (self.logs / "bulk-keys.log").write_text(result.stdout + result.stderr, encoding="utf-8")

    def _latest_config(self) -> dict | None:
        assert self.session is not None
        page = self.session.get("/config/versions", params={"limit": 1, "zone": ZONE})
        items = page.get("items") or []
        return items[0] if items else None

    def _wait_key_count(self, expected: int, timeout: float) -> None:
        wait_until(
            lambda: (self._latest_config() or {}).get("key_count") == expected,
            timeout,
            f"a config version with {expected} keys",
            interval=0.05,
        )

    def _write_gateway_config(self) -> None:
        config = self.state_dir / "gateway.yaml"
        config.write_text(
            "server:\n"
            f"  listen: 127.0.0.1:{self.args.gateway_port}\n"
            f"  admin_listen: 127.0.0.1:{self.admin_port}\n"
            "  shutdown_grace_ms: 1000\n",
            encoding="utf-8",
        )

    def _start_gateway_container(self) -> None:
        # Created by the caller (not dockerd) so it stays owned by the host user.
        state_path = self.state_dir / "gateway-state"
        state_path.mkdir(parents=True, exist_ok=True)
        uid, gid = host_uid_gid()
        if os.getuid() == 0 and (uid != 0 or gid != 0):
            os.chown(state_path, uid, gid)
        llm_middleware_mount = self.llm_middleware_dir
        if os.environ.get("BENCH_IN_DOCKER") == "1" and llm_middleware_mount is not None:
            # Stage under state_dir (on the host-shared mount) so sibling
            # containers can bind-mount it when the runner runs in Docker.
            staged = self.state_dir / "llm-middleware"
            shutil.copytree(llm_middleware_mount, staged, dirs_exist_ok=True)
            llm_middleware_mount = staged
        argv = docker_gateway_argv(
            image=self.gateway_image,
            name=self.gateway_container_name,
            uid=uid,
            gid=gid,
            cpuset=self.args.cpuset_gateway,
            state_dir=self.state_dir,
            grpc_port=self.grpc_port,
            shared_limits_url=self.shared_limits_url,
            llm_middleware_dir=llm_middleware_mount,
        )
        self._run_detached(argv, self.gateway_env, self.gateway_container_name, "gateway", "gateway.log")
        wait_http(
            f"{self.admin_url}/healthz",
            60,
            alive=throttled(lambda: container_alive(self.gateway_container_name)),
            what="gateway /healthz",
        )

    def _gateway_gone(self):
        """A callable returning why the gateway stopped, or None while it runs."""
        if self.containerized:
            name = self.gateway_container_name
            return throttled(lambda: container_alive(name))
        proc = self.gateway_proc
        assert proc is not None
        return lambda: None if proc.poll() is None else f"exit {proc.returncode}"

    def _start_gateway(self) -> None:
        if self.containerized:
            self._start_gateway_container()
            return
        argv = [
            str(self.gateway_bin),
            "--control-plane",
            f"http://127.0.0.1:{self.grpc_port}",
            "--gateway-token-env",
            ZONE_TOKEN_ENV,
            "--state-dir",
            str(self.state_dir / "gateway-state"),
            "--zone",
            ZONE,
            "--local-config",
            str(self.state_dir / "gateway.yaml"),
        ]
        if self.shared_limits_url:
            argv += ["--shared-limits-redis-url", self.shared_limits_url]
        self.gateway_proc = _spawn(
            argv, self.gateway_env, self.logs / "gateway.log", self.args.cpuset_gateway, "gateway"
        )
        wait_http(
            f"{self.admin_url}/healthz",
            60,
            process=self.gateway_proc,
            what="gateway /healthz",
        )

    def gateway_version(self) -> int | None:
        try:
            status, _headers, body = _http("GET", f"{self.admin_url}/metrics", timeout=2)
        except OSError:
            return None
        if status != 200:
            return None
        value = parse_prometheus_value(body.decode("utf-8", "replace"), "lumewarp_config_version")
        return int(value) if value is not None else None

    def _chat_status(self) -> tuple[int, str]:
        key = self.api_keys[0] if self.api_keys else ""
        body = {
            "model": "mock",
            "messages": [{"role": "user", "content": "harness"}],
            "max_tokens": 8,
        }
        status, _headers, raw = _http(
            "POST",
            f"{self.gateway_url}/v1/chat/completions",
            body=body,
            headers={"authorization": f"Bearer {key}"},
            timeout=30,
        )
        return status, raw.decode("utf-8", "replace")[:500]

    def _wait_applied(self) -> None:
        gone = self._gateway_gone()
        deadline = time.monotonic() + 240
        last = "no snapshot yet"
        while time.monotonic() < deadline:
            reason = gone()
            if reason:
                raise RuntimeError(f"gateway exited before applying a snapshot ({reason})")
            latest = self._latest_config()
            applied = self.gateway_version()
            if latest is not None and applied is not None and applied == latest["version"]:
                status, body = self._chat_status()
                if status == 200:
                    return
                last = f"chat HTTP {status}: {body}"
            else:
                last = f"cp={latest['version'] if latest else None} gateway={applied}"
            time.sleep(0.05)
        raise RuntimeError(f"gateway did not apply the current snapshot: {last}")

    def _usage_count(self) -> int:
        result = _docker(
            "exec",
            self.container,
            "psql",
            "-tAc",
            "SELECT count(*) FROM usage_events",
            "-U",
            PG_USER,
            "-d",
            PG_DB,
            check=False,
            timeout=15,
        )
        try:
            return int(result.stdout.strip())
        except ValueError:
            return -1

    def _wait_usage(self) -> None:
        wait_until(
            lambda: self._usage_count() >= 1,
            20,
            "a usage event to reach the control plane",
            interval=0.2,
        )

    def _write_harness(self) -> None:
        latest = self._latest_config()
        applied = self.gateway_version()
        assert self.session is not None
        data = {
            "gateway_url": self.gateway_url,
            "admin_url": self.admin_url,
            "cp_url": f"http://127.0.0.1:{self.http_port}",
            "api_keys": self.api_keys,
            "admin_auth": {
                "kind": "cookie",
                "cookie_name": SESSION_COOKIE,
                "cookie": self.session.cookie,
                "csrf": self.session.csrf,
                "break_glass_password": self.break_glass_password,
                "api_base": self.api_base,
            },
            "db_url": self.plain_url,
            "cp_database_url": self.asyncpg_url,
            "pg_container": self.container,
            **runtime_fields(
                self.runtime,
                cp_container=self.cp_container,
                gateway_container=self.gateway_container,
                cp_image=self.cp_image,
                gateway_image=self.gateway_image,
                cp_pid=self.cp_proc.pid if self.cp_proc else None,
                gateway_pid=self.gateway_proc.pid if self.gateway_proc else None,
            ),
            "log_followers": {role: proc.pid for role, proc in self.log_followers.items()},
            "zone": ZONE,
            "versions": {
                "cp": latest["version"] if latest else None,
                "gateway": applied,
            },
            "seeded": self.seeded,
            "mock_url": self.args.mock_url,
            "cpusets": {
                "gateway": self.args.cpuset_gateway,
                "db": self.args.cpuset_db,
                "cp": self.args.cpuset_cp or self.args.cpuset_db,
            },
            "started_at": self.started_at,
        }
        path = self.state_dir / HARNESS_FILE
        _write_private_json(path, data)
        print(
            f"cp_harness: up runtime={self.runtime} zone={ZONE} pg={self.container} "
            f"gateway={self.gateway_url} cp={data['cp_url']}"
        )
        print(f"cp_harness: wrote {path}")

    def _print_logs(self) -> None:
        for name in ("cp.log", "gateway.log", "migrate.log"):
            tail = _tail(self.logs / name)
            if tail:
                print(f"cp_harness: --- {name} ---\n{tail}", file=sys.stderr)


def _which(tool: str) -> str | None:
    from shutil import which

    return which(tool)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("up", help="start the database, control plane and gateway")
    up.add_argument("--state-dir", required=True)
    up.add_argument("--gateway-port", required=True, type=int)
    up.add_argument("--mock-url", required=True)
    up.add_argument(
        "--llm-middleware-dir",
        default=None,
        help=(
            "host directory of llm-middleware components; exported as "
            "LUMEWARP_LLM_MIDDLEWARE_DIR (mounted at /plugins/llm-middleware for --runtime "
            "container)"
        ),
    )
    up.add_argument("--cpuset-gateway", default=None)
    up.add_argument("--cpuset-db", default=None)
    up.add_argument("--cpuset-cp", default=None)
    up.add_argument("--pg-port", type=int, default=None)
    up.add_argument("--keys", type=int, default=0)
    up.add_argument("--embedding", action="store_true")
    up.add_argument(
        "--messages-model",
        default=None,
        help="also seed this llm model on a `vllm` upstream for /v1/messages",
    )
    up.add_argument("--auth-keys", type=int, default=1)
    up.add_argument(
        "--runtime",
        default=default_runtime(),
        help="host (binary + uv, default) or container (images); default from BENCH_RUNTIME",
    )
    up.add_argument(
        "--gateway-image",
        default=os.environ.get("LUMEWARP_GATEWAY_IMAGE") or None,
        help="gateway image for --runtime container (default LUMEWARP_GATEWAY_IMAGE)",
    )
    up.add_argument(
        "--cp-image",
        default=os.environ.get("LUMEWARP_CP_IMAGE") or None,
        help="control-plane image for --runtime container (default LUMEWARP_CP_IMAGE)",
    )
    down = sub.add_parser("down", help="stop the gateway and control plane and remove the container")
    down.add_argument("--state-dir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "down":
        harness = Harness.__new__(Harness)
        harness.state_dir = Path(args.state_dir).resolve()
        try:
            harness.down()
            return 0
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
            print(f"cp_harness: ERROR: {err}", file=sys.stderr)
            return 2

    harness = Harness(args)

    def _stop(_signum, _frame):
        harness.cleanup()
        raise SystemExit(130)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        harness.up()
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        print(f"cp_harness: ERROR: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
