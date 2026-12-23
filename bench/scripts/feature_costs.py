#!/usr/bin/env python3
"""Feature-cost benchmark: Lumewarp latency per optional feature.

One fixed load (oha, 1000 RPS x 30 s non-stream, 3 repetitions), same mock,
same CPU sets, for:

    baseline          standalone bench/lumewarp/config.yaml
    native-router     config-weighted-5.yaml (built-in weighted, 5 members)
    wasm-router       config-cheapest-first.yaml (WASM router plugin, 5 members)
    rewrite           the same gateway, mock-renamed (response scanner)
    cp-1key           control plane (cp_harness.py), one key
    cp-10kkeys        control plane, one key + 10,000 bulk keys
    cp-key-limit      control plane, one key with the shared-limit rpm, no Redis
    cp-shared-limits  control plane + Redis shared limits, same key rpm
    wasm-guardrail    control plane, one key, one enforcing `pii-redact` guardrail on its team

Reported per variant: p50/p99 latency, Δ against the row's `reference`
(`native-router` vs `baseline`, `wasm-router` vs `native-router`,
`cp-10kkeys` vs `cp-1key`, `cp-shared-limits` vs `cp-key-limit`,
`wasm-guardrail` vs `cp-1key`, ...), CPU% and PSS of the gateway
(proc_sampler.py), achieved RPS and errors. Δ is a difference of the two median
latencies; repetitions are not interleaved, so it is not a paired difference.
Output: `feature_costs.json` and `feature_costs.md` in --out-dir. Stdlib only.

BENCH_RUNTIME=container runs every gateway from LUMEWARP_GATEWAY_IMAGE (the
standalone variants as `docker run --network host`, each with its own config
mounted read-only) and the CP variants through `cp_harness.py up --runtime
container` with LUMEWARP_CP_IMAGE as well; LUMEWARP_IMAGE_VERSION is the
shorthand for the ghcr.io images. The images must exist locally or be pullable
(this script does not build them; run.sh does). Container gateways are sampled
with cgroup_sampler.py (memory = cgroup anon, no fd count) and the output
records `runtime` and the image digests.

CPU sets come from BENCH_CPUSET_GATEWAY / _UPSTREAM / _LOAD / _DB / _CP when
set (the bench driver exports them). The WASM plugin is built with
gateway/plugins/build.sh when cheapest-first.wasm is missing; oha is taken from
OHA_BIN, PATH, or a sha256-verified /tmp or release download for the host
architecture (amd64 or arm64).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import resource
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cp_harness import (  # noqa: E402
    AdminSession,
    _docker,
    _docker_rm,
    free_port,
    http_text,
    median,
    parse_prometheus_value,
    pinned_argv,
    summarize_oha,
    summarize_samples,
    template_standalone_config,
    wait_until,
)

BENCH_DIR = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "cp_harness.py"
SAMPLER = Path(__file__).resolve().parent / "proc_sampler.py"
CGROUP_SAMPLER = Path(__file__).resolve().parent / "cgroup_sampler.py"
MOCK_BIN = Path(os.environ.get("MOCK_BIN", BENCH_DIR / "mock-upstream/target/release/mock-upstream"))
GATEWAY_BIN = Path(os.environ.get("LUMEWARP_BIN", ROOT / "gateway/target/release/lumewarp"))
OHA_VERSION = "v1.16.0"
OHA_RELEASE_URL = f"https://github.com/hatoo/oha/releases/download/{OHA_VERSION}"
OHA_SHA256_BY_ARCH = {
    "amd64": "620bb9e16fb53eabc9a3fc45f88bdb41fefa3fee5c05e75892011ce320391716",
    "arm64": "99a790eb8c3e0feaca974bd6b32f0f8d4426a0c5b289f39e833e5b2c7529cd39",
}
OHA_ARCH_ALIASES = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
}


def oha_release(machine: str | None = None) -> tuple[str, str]:
    """The pinned oha download URL and sha256 for the host architecture."""
    raw = platform.machine() if machine is None else machine
    arch = OHA_ARCH_ALIASES.get(raw.lower())
    if arch is None:
        raise RuntimeError(
            f"unsupported architecture {raw!r} for the pinned oha {OHA_VERSION} build; "
            "set OHA_BIN to an oha binary"
        )
    asset = f"oha-linux-{arch}"
    return f"{OHA_RELEASE_URL}/{asset}", OHA_SHA256_BY_ARCH[arch]


VARIANTS = (
    "baseline",
    "native-router",
    "wasm-router",
    "rewrite",
    "cp-1key",
    "wasm-guardrail",
    "cp-10kkeys",
    "cp-key-limit",
    "cp-shared-limits",
)
REFERENCES = {
    "baseline": None,
    "native-router": "baseline",
    "wasm-router": "native-router",
    "rewrite": "baseline",
    "cp-1key": "baseline",
    "cp-10kkeys": "cp-1key",
    "wasm-guardrail": "cp-1key",
    "cp-key-limit": "cp-1key",
    "cp-shared-limits": "cp-key-limit",
}
SHARED_LIMIT_RPM = 1_000_000
GATEWAY_URL_PATH = "/v1/chat/completions"
REDIS_IMAGE = "redis:7-alpine"
PG_LABEL = "lumewarp-bench=1"
RUNTIMES = ("host", "container")
CONTAINER_NOFILE = 1048576


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def gateway_version(admin_url: str) -> int | None:
    try:
        text = http_text(f"{admin_url}/metrics", timeout=3)
    except (OSError, RuntimeError):
        return None
    value = parse_prometheus_value(text, "lumewarp_config_version")
    return int(value) if value is not None else None


def _tail(path: Path, lines: int = 40) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def summarize_cpu(path: Path) -> dict:
    """summarize_samples, plus the cgroup sampler's `mem_kb` (kind from its sidecar)."""
    import csv

    summary = summarize_samples(path)
    if summary["mem_kind"] is not None:
        return summary
    try:
        with path.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return summary
    if not rows or "mem_kb" not in rows[0]:
        return summary
    mem = [int(r["mem_kb"]) for r in rows if r.get("mem_kb") not in (None, "")]
    if not mem:
        return summary
    kind = "cgroup_anon"
    try:
        sidecar = json.loads(Path(str(path) + ".meta.json").read_text(encoding="utf-8"))
        kind = sidecar.get("mem_kind") or kind
    except (OSError, ValueError, AttributeError):
        pass
    summary.update(
        {
            "avg_mem_mb": round(sum(mem) / len(mem) / 1024.0, 1),
            "max_mem_mb": round(max(mem) / 1024.0, 1),
            "mem_kind": kind,
            "samples": summary["samples"] or len(rows),
        }
    )
    return summary


