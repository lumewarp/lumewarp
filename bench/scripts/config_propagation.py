#!/usr/bin/env python3
"""Config propagation benchmark: API write -> publish -> gateway apply.

For each fixture (`small`, `10k` = one auth key plus 10,000 bulk keys) this
starts a throwaway control plane and a CP-mode gateway through
`cp_harness.py`, performs `--runs` cheap mutations (a model price toggle, which
always changes the compiled snapshot), and measures:

    total_ms            t0 (before the API write) -> gateway metric changed
    write_to_publish_ms t0 -> the new version row's `created_at` (published)
    publish_to_apply_ms published -> `lumewarp_config_version` advanced

The gateway admin `/metrics` is polled every 5 ms in its own thread from t0, so
the total does not depend on control-plane polling. The publish time comes from
the version row after the apply (one `GET /config/versions`), not from a 5 ms
control-plane poll. Percentiles are nearest-rank: with 20-50 runs p99 is the
largest sample, so `--runs 100` is the default for a meaningful p99.

Output: `propagation.json` and `propagation.md` in --out-dir. With --strict the
process exits 2 when a fixture's total p99 is >= 2000 ms; without it, the gate
is only recorded. Stdlib only; the mock is started by this script unless
--mock-url is given.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cp_harness import (  # noqa: E402
    AdminSession,
    free_port,
    http_text,
    parse_prometheus_value,
    percentiles,
    pinned_argv,
    wait_until,
)

BENCH_DIR = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
HARNESS = Path(__file__).resolve().parent / "cp_harness.py"
MOCK_BIN = Path(os.environ.get("MOCK_BIN", BENCH_DIR / "mock-upstream/target/release/mock-upstream"))
PRICE_BASE = 1_000_000_000
GATE_MS = 2000.0
FIXTURES = {"small": 0, "10k": 10_000}


def gateway_version(admin_url: str) -> int | None:
    try:
        text = http_text(f"{admin_url}/metrics", timeout=3)
    except (OSError, RuntimeError):
        return None
    value = parse_prometheus_value(text, "lumewarp_config_version")
    return int(value) if value is not None else None


def latest_version(session: AdminSession, zone: str) -> dict | None:
    page = session.get("/config/versions", params={"limit": 1, "zone": zone})
    items = page.get("items") or []
    return items[0] if items else None


def wait_version(
    predicate,
    timeout: float,
    what: str,
    interval: float = 0.02,
):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise RuntimeError(f"timed out after {timeout:g}s waiting for {what}")


class GatewayWatch:
    """Poll the gateway config version in its own 5 ms thread from t0.

    Keeping the gateway poll out of the control-plane request loop makes the
    measured total independent of how often the CP's version list is read; the
    publish time is recovered afterwards from the version row's `created_at`.
    """

    def __init__(self, admin_url: str, previous: int, timeout: float):
        self.admin_url = admin_url
        self.previous = previous
        self.timeout = timeout
        self.t_change: float | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="gateway-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            current = gateway_version(self.admin_url)
            if current is not None and current > self.previous:
                self.t_change = time.perf_counter()
                return
            self._stop.wait(0.005)

    def wait(self, what: str) -> float:
        self._thread.join(self.timeout)
        self._stop.set()
        if self.t_change is None:
            raise RuntimeError(f"timed out after {self.timeout:g}s waiting for {what}")
        return self.t_change

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)


def _iso_epoch(value: object) -> float | None:
    """Epoch seconds of an ISO-8601 API timestamp (naive means UTC)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


