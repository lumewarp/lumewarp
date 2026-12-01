#!/usr/bin/env python3
"""Anthropic Messages overhead: `/v1/messages` passthrough and translation vs chat.

One standalone gateway (`messages-config.yaml`) calls one mock upstream through two
kinds, so every request pays the same upstream cost and the only difference is the
gateway path:

    chat-direct               POST mock /v1/chat/completions           (baseline)
    chat-gateway              POST gateway /v1/chat/completions, model `mock`
                              (called name == upstream model: the fast path)
    chat-renamed              POST gateway /v1/chat/completions, model `chat-renamed`
                              (the response `model` is rewritten)
    messages-direct           POST mock /v1/messages                   (baseline)
    messages-passthrough      POST gateway /v1/messages, vllm upstream (native body/SSE)
    messages-translate        POST gateway /v1/messages, openai_compatible upstream
                              (translated to /chat/completions and back)

Non-stream latency comes from oha (end-to-end); stream latency comes from a small
threaded SSE client that records TTFT (first content delta) and total (message_stop
or `[DONE]`) per stream. Overhead is the difference of the two medians at the same
offered load on the same machine:

    chat-gateway, chat-renamed        vs chat-direct
    messages-passthrough              vs messages-direct
    messages-translate                vs chat-direct (its upstream call is chat)

The `messages-translate` row therefore includes the translation and the transcoding;
`messages-passthrough` includes the nested `message.model` rewrite that a called name
different from the upstream model triggers. `chat-renamed` is the chat path under the
same rewrite, so the translate delta against it isolates the translation itself.

Output: `messages_overhead.json` and `messages_overhead.md` in --out-dir (default
`bench/results/<UTC timestamp>/messages`). Stdlib only.

    cargo build --release -p lumewarp-gateway
    (cd bench/mock-upstream && cargo build --release)
    MOCK_PORT=9200 GATEWAY_PORT=4200 bench/scripts/messages_overhead.py

Port 9000 is MinIO on some dev machines; 9100/4100 may be a running dev stack, so
override the defaults. `BENCH_CPUSET_*` (exported by run.sh) pin the processes when
set; without them nothing is pinned.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cp_harness import (
    free_port,
    pinned_argv,
    summarize_oha,
    template_standalone_config,
    wait_until,
)

BENCH_DIR = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(__file__).resolve().parent / "messages-config.yaml"
GATEWAY_BIN = Path(
    os.environ.get("LUMEWARP_BIN", ROOT / "gateway/target/release/lumewarp")
)
MOCK_BIN = Path(
    os.environ.get("MOCK_BIN", BENCH_DIR / "mock-upstream/target/release/mock-upstream")
)
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_BETA = "prompt-caching-2024-07-31"


def log(message: str) -> None:
    print(f"[messages-overhead] {message}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------- #


def percentile(values: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile of `values` (None for an empty list)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[rank]


def first_content(value: object) -> bool:
    """Whether one SSE data object carries a non-empty content delta.

    Chat chunks carry `choices[].delta.content` (or `choices[].text`); Anthropic
    events carry `content_block_delta.delta.{text,thinking,partial_json}`.
    """
    if not isinstance(value, dict):
        return False
    if value.get("type") == "content_block_delta":
        delta = value.get("delta")
        if not isinstance(delta, dict):
            return False
        return any(
            isinstance(delta.get(name), str) and bool(delta[name])
            for name in ("text", "thinking", "partial_json")
        )
    choices = value.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if (
            isinstance(delta, dict)
            and isinstance(delta.get("content"), str)
            and delta["content"]
        ):
            return True
        if isinstance(choice.get("text"), str) and choice["text"]:
            return True
    return False


def stream_done(value: object) -> bool:
    """The final Anthropic event (`message_stop`); `[DONE]` is handled separately."""
    return isinstance(value, dict) and value.get("type") == "message_stop"


def body_for(messages: bool, model: str, stream: bool) -> dict:
    """The request body for one scenario; Anthropic bodies need `max_tokens`."""
    if messages:
        body = {
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "bench"}],
        }
    else:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "bench"}],
            "max_tokens": 16,
            "temperature": 0,
        }
    if stream:
        body["stream"] = True
    return body


def headers_for(messages: bool, stream: bool) -> dict[str, str]:
    headers = {"content-type": "application/json"}
    if messages:
        headers["anthropic-version"] = ANTHROPIC_VERSION
        headers["anthropic-beta"] = ANTHROPIC_BETA
    if stream:
        headers["accept"] = "text/event-stream"
    return headers


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Scenario:
    name: str
    base_url: str
    path: str
    model: str
    messages: bool
    reference: str | None


@dataclass
class Result:
    nonstream: dict = field(default_factory=dict)
    stream: dict = field(default_factory=dict)
    overhead: dict = field(default_factory=dict)


def scenarios(mock_url: str, gateway_url: str) -> list[Scenario]:
    return [
        Scenario("chat-direct", mock_url, "/v1/chat/completions", "mock", False, None),
        Scenario(
            "chat-gateway",
            gateway_url,
            "/v1/chat/completions",
            "mock",
            False,
            "chat-direct",
        ),
        Scenario(
            "chat-renamed",
            gateway_url,
            "/v1/chat/completions",
            "chat-renamed",
            False,
            "chat-direct",
        ),
        Scenario("messages-direct", mock_url, "/v1/messages", "mock", True, None),
        Scenario(
            "messages-passthrough",
            gateway_url,
            "/v1/messages",
            "messages-passthrough",
            True,
            "messages-direct",
        ),
        Scenario(
            "messages-translate",
            gateway_url,
            "/v1/messages",
            "messages-translate",
            True,
            "chat-direct",
        ),
    ]


# --------------------------------------------------------------------------- #
# Streaming load client
# --------------------------------------------------------------------------- #


def _one_stream(
    host: str,
    port: int,
    path: str,
    body: bytes,
    headers: dict[str, str],
    samples: list[tuple[float, float]],
    errors: list[int],
    lock: threading.Lock,
    deadline: float,
    timeout: float,
) -> None:
    connection: http.client.HTTPConnection | None = None
    while time.monotonic() < deadline:
        try:
            if connection is None:
                connection = http.client.HTTPConnection(host, port, timeout=timeout)
            started = time.perf_counter()
            connection.request("POST", path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"status {response.status}")
            content_type = response.getheader("content-type") or ""
            if not content_type.startswith("text/event-stream"):
                raise RuntimeError(f"content-type {content_type!r}")
            ttft = total = None
            while True:
                line = response.readline()
                if not line:
                    break
                if not line.startswith(b"data: "):
                    continue
                data = line[6:].strip()
                if data == b"[DONE]":
                    total = time.perf_counter() - started
                    continue
                try:
                    value = json.loads(data)
                except json.JSONDecodeError as err:
                    raise RuntimeError("invalid SSE JSON") from err
                if ttft is None and first_content(value):
                    ttft = time.perf_counter() - started
                if total is None and stream_done(value):
                    total = time.perf_counter() - started
            if total is None:
                raise RuntimeError("stream ended without message_stop or [DONE]")
            with lock:
                samples.append((ttft if ttft is not None else total, total))
            if response.will_close:
                connection.close()
                connection = None
        except Exception:  # noqa: BLE001 - a load client counts, never raises
            with lock:
                errors[0] += 1
            if connection is not None:
                try:
                    connection.close()
                except OSError:
                    pass
                connection = None


def stream_load(
    scenario: Scenario,
    *,
    concurrency: int,
    duration: float,
    timeout: float,
) -> dict:
    body = json.dumps(body_for(scenario.messages, scenario.model, True)).encode()
    headers = headers_for(scenario.messages, True)
    parsed = urllib.parse.urlsplit(scenario.base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    samples: list[tuple[float, float]] = []
    errors = [0]
    lock = threading.Lock()
    deadline = time.monotonic() + duration
    threads = [
        threading.Thread(
            target=_one_stream,
            args=(
                host,
                port,
                scenario.path,
                body,
                headers,
                samples,
                errors,
                lock,
                deadline,
                timeout,
            ),
            daemon=True,
        )
        for _ in range(concurrency)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=duration + timeout)
    with lock:
        collected = list(samples)
        failed = errors[0]
    ttft = [sample[0] * 1000 for sample in collected]
    total = [sample[1] * 1000 for sample in collected]
    considered = len(collected) + failed
    return {
        "streams": len(collected),
        "errors": failed,
        "error_rate": round(failed / considered, 6) if considered else 0.0,
        "ttft_p50_ms": percentile(ttft, 0.50),
        "ttft_p99_ms": percentile(ttft, 0.99),
        "total_p50_ms": percentile(total, 0.50),
        "total_p99_ms": percentile(total, 0.99),
    }


# --------------------------------------------------------------------------- #
# Benchmark
# --------------------------------------------------------------------------- #


class MessagesOverhead:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.out_dir = Path(args.out_dir).resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "logs").mkdir(exist_ok=True)
        (self.out_dir / "raw").mkdir(exist_ok=True)
        self.base_env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("LUMEWARP_", "OTEL_"))
        }
        self.cs_gateway = os.environ.get("BENCH_CPUSET_GATEWAY")
        self.cs_upstream = os.environ.get("BENCH_CPUSET_UPSTREAM")
        self.cs_load = os.environ.get("BENCH_CPUSET_LOAD")
        self.oha = self._find_oha()
        self.mock_port = args.mock_port or free_port()
        self.gateway_port = args.gateway_port or free_port()
        self.admin_port = free_port()
        self.mock_proc: subprocess.Popen | None = None
        self.gateway_proc: subprocess.Popen | None = None
        self.mock_url = f"http://127.0.0.1:{self.mock_port}"
        self.gateway_url = f"http://127.0.0.1:{self.gateway_port}"

    def _find_oha(self) -> Path:
        explicit = os.environ.get("OHA_BIN")
        if explicit:
            return Path(explicit)
        found = shutil.which("oha")
        if found:
            return Path(found)
        raise RuntimeError(
            "oha is not on PATH; install oha 1.16 or set OHA_BIN "
            "(bench/scripts/run.sh fetches it for its own runs)"
        )

    def _spawn(
        self, argv: list[str], log_path: Path, cpuset: str | None
    ) -> subprocess.Popen:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = log_path.open("ab")
        try:
            return subprocess.Popen(
                pinned_argv(cpuset, argv),
                cwd=ROOT,
                env=self.base_env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            handle.close()

    @staticmethod
    def _stop(proc: subprocess.Popen | None, name: str) -> None:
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
            log(f"warning: {name} did not stop")

    def start_mock(self) -> None:
        if not MOCK_BIN.is_file():
            raise RuntimeError(f"mock binary not found: {MOCK_BIN}")
        argv = [
            str(MOCK_BIN),
            "--listen",
            f"127.0.0.1:{self.mock_port}",
            "--latency-ms",
            str(self.args.mock_latency_ms),
            "--stream-chunks",
            "20",
            "--chunk-interval-ms",
            "10",
        ]
        self.mock_proc = self._spawn(
            argv, self.out_dir / "logs/mock.log", self.cs_upstream
        )
        wait_until(
            lambda: self._http_ok(f"{self.mock_url}/health"),
            15,
            "mock upstream health",
            interval=0.1,
        )

    def start_gateway(self) -> None:
        if not GATEWAY_BIN.is_file():
            raise RuntimeError(
                f"gateway binary not found: {GATEWAY_BIN}; build it with "
                "`cargo build --release -p lumewarp-gateway`"
            )
        text = CONFIG.read_text(encoding="utf-8")
        templated = template_standalone_config(
            text,
            mock_port=self.mock_port,
            gateway_port=self.gateway_port,
            admin_port=self.admin_port,
        )
        config_path = self.out_dir / "messages-config.yaml"
        config_path.write_text(templated, encoding="utf-8")
        self.gateway_proc = self._spawn(
            [str(GATEWAY_BIN), "--config", str(config_path)],
            self.out_dir / "logs/gateway.log",
            self.cs_gateway,
        )
        wait_until(
            lambda: self._http_ok(f"http://127.0.0.1:{self.admin_port}/healthz"),
            30,
            "gateway /healthz",
            interval=0.1,
        )

    def _http_ok(self, url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status == 200
        except OSError:
            return False

    def warmup(self, scenario: Scenario) -> None:
        """Prove the path works before timing it (and that the config is applied)."""
        body = json.dumps(body_for(scenario.messages, scenario.model, False)).encode()
        request = urllib.request.Request(
            scenario.base_url + scenario.path,
            data=body,
            headers=headers_for(scenario.messages, False),
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                status = response.status
                payload = response.read()
        except OSError as err:
            raise RuntimeError(f"{scenario.name}: warmup failed: {err}") from err
        if status != 200:
            raise RuntimeError(
                f"{scenario.name}: warmup answered {status}: {payload[:400]!r}"
            )
        json.loads(payload)

        stream_body = json.dumps(
            body_for(scenario.messages, scenario.model, True)
        ).encode()
        stream_request = urllib.request.Request(
            scenario.base_url + scenario.path,
            data=stream_body,
            headers=headers_for(scenario.messages, True),
            method="POST",
        )
        try:
            with urllib.request.urlopen(stream_request, timeout=20) as response:
                stream_status = response.status
                content_type = response.headers.get("content-type") or ""
                stream_payload = response.read()
        except OSError as err:
            raise RuntimeError(f"{scenario.name}: stream warmup failed: {err}") from err
        if stream_status != 200 or not content_type.startswith("text/event-stream"):
            raise RuntimeError(
                f"{scenario.name}: stream warmup answered {stream_status} {content_type!r}"
            )
        if b"message_stop" not in stream_payload and b"[DONE]" not in stream_payload:
            raise RuntimeError(
                f"{scenario.name}: stream warmup ended without a terminator"
            )

    def measure_nonstream(self, scenario: Scenario) -> dict:
        out_dir = self.out_dir / "raw" / scenario.name
        out_dir.mkdir(parents=True, exist_ok=True)
        runs = []
        for rep in range(self.args.repeat):
            if self.args.warmup_secs > 0:
                self._run_oha(
                    scenario,
                    self.args.warmup_secs,
                    out_dir / f"warmup.rep{rep + 1}.json",
                )
            out = out_dir / f"nonstream.rep{rep + 1}.json"
            log(f"  non-stream {scenario.name} @ {self.args.rate} rps (rep {rep + 1})")
            self._run_oha(scenario, self.args.duration, out)
            summary = summarize_oha(json.loads(out.read_text(encoding="utf-8")))
            runs.append(
                {
                    "p50": summary["latency_ms"]["p50"],
                    "p99": summary["latency_ms"]["p99"],
                    "rps": summary["rps"],
                    "error_rate": summary["error_rate"],
                }
            )
        return {
            "runs": runs,
            "p50_ms": _median([run["p50"] for run in runs]),
            "p99_ms": _median([run["p99"] for run in runs]),
            "rps": _median([run["rps"] for run in runs]),
            "error_rate": _median([run["error_rate"] for run in runs]),
        }

    def _run_oha(self, scenario: Scenario, duration: int, out: Path) -> None:
        body = json.dumps(
            body_for(scenario.messages, scenario.model, False), separators=(",", ":")
        )
        connections = max(self.args.rate // 2, 64)
        argv = [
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
            str(connections),
            "-m",
            "POST",
            "-T",
            "application/json",
            "-d",
            body,
            "-t",
            "600s",
        ]
        for name, value in headers_for(scenario.messages, False).items():
            if name == "content-type":
                continue
            argv += ["-H", f"{name}: {value}"]
        argv.append(scenario.base_url + scenario.path)
        result = subprocess.run(
            pinned_argv(self.cs_load, argv),
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=duration + 180,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"{scenario.name}: oha failed ({result.returncode}): {result.stderr[-800:]}"
            )

    def measure_stream(self, scenario: Scenario) -> dict:
        runs = []
        for rep in range(self.args.repeat):
            if self.args.warmup_secs > 0:
                stream_load(
                    scenario,
                    concurrency=max(1, min(self.args.stream_concurrency, 8)),
                    duration=min(1.0, float(self.args.warmup_secs)),
                    timeout=self.args.stream_timeout,
                )
            log(
                f"  stream {scenario.name} @ concurrency {self.args.stream_concurrency} "
                f"(rep {rep + 1})"
            )
            runs.append(
                stream_load(
                    scenario,
                    concurrency=self.args.stream_concurrency,
                    duration=self.args.duration,
                    timeout=self.args.stream_timeout,
                )
            )
        return {
            "runs": runs,
            "ttft_p50_ms": _median([run["ttft_p50_ms"] for run in runs]),
            "ttft_p99_ms": _median([run["ttft_p99_ms"] for run in runs]),
            "total_p50_ms": _median([run["total_p50_ms"] for run in runs]),
            "total_p99_ms": _median([run["total_p99_ms"] for run in runs]),
            "streams": sum(run["streams"] for run in runs),
            "error_rate": _median([run["error_rate"] for run in runs]),
        }

    def run(self) -> tuple[dict[str, Result], list[dict]]:
        try:
            self.start_mock()
            self.start_gateway()
            all_scenarios = scenarios(self.mock_url, self.gateway_url)
            for scenario in all_scenarios:
                self.warmup(scenario)
            results: dict[str, Result] = {}
            for scenario in all_scenarios:
                log(f"measuring {scenario.name}")
                results[scenario.name] = Result(
                    nonstream=self.measure_nonstream(scenario),
                    stream=self.measure_stream(scenario),
                )
            for scenario in all_scenarios:
                result = results[scenario.name]
                if scenario.reference is None:
                    result.overhead = {
                        "reference": None,
                        "nonstream": {"p50": 0.0, "p99": 0.0},
                        "stream_ttft": {"p50": 0.0, "p99": 0.0},
                        "stream_total": {"p50": 0.0, "p99": 0.0},
                    }
                    continue
                reference = results[scenario.reference]
                result.overhead = {
                    "reference": scenario.reference,
                    "nonstream": _overhead(
                        result.nonstream["p50_ms"],
                        result.nonstream["p99_ms"],
                        reference.nonstream["p50_ms"],
                        reference.nonstream["p99_ms"],
                    ),
                    "stream_ttft": _overhead(
                        result.stream["ttft_p50_ms"],
                        result.stream["ttft_p99_ms"],
                        reference.stream["ttft_p50_ms"],
                        reference.stream["ttft_p99_ms"],
                    ),
                    "stream_total": _overhead(
                        result.stream["total_p50_ms"],
                        result.stream["total_p99_ms"],
                        reference.stream["total_p50_ms"],
                        reference.stream["total_p99_ms"],
                    ),
                }
            return results, [
                {
                    "name": scenario.name,
                    "path": scenario.path,
                    "model": scenario.model,
                    "messages": scenario.messages,
                    "reference": scenario.reference,
                }
                for scenario in all_scenarios
            ]
        finally:
            self._stop(self.gateway_proc, "gateway")
            self._stop(self.mock_proc, "mock")

    # output ----------------------------------------------------------------

    def render(self, results: dict[str, Result], targets: list[dict]) -> str:
        meta = {target["name"]: target for target in targets}

        def number(value, digits=2):
            return "-" if value is None else f"{value:.{digits}f}"

        def overhead(result: Result, section: str, key: str):
            return (result.overhead.get(section) or {}).get(key)

        lines = [
            "# Anthropic Messages overhead",
            "",
            (
                f"oha {self.args.rate} RPS x {self.args.duration} s non-stream and "
                f"{self.args.stream_concurrency} concurrent SSE clients x "
                f"{self.args.duration} s ({self.args.repeat} repetition(s), "
                f"{self.args.warmup_secs} s warmup). Same mock, gateway and CPU sets "
                "for every row."
            ),
            "",
            "## Non-stream (end-to-end latency)",
            "",
            "| scenario | path | model | p50 ms | p99 ms | ovh p50 | ovh p99 | rps | err % |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for name, result in results.items():
            nonstream = result.nonstream
            lines.append(
                f"| {name} | {meta[name]['path']} | {meta[name]['model']} | "
                f"{number(nonstream.get('p50_ms'))} | {number(nonstream.get('p99_ms'))} | "
                f"{number(overhead(result, 'nonstream', 'p50'))} | "
                f"{number(overhead(result, 'nonstream', 'p99'))} | "
                f"{number(nonstream.get('rps'), 0)} | "
                f"{number((nonstream.get('error_rate') or 0) * 100)} |"
            )
        lines += [
            "",
            "## Stream (TTFT = first content delta, total = message_stop / [DONE])",
            "",
            (
                "| scenario | ttft p50 | ttft p99 | total p50 | total p99 | ovh ttft p50 | "
                "ovh ttft p99 | ovh total p50 | ovh total p99 | streams | err % |"
            ),
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for name, result in results.items():
            stream = result.stream
            lines.append(
                f"| {name} | {number(stream.get('ttft_p50_ms'))} | "
                f"{number(stream.get('ttft_p99_ms'))} | {number(stream.get('total_p50_ms'))} | "
                f"{number(stream.get('total_p99_ms'))} | "
                f"{number(overhead(result, 'stream_ttft', 'p50'))} | "
                f"{number(overhead(result, 'stream_ttft', 'p99'))} | "
                f"{number(overhead(result, 'stream_total', 'p50'))} | "
                f"{number(overhead(result, 'stream_total', 'p99'))} | "
                f"{stream.get('streams')} | {number((stream.get('error_rate') or 0) * 100)} |"
            )
        lines += [
            "",
            "Overhead is the difference of the two medians against the row's reference:",
            "`chat-gateway` and `chat-renamed` against `chat-direct`, `messages-passthrough`",
            "against `messages-direct`, and `messages-translate` against `chat-direct` (the",
            "upstream call it translates to). `chat-renamed` is the chat path with the same",
            "response rewrite a called name different from the upstream model triggers, so",
            "`messages-translate - chat-renamed` isolates the translation itself.",
        ]
        return "\n".join(lines) + "\n"

    def write_outputs(
        self, results: dict[str, Result], targets: list[dict]
    ) -> tuple[Path, Path]:
        document = {
            "run_id": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
            "rate": self.args.rate,
            "duration_secs": self.args.duration,
            "repetitions": self.args.repeat,
            "warmup_secs": self.args.warmup_secs,
            "stream_concurrency": self.args.stream_concurrency,
            "mock_latency_ms": self.args.mock_latency_ms,
            "targets": targets,
            "results": {
                name: {
                    "nonstream": result.nonstream,
                    "stream": result.stream,
                    "overhead": result.overhead,
                }
                for name, result in results.items()
            },
        }
        json_path = self.out_dir / "messages_overhead.json"
        md_path = self.out_dir / "messages_overhead.md"
        json_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(self.render(results, targets), encoding="utf-8")
        return json_path, md_path


def _median(values: list[float | None]) -> float | None:
    present = [float(value) for value in values if value is not None]
    return round(statistics.median(present), 3) if present else None


def _overhead(
    p50: float | None,
    p99: float | None,
    reference_p50: float | None,
    reference_p99: float | None,
) -> dict:
    return {
        "p50": round(p50 - reference_p50, 3)
        if p50 is not None and reference_p50 is not None
        else None,
        "p99": round(p99 - reference_p99, 3)
        if p99 is not None and reference_p99 is not None
        else None,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--rate", type=int, default=500, help="non-stream offered RPS")
    parser.add_argument(
        "--duration", type=int, default=15, help="seconds per measured run"
    )
    parser.add_argument(
        "--repeat", type=int, default=1, help="repetitions per scenario"
    )
    parser.add_argument(
        "--warmup-secs", type=int, default=3, help="discarded warmup per run"
    )
    parser.add_argument("--stream-concurrency", type=int, default=50)
    parser.add_argument("--stream-timeout", type=float, default=30.0)
    parser.add_argument("--mock-latency-ms", type=int, default=50)
    parser.add_argument("--mock-port", type=int, default=None)
    parser.add_argument("--gateway-port", type=int, default=None)
    parser.add_argument("--out-dir", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if (
        args.rate <= 0
        or args.duration <= 0
        or args.repeat <= 0
        or args.stream_concurrency <= 0
    ):
        print(
            "messages_overhead: --rate/--duration/--repeat/--stream-concurrency must be positive",
            file=sys.stderr,
        )
        return 2
    if args.out_dir is None:
        args.out_dir = str(
            BENCH_DIR
            / "results"
            / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            / "messages"
        )
    try:
        bench = MessagesOverhead(args)
        results, targets = bench.run()
    except (RuntimeError, OSError) as err:
        print(f"messages_overhead: ERROR: {err}", file=sys.stderr)
        return 2
    json_path, md_path = bench.write_outputs(results, targets)
    print(bench.render(results, targets))
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    bad = [
        name
        for name, result in results.items()
        if (result.nonstream.get("error_rate") or 0) > 0.01
        or (result.stream.get("error_rate") or 0) > 0.01
    ]
    if bad:
        print(
            "messages_overhead: ERROR: more than 1% errors in: " + ", ".join(bad),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