def image_digest(image: str) -> str:
    """Registry digest, else the local image id (the same expression as run.sh)."""
    result = _docker(
        "image",
        "inspect",
        "--format",
        "{{if .RepoDigests}}{{index .RepoDigests 0}}{{else}}{{.Id}}{{end}}",
        image,
        check=False,
        timeout=60,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _stop(proc: subprocess.Popen | None, name: str, log: Path | None = None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
        return
    except ProcessLookupError:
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
        if log:
            print(f"feature_costs: warning: {name} did not stop\n{_tail(log)}", file=sys.stderr)


def _spawn(argv: list[str], env: dict[str, str], log_path: Path, cpuset: str | None):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = log_path.open("ab")
    try:
        proc = subprocess.Popen(
            pinned_argv(cpuset, argv),
            cwd=ROOT,
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        handle.close()
    return proc


def connections_for(rate: int) -> int:
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    conns = max((rate + 1) // 2, 64)
    return min(conns, max(soft - 1024, 64))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Variant:
    def __init__(
        self,
        name: str,
        *,
        base_url: str,
        pid: int | None,
        model: str = "mock",
        api_key: str | None = None,
        proc: subprocess.Popen | None = None,
        container: str | None = None,
    ):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.pid = pid
        self.model = model
        self.api_key = api_key
        self.proc = proc
        # Container runtime: sampled by container name; `proc` is then the
        # `docker logs -f` follower.
        self.container = container


# --------------------------------------------------------------------------- #
# Benchmark
# --------------------------------------------------------------------------- #


class FeatureCosts:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.out_dir = Path(args.out_dir).resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "logs").mkdir(exist_ok=True)
        (self.out_dir / "configs").mkdir(exist_ok=True)
        (self.out_dir / "raw").mkdir(exist_ok=True)
        self.cleanup: list = []
        self.mock_proc: subprocess.Popen | None = None
        self.mock_url = args.mock_url
        self.mock_port = None
        self.redis_container = ""
        self.redis_url = ""
        self.base_env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("LUMEWARP_", "OTEL_"))
        }
        self.oha = self._ensure_oha()
        self.cs_gateway = os.environ.get("BENCH_CPUSET_GATEWAY")
        self.cs_upstream = os.environ.get("BENCH_CPUSET_UPSTREAM")
        self.cs_load = os.environ.get("BENCH_CPUSET_LOAD")
        self.cs_db = os.environ.get("BENCH_CPUSET_DB")
        self.cs_cp = os.environ.get("BENCH_CPUSET_CP")
        self.runtime = os.environ.get("BENCH_RUNTIME") or "host"
        if self.runtime not in RUNTIMES:
            raise RuntimeError(f"BENCH_RUNTIME must be host or container, not {self.runtime!r}")
        version = os.environ.get("LUMEWARP_IMAGE_VERSION") or ""
        self.gateway_image = os.environ.get("LUMEWARP_GATEWAY_IMAGE") or (
            f"ghcr.io/lumewarp/lumewarp-gateway:{version}" if version else ""
        )
        self.cp_image = os.environ.get("LUMEWARP_CP_IMAGE") or (
            f"ghcr.io/lumewarp/lumewarp-control-plane:{version}" if version else ""
        )
        self.images: dict[str, dict[str, str | None]] = {}
        if self.runtime == "container":
            self._resolve_images()

    # lifecycle -------------------------------------------------------------

    def _resolve_images(self) -> None:
        """Container runtime: both images present (pulled if missing) and their digests."""
        for role, image, env in (
            ("gateway", self.gateway_image, "LUMEWARP_GATEWAY_IMAGE"),
            ("cp", self.cp_image, "LUMEWARP_CP_IMAGE"),
        ):
            if not image:
                raise RuntimeError(
                    f"BENCH_RUNTIME=container needs {env} (or LUMEWARP_IMAGE_VERSION); "
                    "build the images with bench/scripts/run.sh or docker build"
                )
            if _docker("image", "inspect", image, check=False, timeout=60).returncode != 0:
                print(f"feature_costs: pulling {image}")
                pulled = _docker("pull", image, check=False, timeout=900)
                if pulled.returncode != 0:
                    raise RuntimeError(f"docker pull {image} failed: {pulled.stderr[-800:]}")
            digest = image_digest(image)
            if not digest:
                raise RuntimeError(f"cannot resolve the digest of {image}")
            self.images[role] = {"image": image, "digest": digest}

    def _ensure_oha(self) -> Path:
        # OHA_BIN and PATH are explicit user choices; everything else (the /tmp
        # helper copy, the download) is verified against the pinned digest.
        explicit = os.environ.get("OHA_BIN")
        if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
            return Path(explicit)
        from_path = shutil.which("oha")
        if from_path:
            return Path(from_path)
        url, expected_sha = oha_release()
        tmp_candidate = Path("/tmp/lw-bench-tools/oha")
        if tmp_candidate.is_file() and os.access(tmp_candidate, os.X_OK):
            actual = _sha256(tmp_candidate)
            if actual == expected_sha:
                return tmp_candidate
            print(
                f"feature_costs: ignoring {tmp_candidate}: sha256 {actual} != {expected_sha}",
                file=sys.stderr,
            )
        dest = self.out_dir / "bin" / "oha"
        dest.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=120) as response, dest.open("wb") as out:
            for chunk in iter(lambda: response.read(1 << 20), b""):
                digest.update(chunk)
                out.write(chunk)
        actual = digest.hexdigest()
        if actual != expected_sha:
            dest.unlink(missing_ok=True)
            raise RuntimeError(f"oha sha256 mismatch: {actual} != {expected_sha}")
        dest.chmod(0o755)
        return dest

    def start_mock(self) -> None:
        if self.mock_url:
            parsed = urllib.parse.urlsplit(self.mock_url)
            if parsed.port is None:
                raise RuntimeError("--mock-url must include an explicit port")
            self.mock_port = parsed.port
            return
        if not MOCK_BIN.is_file():
            raise RuntimeError(f"mock binary not found: {MOCK_BIN}")
        self.mock_port = self.args.mock_port or free_port()
        argv = [
            str(MOCK_BIN),
            "--listen",
            f"127.0.0.1:{self.mock_port}",
            "--latency-ms",
            str(self.args.mock_latency_ms),
            "--stream-chunks",
            "4",
            "--chunk-interval-ms",
            "2",
        ]
        self.mock_proc = _spawn(
            argv, self.base_env, self.out_dir / "logs/mock.log", self.cs_upstream
        )
        self.cleanup.append(self.stop_mock)
        wait_until(
            lambda: self._http_ok(f"http://127.0.0.1:{self.mock_port}/health"),
            15,
            "mock upstream health",
            interval=0.1,
        )
        self.mock_url = f"http://127.0.0.1:{self.mock_port}/v1"

    def stop_mock(self) -> None:
        _stop(self.mock_proc, "mock", self.out_dir / "logs/mock.log")
        self.mock_proc = None

    def _http_ok(self, url: str) -> bool:
        import urllib.error

        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status == 200
        except (urllib.error.URLError, OSError):
            return False

    def ensure_plugin(self) -> Path:
        plugin_dir = ROOT / "gateway/target/plugins/router"
        wasm = plugin_dir / "cheapest-first.wasm"
        if not wasm.is_file():
            print("feature_costs: building the WASM router plugins")
            result = subprocess.run(
                ["bash", "gateway/plugins/build.sh"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=900,
            )
            (self.out_dir / "logs/plugin-build.log").write_text(
                result.stdout + result.stderr, encoding="utf-8"
            )
            if result.returncode != 0 or not wasm.is_file():
                raise RuntimeError(
                    "gateway/plugins/build.sh did not produce cheapest-first.wasm; "
                    f"see {self.out_dir / 'logs/plugin-build.log'}"
                )
        return plugin_dir

    def ensure_llm_plugin(self) -> Path:
        """The `pii-redact` llm-middleware component, built with build.sh when missing."""
        wasm = ROOT / "gateway/target/plugins/llm-middleware/pii-redact.wasm"
        if not wasm.is_file():
            print("feature_costs: building the WASM llm-middleware plugins")
            result = subprocess.run(
                ["bash", "gateway/plugins/build.sh"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=900,
            )
            (self.out_dir / "logs/plugin-build.log").write_text(
                result.stdout + result.stderr, encoding="utf-8"
            )
            if result.returncode != 0 or not wasm.is_file():
                raise RuntimeError(
                    "gateway/plugins/build.sh did not produce pii-redact.wasm; "
                    f"see {self.out_dir / 'logs/plugin-build.log'}"
                )
        return wasm.parent

    def start_standalone(
        self, name: str, config_src: Path, model: str, plugin_dir: Path | None = None
    ) -> Variant:
        if self.runtime == "host" and not GATEWAY_BIN.is_file():
            raise RuntimeError(f"gateway binary not found: {GATEWAY_BIN}")
        port = free_port()
        admin = free_port()
        text = config_src.read_text(encoding="utf-8")
        templated = template_standalone_config(
            text, mock_port=self.mock_port, gateway_port=port, admin_port=admin
        )
        config_path = self.out_dir / "configs" / f"{name}.yaml"
        config_path.write_text(templated, encoding="utf-8")
        if self.runtime == "container":
            return self._start_standalone_container(name, config_path, model, port, admin, plugin_dir)
        env = dict(self.base_env)
        if plugin_dir is not None:
            env["LUMEWARP_ROUTER_PLUGIN_DIR"] = str(plugin_dir)
        log = self.out_dir / "logs" / f"{name}.log"
        proc = _spawn([str(GATEWAY_BIN), "--config", str(config_path)], env, log, self.cs_gateway)
        self.cleanup.append(lambda: _stop(proc, name, log))
        if proc.poll() is not None:
            raise RuntimeError(f"{name}: gateway exited immediately:\n{_tail(log)}")
        wait_until(
            lambda: self._http_ok(f"http://127.0.0.1:{admin}/healthz"),
            30,
            f"{name} gateway /healthz",
            interval=0.1,
        )
        wait_until(
            lambda: self._chat_ok(f"http://127.0.0.1:{port}", model, None),
            30,
            f"{name} chat",
            interval=0.1,
        )
        return Variant(name, base_url=f"http://127.0.0.1:{port}", pid=proc.pid, model=model, proc=proc)

    def _start_standalone_container(
        self,
        name: str,
        config_path: Path,
        model: str,
        port: int,
        admin: int,
        plugin_dir: Path | None,
    ) -> Variant:
        """The gateway image with this variant's config, like run.sh's container runtime."""
        container = f"lw-bench-gw-fc-{secrets.token_hex(4)}-{name}"
        env = dict(self.base_env)
        argv = [
            "docker",
            "run",
            "-d",
            "--name",
            container,
            "--network",
            "host",
            "--label",
            PG_LABEL,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--ulimit",
            f"nofile={CONTAINER_NOFILE}:{CONTAINER_NOFILE}",
        ]
        if self.cs_gateway:
            argv += ["--cpuset-cpus", self.cs_gateway]
        argv += ["-v", f"{config_path}:/etc/lumewarp/config.yaml:ro"]
        if plugin_dir is not None:
            env["LUMEWARP_ROUTER_PLUGIN_DIR"] = "/plugins/router"
            argv += ["-v", f"{plugin_dir}:/plugins/router:ro", "-e", "LUMEWARP_ROUTER_PLUGIN_DIR"]
        argv += [self.gateway_image, "--config", "/etc/lumewarp/config.yaml"]
        log = self.out_dir / "logs" / f"{name}.log"
        # Registered before `docker run`: an interrupt, a timeout or a failed
        # follower spawn must not leave the container running.
        variant = Variant(
            name,
            base_url=f"http://127.0.0.1:{port}",
            pid=None,
            model=model,
            proc=None,
            container=container,
        )
        self.cleanup.append(lambda: self.stop_variant(variant))
        started = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        if started.returncode != 0:
            raise RuntimeError(f"{name}: docker run failed: {started.stderr[-800:]}")
        variant.proc = _spawn(["docker", "logs", "-f", container], self.base_env, log, None)

        def ready() -> bool:
            state = _docker(
                "inspect", "-f", "{{.State.Running}}", container, check=False, timeout=10
            ).stdout.strip()
            if state != "true":
                raise RuntimeError(f"{name}: gateway container exited:\n{_tail(log)}")
            return self._http_ok(f"http://127.0.0.1:{admin}/healthz")

        wait_until(ready, 30, f"{name} gateway /healthz", interval=0.2)
        wait_until(
            lambda: self._chat_ok(f"http://127.0.0.1:{port}", model, None),
            30,
            f"{name} chat",
            interval=0.1,
        )
        return variant

    def stop_variant(self, variant: Variant) -> None:
        """Stop a standalone gateway: its container (then its log follower) or its process."""
        log = self.out_dir / "logs" / f"{variant.name}.log"
        if variant.container:
            _docker("stop", "-t", "5", variant.container, check=False, timeout=60)
            _docker_rm(variant.container)
        _stop(variant.proc, variant.name, log)

    def start_redis(self) -> str:
        name = f"lw-bench-redis-{secrets.token_hex(4)}"
        port = free_port()
        args = ["run", "-d", "--name", name, "--label", PG_LABEL]
        if self.cs_db:
            args += ["--cpuset-cpus", self.cs_db]
        args += ["-p", f"127.0.0.1:{port}:6379", REDIS_IMAGE]
        _docker(*args, timeout=120)
        self.redis_container = name
        wait_until(
            lambda: _docker(
                "exec", name, "redis-cli", "ping", check=False, timeout=10
            ).stdout.strip()
            == "PONG",
            30,
            f"redis container {name}",
            interval=0.2,
        )
        self.redis_url = f"redis://127.0.0.1:{port}/0"
        self.cleanup.append(self.stop_redis)
        return self.redis_url

    def stop_redis(self) -> None:
        _docker_rm(self.redis_container)
        self.redis_container = ""
        self.redis_url = ""

    def up_harness(
        self,
        name: str,
        keys: int,
        shared_url: str | None,
        llm_middleware_dir: Path | None = None,
    ) -> dict:
        state = self.out_dir / f"harness-{name}"
        shutil.rmtree(state, ignore_errors=True)
        argv = [
            sys.executable,
            "-I",
            str(HARNESS),
            "up",
            "--state-dir",
            str(state),
            "--gateway-port",
            str(free_port()),
            "--mock-url",
            self.mock_url,
            "--auth-keys",
            "1",
            "--keys",
            str(keys),
        ]
        for flag, value in (
            ("--cpuset-gateway", self.cs_gateway),
            ("--cpuset-db", self.cs_db),
            ("--cpuset-cp", self.cs_cp),
        ):
            if value:
                argv += [flag, value]
        argv += ["--runtime", self.runtime]
        if llm_middleware_dir is not None:
            argv += ["--llm-middleware-dir", str(llm_middleware_dir)]
        if self.runtime == "container":
            argv += ["--gateway-image", self.gateway_image, "--cp-image", self.cp_image]
        env = dict(os.environ)
        env.pop("BENCH_SHARED_LIMITS_REDIS_URL", None)
        if shared_url:
            env["BENCH_SHARED_LIMITS_REDIS_URL"] = shared_url
        log = self.out_dir / "logs" / f"harness-{name}.log"
        result = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)
        log.write_text(result.stdout + result.stderr, encoding="utf-8")
        if result.returncode != 0:
            raise RuntimeError(
                f"cp_harness up for {name} failed ({result.returncode}); see {log}\n"
                f"{result.stdout[-3000:]}\n{result.stderr[-3000:]}"
            )
        data = json.loads((state / "harness.json").read_text(encoding="utf-8"))
        self.cleanup.append(lambda: self.down_harness(state))
        return data

    def down_harness(self, state: Path) -> None:
        subprocess.run(
            [sys.executable, "-I", str(HARNESS), "down", "--state-dir", str(state)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def cp_variant(
        self,
        name: str,
        keys: int,
        shared_url: str | None = None,
        key_rpm: int | None = None,
        llm_middleware_dir: Path | None = None,
    ) -> tuple[Variant, dict]:
        data = self.up_harness(name, keys, shared_url, llm_middleware_dir)
        admin_url = data["admin_url"]
        if llm_middleware_dir is not None:
            self.attach_guardrail(data)
        if key_rpm is not None:
            session = AdminSession.from_harness(data)
            key_id = (data.get("seeded") or {}).get("key_ids", [None])[0]
            if not key_id:
                raise RuntimeError(f"{name}: harness.json has no key id")
            before = gateway_version(admin_url) or 0
            session.patch(f"/keys/{key_id}", {"rpm_limit": key_rpm})
            wait_until(
                lambda: (gateway_version(admin_url) or 0) > before,
                30,
                f"{name}: gateway to apply the key rpm limit",
                interval=0.02,
            )
        if shared_url:
            wait_until(
                lambda: "lumewarp_shared_limits_fallback"
                in http_text(f"{admin_url}/metrics", timeout=3),
                15,
                f"{name}: shared-limits metrics to be registered",
                interval=0.1,
            )
            fallback = parse_prometheus_value(
                http_text(f"{admin_url}/metrics", timeout=3), "lumewarp_shared_limits_fallback"
            )
            if fallback != 0:
                raise RuntimeError(f"{name}: shared limits are in fallback (value {fallback})")
        if self.runtime == "container":
            container = (data.get("containers") or {}).get("gateway")
            if not container:
                raise RuntimeError(f"{name}: harness.json has no containers.gateway")
            variant = Variant(
                name,
                base_url=data["gateway_url"],
                pid=None,
                api_key=data["api_keys"][0],
                container=container,
            )
        else:
            variant = Variant(
                name,
                base_url=data["gateway_url"],
                pid=int(data["pids"]["gateway"]),
                api_key=data["api_keys"][0],
            )
        return variant, data

    def attach_guardrail(self, data: dict) -> None:
        """One enforcing `pii-redact` bound to the seeded team, and prove it runs.

        The definition is accepted only once a connected gateway reports the plugin, and
        the benchmark is meaningful only when the gateway has applied the version that
        carries the binding: both are awaited, then one chat must record an `allow`
        decision for it (the load's body has no PII, so every request takes that path).
        """
        session = AdminSession.from_harness(data)
        admin_url = data["admin_url"]

        def reported() -> bool:
            items = session.get("/plugins", params={"kind": "llm-middleware"})["items"]
            return any(
                item["name"] == "pii_redact"
                and any(gateway["connected"] for gateway in item["gateways"])
                for item in items
            )

        wait_until(reported, 60, "a gateway to report pii_redact", interval=0.1)
        before = gateway_version(admin_url) or 0
        rule = session.post(
            "/guardrails",
            {
                "name": "pii-redact",
                "mode": "enforce",
                "plugin": "pii_redact",
                "params": {"action": "redact"},
                "on_error": "fail_closed",
            },
        )
        session.post(
            f"/guardrails/{rule['id']}/attachments",
            {"zone": data["zone"], "team_id": data["seeded"]["team_id"]},
        )
        wait_until(
            lambda: (gateway_version(admin_url) or 0) > before,
            60,
            "the gateway to apply the guardrail binding",
            interval=0.05,
        )
        used = self._chat_ok(data["gateway_url"], "mock", data["api_keys"][0])
        if not used:
            raise RuntimeError("wasm-guardrail: warmup chat through the guardrail failed")
        metrics = http_text(f"{admin_url}/metrics", timeout=3)
        if "lumewarp_guardrail_decisions_total" not in metrics:
            raise RuntimeError("wasm-guardrail: the gateway recorded no guardrail decision")

    # load ------------------------------------------------------------------

    def _chat_ok(self, base_url: str, model: str, api_key: str | None) -> bool:
        from cp_harness import _http

        headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        body = {"model": model, "messages": [{"role": "user", "content": "warmup"}], "max_tokens": 4}
        try:
            status, _headers, _raw = _http(
                "POST", f"{base_url}{GATEWAY_URL_PATH}", body=body, headers=headers, timeout=10
            )
        except OSError:
            return False
        return status == 200

    def _oha_args(self, variant: Variant, duration: int, out: Path) -> list[str]:
        conns = connections_for(self.args.rate)
        body = json.dumps(
            {
                "model": variant.model,
                "messages": [{"role": "user", "content": "bench"}],
                "max_tokens": 16,
                "temperature": 0,
            },
            separators=(",", ":"),
        )
        args = [
            str(self.oha),
            "--no-tui",
            "--output-format",
            "json",
            "-o",
            str(out),
            "-q",
            str(self.args.rate),
            "--latency-correction",
            "-z",
            f"{duration}s",
            "-c",
            str(conns),
            "-m",
            "POST",
            "-T",
            "application/json",
            "-d",
            body,
            "-t",
            "600s",
        ]
        if variant.api_key:
            args += ["-H", f"Authorization: Bearer {variant.api_key}"]
        args.append(f"{variant.base_url}{GATEWAY_URL_PATH}")
        return args

    def warmup(self, variant: Variant) -> None:
        if self.args.warmup_secs <= 0:
            return
        out = self.out_dir / "raw" / variant.name / "warmup.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            pinned_argv(self.cs_load, self._oha_args(variant, self.args.warmup_secs, out)),
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=self.args.warmup_secs + 120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"{variant.name}: warmup oha failed: {result.stderr[-800:]}")

    def run_once(self, variant: Variant, rep: int) -> dict:
        out_dir = self.out_dir / "raw" / variant.name
        raw = out_dir / f"rep{rep}.json"
        cpu = out_dir / f"rep{rep}.cpu.csv"
        out_dir.mkdir(parents=True, exist_ok=True)
        sampler_log_path = self.out_dir / "logs" / f"sampler-{variant.name}.log"
        sampler_log = sampler_log_path.open("ab")
        if variant.container:
            target = [str(CGROUP_SAMPLER), "--container", variant.container]
        else:
            target = [str(SAMPLER), "--pid", str(variant.pid)]
        sampler = subprocess.Popen(
            pinned_argv(
                self.cs_load,
                [sys.executable, "-I", *target, "--interval", "1", "--out", str(cpu)],
            ),
            cwd=ROOT,
            stdout=sampler_log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        sampler_log.close()
        time.sleep(0.3)
        if variant.container and sampler.poll() is not None:
            # cgroup_sampler.py fails loudly rather than writing zeros.
            raise RuntimeError(
                f"{variant.name}: cgroup sampler failed for {variant.container}:\n"
                f"{_tail(sampler_log_path)}"
            )
        try:
            result = subprocess.run(
                pinned_argv(self.cs_load, self._oha_args(variant, self.args.duration, raw)),
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=self.args.duration + 180,
            )
        finally:
            try:
                os.killpg(sampler.pid, signal.SIGTERM)
                sampler.wait(timeout=10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(sampler.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if result.returncode != 0:
            raise RuntimeError(
                f"{variant.name} rep {rep}: oha failed ({result.returncode}): {result.stderr[-800:]}"
            )
        doc = json.loads(raw.read_text(encoding="utf-8"))
        summary = summarize_oha(doc)
        return {
            "p50": summary["latency_ms"]["p50"],
            "p90": summary["latency_ms"]["p90"],
            "p99": summary["latency_ms"]["p99"],
            "max": summary["latency_ms"]["max"],
            "rps": summary["rps"],
            "error_rate": summary["error_rate"],
            "cpu": summarize_cpu(cpu),
        }

    def measure(self, variant: Variant) -> dict:
        self.warmup(variant)
        runs = [self.run_once(variant, rep + 1) for rep in range(self.args.repeat)]
        return {
            "name": variant.name,
            "model": variant.model,
            "auth": bool(variant.api_key),
            "runs": runs,
            "latency_ms": {
                "p50": median([run["p50"] for run in runs]),
                "p90": median([run["p90"] for run in runs]),
                "p99": median([run["p99"] for run in runs]),
                "max": median([run["max"] for run in runs]),
            },
            "rps": median([run["rps"] for run in runs]),
            "error_rate": median([run["error_rate"] for run in runs], 6),
            "cpu": {
                "avg_pct": median([run["cpu"]["avg_pct"] for run in runs], 2),
                "max_pct": median([run["cpu"]["max_pct"] for run in runs], 2),
                "avg_mem_mb": median([run["cpu"]["avg_mem_mb"] for run in runs], 1),
                "max_mem_mb": median([run["cpu"]["max_mem_mb"] for run in runs], 1),
                "mem_kind": next(
                    (run["cpu"]["mem_kind"] for run in runs if run["cpu"]["mem_kind"]), None
                ),
            },
        }

    def overhead(self, rows: dict[str, dict]) -> None:
        """Δ against each row's proper reference (difference of medians).

        Repetitions of a variant run after the reference's, so a per-repetition
        pairing would pretend a pairing that the schedule does not provide;
        the Δ is the difference of the two median latencies instead.
        """
        for name, row in rows.items():
            reference = REFERENCES.get(name)
            row["reference"] = reference
            row["overhead_basis"] = "difference_of_medians"
            if reference is None:
                row["overhead_ms"] = {"p50": 0.0, "p99": 0.0}
                continue
            ref = rows.get(reference)
            if ref is None:
                row["overhead_ms"] = {"p50": None, "p99": None}
                continue
            row["overhead_ms"] = {
                "p50": (
                    round(row["latency_ms"]["p50"] - ref["latency_ms"]["p50"], 3)
                    if row["latency_ms"]["p50"] is not None
                    and ref["latency_ms"]["p50"] is not None
                    else None
                ),
                "p99": (
                    round(row["latency_ms"]["p99"] - ref["latency_ms"]["p99"], 3)
                    if row["latency_ms"]["p99"] is not None
                    and ref["latency_ms"]["p99"] is not None
                    else None
                ),
            }

    # output ----------------------------------------------------------------

    def render(self, rows: dict[str, dict]) -> str:
        lines = [
            "# Feature costs",
            "",
            f"oha {self.args.rate} RPS x {self.args.duration} s non-stream, "
            f"{self.args.repeat} repetition(s), {self.args.warmup_secs} s warmup per variant; "
            "the same mock and CPU sets for every row.",
            "",
            "| variant | reference | model | p50 ms | p99 ms | Δp50 vs ref ms | Δp99 vs ref ms | rps | err % | CPU avg/max % | "
            f"{self._mem_header(rows)} max MiB |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]

        def f(value, digits=2):
            return "–" if value is None else f"{value:.{digits}f}"

        for name in VARIANTS:
            row = rows.get(name)
            if row is None:
                continue
            lat = row["latency_ms"]
            ovh = row.get("overhead_ms") or {}
            cpu = row["cpu"]
            lines.append(
                f"| {name} | {row.get('reference') or '–'} | {row['model']} | {f(lat['p50'])} | "
                f"{f(lat['p99'])} | {f(ovh.get('p50'))} | {f(ovh.get('p99'))} | "
                f"{f(row['rps'], 0)} | "
                f"{f((row['error_rate'] or 0) * 100)} | "
                f"{f(cpu['avg_pct'], 1)}/{f(cpu['max_pct'], 1)} | {f(cpu['max_mem_mb'], 1)} |"
            )
        lines += [
            "",
            "Δ is the difference of the two variants' median latencies against the row's",
            "`reference`; repetitions are not interleaved, so it is not a paired difference.",
            "`native-router` and `wasm-router` share the same five-member topology, so their",
            "Δ isolates the router implementation; `cp-10kkeys` is compared with `cp-1key` and",
            "`cp-shared-limits` with `cp-key-limit` (same rpm limit, with and without Redis),",
            "so the CP/auth/usage baseline cancels. `rewrite` calls `baseline` under",
            "`mock-renamed` so every response is scanned. `wasm-guardrail` runs the same",
            "control-plane setup as `cp-1key` with one enforcing `pii-redact` guardrail bound",
            "to the key's team, so its Δ isolates the WASM request hook.",
        ]
        return "\n".join(lines) + "\n"

    @staticmethod
    def _mem_header(rows: dict[str, dict]) -> str:
        """PSS for /proc samples; anon when the gateways were containers."""
        kinds = {(row.get("cpu") or {}).get("mem_kind") for row in rows.values()}
        return "anon" if "cgroup_anon" in kinds else "PSS"

    def write_outputs(self, rows: dict[str, dict], flags: list[dict]) -> tuple[Path, Path]:
        result = {
            "run_id": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
            "runtime": self.runtime,
            "images": self.images or None,
            "rate": self.args.rate,
            "duration_secs": self.args.duration,
            "repetitions": self.args.repeat,
            "warmup_secs": self.args.warmup_secs,
            "variants": rows,
            "flags": flags,
        }
        json_path = self.out_dir / "feature_costs.json"
        md_path = self.out_dir / "feature_costs.md"
        json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(self.render(rows), encoding="utf-8")
        return json_path, md_path

    def close(self) -> None:
        while self.cleanup:
            action = self.cleanup.pop()
            try:
                action()
            except Exception as err:  # noqa: BLE001 - best-effort cleanup
                print(f"feature_costs: cleanup warning: {err}", file=sys.stderr)


def decode_variants(value: str) -> list[str]:
    names = [name.strip() for name in value.split(",") if name.strip()]
    unknown = [name for name in names if name not in VARIANTS]
    if unknown:
        raise SystemExit(f"feature_costs: unknown variants: {', '.join(unknown)}")
    return names


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=30, help="seconds per measured repetition")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--warmup-secs", type=int, default=5)
    parser.add_argument("--mock-latency-ms", type=int, default=50)
    parser.add_argument("--mock-port", type=int, default=None)
    parser.add_argument("--mock-url", default=None, help="use an existing mock instead of starting one")
    parser.add_argument("--out-dir", default=None)
    parser.add_argument(
        "--variants",
        default=",".join(VARIANTS),
        help=f"comma-separated subset of: {', '.join(VARIANTS)}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.duration <= 0 or args.repeat <= 0 or args.rate <= 0:
        print("feature_costs: ERROR: --rate/--duration/--repeat must be positive", file=sys.stderr)
        return 2
    selected = decode_variants(args.variants)
    if args.out_dir is None:
        args.out_dir = str(BENCH_DIR / "results" / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) / "features")
    try:
        bench = FeatureCosts(args)
    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
        print(f"feature_costs: ERROR: {err}", file=sys.stderr)
        return 2

    def _stop_signals(_signum, _frame):
        bench.close()
        raise SystemExit(130)

    signal.signal(signal.SIGTERM, _stop_signals)
    signal.signal(signal.SIGINT, _stop_signals)
    try:
        bench.start_mock()
        plugin_dir = bench.ensure_plugin() if "wasm-router" in selected else None
        llm_plugin_dir = bench.ensure_llm_plugin() if "wasm-guardrail" in selected else None
        rows: dict[str, dict] = {}
        if "baseline" in selected or "rewrite" in selected:
            baseline_variant = bench.start_standalone(
                "baseline", BENCH_DIR / "lumewarp/config.yaml", "mock"
            )
            if "baseline" in selected:
                print("feature_costs: baseline")
                rows["baseline"] = bench.measure(baseline_variant)
            if "rewrite" in selected:
                print("feature_costs: rewrite")
                rewrite = Variant(
                    "rewrite",
                    base_url=baseline_variant.base_url,
                    pid=baseline_variant.pid,
                    model="mock-renamed",
                    container=baseline_variant.container,
                )
                rows["rewrite"] = bench.measure(rewrite)
            bench.stop_variant(baseline_variant)
        if "native-router" in selected:
            native_router = bench.start_standalone(
                "native-router", BENCH_DIR / "lumewarp/config-weighted-5.yaml", "mock"
            )
            print("feature_costs: native-router")
            rows["native-router"] = bench.measure(native_router)
            bench.stop_variant(native_router)
        if "wasm-router" in selected:
            assert plugin_dir is not None
            wasm = bench.start_standalone(
                "wasm-router",
                BENCH_DIR / "lumewarp/config-cheapest-first.yaml",
                "mock",
                plugin_dir,
            )
            print("feature_costs: wasm-router")
            rows["wasm-router"] = bench.measure(wasm)
            bench.stop_variant(wasm)
        if "cp-1key" in selected:
            print("feature_costs: cp-1key")
            variant, _data = bench.cp_variant("cp-1key", 0)
            rows["cp-1key"] = bench.measure(variant)
            bench.down_harness(bench.out_dir / "harness-cp-1key")
        if "wasm-guardrail" in selected:
            assert llm_plugin_dir is not None
            print("feature_costs: wasm-guardrail")
            variant, _data = bench.cp_variant(
                "wasm-guardrail", 0, llm_middleware_dir=llm_plugin_dir
            )
            rows["wasm-guardrail"] = bench.measure(variant)
            bench.down_harness(bench.out_dir / "harness-wasm-guardrail")
        if "cp-10kkeys" in selected:
            print("feature_costs: cp-10kkeys")
            variant, _data = bench.cp_variant("cp-10kkeys", 10_000)
            rows["cp-10kkeys"] = bench.measure(variant)
            bench.down_harness(bench.out_dir / "harness-cp-10kkeys")
        if "cp-key-limit" in selected:
            print("feature_costs: cp-key-limit")
            variant, _data = bench.cp_variant(
                "cp-key-limit", 0, key_rpm=SHARED_LIMIT_RPM
            )
            rows["cp-key-limit"] = bench.measure(variant)
            bench.down_harness(bench.out_dir / "harness-cp-key-limit")
        shared_fallback_after = None
        if "cp-shared-limits" in selected:
            print("feature_costs: cp-shared-limits")
            redis_url = bench.start_redis()
            variant, shared_data = bench.cp_variant(
                "cp-shared-limits", 0, redis_url, key_rpm=SHARED_LIMIT_RPM
            )
            rows["cp-shared-limits"] = bench.measure(variant)
            # The pre-load check only proves the Redis path was wired; a
            # connection that dies under load would silently count per gateway.
            try:
                shared_fallback_after = parse_prometheus_value(
                    http_text(f"{shared_data['admin_url']}/metrics", timeout=3),
                    "lumewarp_shared_limits_fallback",
                )
            except (OSError, RuntimeError):
                shared_fallback_after = None
            rows["cp-shared-limits"]["fallback_after_load"] = shared_fallback_after
            bench.down_harness(bench.out_dir / "harness-cp-shared-limits")
            bench.stop_redis()
        bench.overhead(rows)
        flags = []
        for name, row in rows.items():
            reasons = []
            if (row["rps"] or 0) < 0.9 * args.rate:
                reasons.append(f"achieved {row['rps']:.0f} rps < 90% of {args.rate}")
            if (row["error_rate"] or 0) > 0.01:
                reasons.append(f"error rate {(row['error_rate'] or 0) * 100:.2f}%")
            if reasons:
                flags.append({"scenario": name, "reasons": reasons})
        if shared_fallback_after not in (None, 0):
            flags.append(
                {
                    "scenario": "cp-shared-limits",
                    "reasons": [
                        "shared limits fell back to per-gateway counting after the load "
                        f"(lumewarp_shared_limits_fallback={shared_fallback_after:g})"
                    ],
                }
            )
        json_path, md_path = bench.write_outputs(rows, flags)
        print(bench.render(rows))
        print(f"wrote {json_path}")
        print(f"wrote {md_path}")
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        print(f"feature_costs: ERROR: {err}", file=sys.stderr)
        return 1
    finally:
        bench.close()


if __name__ == "__main__":
    sys.exit(main())