class Propagation:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.out_dir = Path(args.out_dir).resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.cleanup: list = []
        self.mock_proc: subprocess.Popen | None = None
        self.mock_port = args.mock_port
        self.mock_url = args.mock_url

    # lifecycle -------------------------------------------------------------

    def start_mock(self) -> None:
        if self.mock_url:
            return
        if not MOCK_BIN.is_file():
            raise RuntimeError(f"mock binary not found: {MOCK_BIN} (build it with cargo build --release)")
        self.mock_port = self.mock_port or free_port()
        argv = [
            str(MOCK_BIN),
            "--listen",
            f"127.0.0.1:{self.mock_port}",
            "--latency-ms",
            "5",
            "--stream-chunks",
            "4",
            "--chunk-interval-ms",
            "2",
        ]
        log = (self.out_dir / "mock.log").open("ab")
        try:
            self.mock_proc = subprocess.Popen(
                pinned_argv(os.environ.get("BENCH_CPUSET_UPSTREAM"), argv),
                cwd=ROOT,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            log.close()
        self.cleanup.append(self.stop_mock)
        wait_until(
            lambda: self._http_ok(f"http://127.0.0.1:{self.mock_port}/health"),
            15,
            "mock upstream health",
            interval=0.1,
        )
        self.mock_url = f"http://127.0.0.1:{self.mock_port}/v1"

    def stop_mock(self) -> None:
        proc = self.mock_proc
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.mock_proc = None

    def _http_ok(self, url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                return response.status == 200
        except (urllib.error.URLError, OSError):
            return False

    def up_harness(self, fixture: str, keys: int) -> dict:
        state = self.out_dir / f"harness-{fixture}"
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
        for flag, env_name in (
            ("--cpuset-gateway", "BENCH_CPUSET_GATEWAY"),
            ("--cpuset-db", "BENCH_CPUSET_DB"),
            ("--cpuset-cp", "BENCH_CPUSET_CP"),
        ):
            value = os.environ.get(env_name)
            if value:
                argv += [flag, value]
        log = self.out_dir / f"harness-{fixture}.log"
        result = subprocess.run(
            argv, cwd=ROOT, capture_output=True, text=True, timeout=900
        )
        log.write_text(result.stdout + result.stderr, encoding="utf-8")
        if result.returncode != 0:
            raise RuntimeError(
                f"cp_harness up for {fixture} failed ({result.returncode}); see {log}\n"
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

    def run_fixture(self, fixture: str, keys: int) -> dict:
        data = self.up_harness(fixture, keys)
        try:
            return self.measure(fixture, keys, data)
        finally:
            state = self.out_dir / f"harness-{fixture}"
            self.down_harness(state)
            if self.cleanup:
                self.cleanup.pop()

    # measurement -----------------------------------------------------------

    def measure(self, fixture: str, keys: int, data: dict) -> dict:
        session = AdminSession.from_harness(data)
        zone = data["zone"]
        admin_url = data["admin_url"]
        model_id = (data.get("seeded") or {}).get("llm_model_id")
        if not model_id:
            raise RuntimeError(f"harness.json for {fixture} has no seeded llm_model_id")
        row = latest_version(session, zone)
        if row is None:
            raise RuntimeError("control plane has no config version")
        applied = gateway_version(admin_url)
        if applied != row["version"]:
            wait_version(
                lambda: gateway_version(admin_url) == row["version"],
                self.args.timeout,
                f"{fixture}: gateway to apply version {row['version']}",
            )
        prev = row["version"]
        rows: list[dict] = []
        for index in range(self.args.runs):
            price = PRICE_BASE + 1 + (index % 2)
            # Start the gateway observer before t0 so the total does not depend
            # on a control-plane request fitting into the same loop.
            watch = GatewayWatch(admin_url, prev, self.args.timeout)
            watch.start()
            t0 = time.perf_counter()
            t0_wall = time.time()
            try:
                session.patch(
                    f"/models/{model_id}",
                    {
                        "price_input_nano_usd_per_mtok": price,
                        "price_output_nano_usd_per_mtok": price * 2,
                    },
                )
                t_write = time.perf_counter()
                t_apply = watch.wait(f"{fixture} run {index + 1}: gateway to apply")
            finally:
                watch.close()
            total_ms = round((t_apply - t0) * 1000.0, 3)

            # One CP read after the apply gives the row's publish timestamp; no
            # 5 ms `/config/versions` polling competes with the compiler.
            publish_row = latest_version(session, zone)
            if publish_row is None or publish_row["version"] <= prev:
                raise RuntimeError(
                    f"{fixture} run {index + 1}: the gateway applied a version, "
                    "but the control plane has no newer version row"
                )
            published_epoch = _iso_epoch(publish_row.get("created_at"))
            if published_epoch is None:
                write_to_publish = None
                publish_to_apply = None
            else:
                write_to_publish = round(
                    max(0.0, min(total_ms, (published_epoch - t0_wall) * 1000.0)), 3
                )
                publish_to_apply = round(max(0.0, total_ms - write_to_publish), 3)
            timings = {
                "write_ms": round((t_write - t0) * 1000.0, 3),
                "write_to_publish_ms": write_to_publish,
                "publish_to_apply_ms": publish_to_apply,
                "total_ms": total_ms,
                "run": index + 1,
                "version": publish_row["version"],
                "price_input_nano_usd_per_mtok": price,
            }
            rows.append(timings)
            prev = publish_row["version"]
        return {
            "runs": self.args.runs,
            "keys": keys,
            "total_ms": percentiles([row["total_ms"] for row in rows]),
            "write_to_publish_ms": percentiles(
                [row["write_to_publish_ms"] for row in rows if row["write_to_publish_ms"] is not None]
            ),
            "publish_to_apply_ms": percentiles(
                [row["publish_to_apply_ms"] for row in rows if row["publish_to_apply_ms"] is not None]
            ),
            "write_ms": percentiles([row["write_ms"] for row in rows]),
            "cp_version": prev,
            "raw": rows,
        }

    # output ----------------------------------------------------------------

    def render(self, results: dict[str, dict]) -> str:
        lines = [
            "# Config propagation",
            "",
            f"`{self.args.runs}` sequential mutations per fixture; each is one model price PATCH,",
            "which always changes the compiled snapshot. The gateway `/metrics` is polled every",
            "5 ms in its own thread from t0; `write→publish` is the new version row's",
            "`created_at` (one control-plane read after apply), and `publish→apply` is the",
            "config stream plus ACK and snapshot apply. Percentiles are nearest-rank, so with",
            ">= 100 runs p99 is the 99th sample; fewer runs use the largest sample.",
            "",
            "| fixture | keys | runs | total p50 | total p90 | total p99 | total max | write→publish p50 | write→publish p99 | publish→apply p50 | publish→apply p99 | gate |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]

        def f(value):
            return "–" if value is None else f"{value:.1f}"

        for fixture in ("small", "10k"):
            row = results.get(fixture)
            if row is None:
                continue
            total = row["total_ms"]
            w2p = row["write_to_publish_ms"]
            p2a = row["publish_to_apply_ms"]
            gate = "pass" if (total["p99"] or 0) < GATE_MS else "FAIL"
            lines.append(
                f"| {fixture} | {row['keys']} | {row['runs']} | {f(total['p50'])} | "
                f"{f(total['p90'])} | {f(total['p99'])} | {f(total['max'])} | "
                f"{f(w2p['p50'])} | {f(w2p['p99'])} | {f(p2a['p50'])} | {f(p2a['p99'])} | {gate} |"
            )
        lines.append("")
        lines.append(f"Gate: total p99 < {GATE_MS:g} ms (exit 2 with --strict when it fails).")
        return "\n".join(lines) + "\n"

    def write_outputs(self, results: dict[str, dict]) -> tuple[Path, Path]:
        json_path = self.out_dir / "propagation.json"
        md_path = self.out_dir / "propagation.md"
        json_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        md_path.write_text(self.render(results), encoding="utf-8")
        return json_path, md_path

    def close(self) -> None:
        while self.cleanup:
            action = self.cleanup.pop()
            try:
                action()
            except Exception as err:  # noqa: BLE001 - best-effort cleanup
                print(f"propagation: cleanup warning: {err}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--runs",
        type=int,
        default=100,
        help="sequential mutations per fixture (nearest-rank p99; 100 for a real 99th sample)",
    )
    parser.add_argument(
        "--fixture",
        choices=("small", "10k", "both"),
        default="both",
        help="small (one key), 10k (one auth key + 10k bulk keys), or both",
    )
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--mock-url", default=None, help="use an existing mock instead of starting one")
    parser.add_argument("--mock-port", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=15.0, help="per-phase timeout in seconds")
    parser.add_argument(
        "--strict", action="store_true", help="exit 2 when a fixture's total p99 >= 2000 ms"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.runs < 1:
        print("config_propagation: ERROR: --runs must be >= 1", file=sys.stderr)
        return 2
    if args.out_dir is None:
        run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        args.out_dir = str(BENCH_DIR / "results" / run_id / "propagation")
    propagation = Propagation(args)

    def _stop(_signum, _frame):
        propagation.close()
        raise SystemExit(130)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        propagation.start_mock()
        fixtures = ["small", "10k"] if args.fixture == "both" else [args.fixture]
        results: dict[str, dict] = {}
        for fixture in fixtures:
            print(f"config_propagation: {fixture} ({FIXTURES[fixture]} bulk keys, {args.runs} runs)")
            results[fixture] = propagation.run_fixture(fixture, FIXTURES[fixture])
            total = results[fixture]["total_ms"]
            print(
                f"config_propagation: {fixture} total p50={total['p50']:.1f} ms "
                f"p90={total['p90']:.1f} ms p99={total['p99']:.1f} ms"
            )
        json_path, md_path = propagation.write_outputs(results)
        print(propagation.render(results))
        print(f"wrote {json_path}")
        print(f"wrote {md_path}")
        if args.strict:
            failed = [
                fixture
                for fixture, row in results.items()
                if (row["total_ms"]["p99"] or 0) >= GATE_MS
            ]
            if failed:
                print(
                    f"config_propagation: FAIL gate (p99 >= {GATE_MS:g} ms): {', '.join(failed)}",
                    file=sys.stderr,
                )
                return 2
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        print(f"config_propagation: ERROR: {err}", file=sys.stderr)
        return 1
    finally:
        propagation.close()


if __name__ == "__main__":
    sys.exit(main())
