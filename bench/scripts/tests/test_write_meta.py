#!/usr/bin/env python3
"""Tests for bench/scripts/write_meta.py (stdlib unittest).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WRITE_META = Path(__file__).resolve().parents[1] / "write_meta.py"


def run_write_meta(
    run_dir: Path,
    *,
    profile: str = "quick",
    cpuset_gateway: str = "0-3",
    mock_latency_ms: int = 50,
    extra: list[str] | None = None,
    lumewarp_bin: bool = True,
) -> dict:
    args = [
        sys.executable,
        "-I",
        str(WRITE_META),
        "--run-dir",
        str(run_dir),
        "--run-id",
        "selftest",
        "--profile",
        profile,
        "--cpuset-mode",
        "on",
        "--cpuset-gateway",
        cpuset_gateway,
        "--cpuset-upstream",
        "4-5",
        "--cpuset-load",
        "7-21",
        "--cpuset-db",
        "6",
        "--auth",
        "off",
        "--started-at",
        "2026-01-01T00:00:00Z",
        "--repo-root",
        str(run_dir),
        "--mock-port",
        "9000",
        "--lumewarp-port",
        "4000",
        "--litellm-port",
        "4001",
        "--mock-latency-ms",
        str(mock_latency_ms),
        "--mock-stream-chunks",
        "20",
        "--mock-chunk-interval-ms",
        "10",
        "--litellm-version",
        "1.111.0",
        "--litellm-mode",
        "quickstart",
        "--litellm-image",
        "docker.litellm.ai/berriai/litellm:v1.111.0",
        "--litellm-image-digest",
        "docker.litellm.ai/berriai/litellm@sha256:" + "a" * 64,
        "--litellm-cpuset",
        "0-3",
        "--lumewarp-mode",
        "control-plane",
        "--lumewarp-cpuset",
        "0-3",
        "--litellm-workers",
        "4",
        "--duration-secs",
        "15",
        "--warmup-secs",
        "0",
        "--repeat",
        "1",
        "--rates",
        "1000",
        "--stream-concurrencies",
        "100",
        "--connections",
        "1000:500",
        "--request-body",
        '{"model":"mock","messages":[]}',
        "--mock-bin",
        str(run_dir / "mock"),
        "--sse-bench-bin",
        str(run_dir / "sse-bench"),
    ]
    if lumewarp_bin:
        args.extend(["--lumewarp-bin", str(run_dir / "lumewarp")])
    if extra:
        args.extend(extra)
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise AssertionError(f"write_meta failed: {result.stderr}")
    return json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))


class WriteMetaTest(unittest.TestCase):
    def test_schema_machine_fields_and_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-") as tmp:
            run_dir = Path(tmp)
            meta = run_write_meta(run_dir)

            self.assertEqual(meta["schema_version"], 3)
            machine = meta["machine"]
            self.assertIsInstance(machine["cpu_model"], str)
            self.assertIsInstance(machine["nproc"], int)
            self.assertIn("kernel", machine)
            self.assertIn("kernel_major_minor", machine)
            self.assertIn("governor", machine)
            self.assertIn("somaxconn", machine)
            self.assertIn("nofile", machine)
            self.assertIsInstance(machine["nofile"]["soft"], int)
            self.assertIsInstance(machine["nofile"]["hard"], int)
            self.assertIn("ip_local_port_range", machine)
            port_range = machine["ip_local_port_range"]
            self.assertIsInstance(port_range["min"], int)
            self.assertIsInstance(port_range["max"], int)
            self.assertLess(port_range["min"], port_range["max"])
            self.assertEqual(machine["cpusets"]["mode"], "on")
            self.assertEqual(machine["cpusets"]["gateway"], "0-3")
            config = meta["config"]
            self.assertEqual(config["litellm_mode"], "quickstart")
            self.assertEqual(config["lumewarp_mode"], "control-plane")
            self.assertEqual(config["litellm_cpuset"], "0-3")
            self.assertEqual(config["lumewarp_cpuset"], "0-3")
            self.assertEqual(meta["versions"]["litellm"], "1.111.0")
            self.assertEqual(
                meta["versions"]["litellm_image"],
                "docker.litellm.ai/berriai/litellm:v1.111.0",
            )
            self.assertTrue(
                meta["versions"]["litellm_image_digest"].endswith("a" * 64)
            )
            fingerprint = machine["machine_fingerprint"]
            self.assertRegex(fingerprint, r"^[0-9a-f]{12}$")

            # Same inputs -> same fingerprint; a different cpuset changes it.
            same = run_write_meta(run_dir)
            self.assertEqual(same["machine"]["machine_fingerprint"], fingerprint)
            other = run_write_meta(run_dir, cpuset_gateway="0-3,8")
            self.assertNotEqual(other["machine"]["machine_fingerprint"], fingerprint)

    def test_host_runtime_is_default(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-host-") as tmp:
            run_dir = Path(tmp)
            meta = run_write_meta(run_dir)
            self.assertEqual(meta["config"]["runtime"], "host")
            self.assertEqual(
                sorted(meta["binaries"]), ["lumewarp", "mock_upstream", "sse_bench"]
            )
            for key in (
                "lumewarp_gateway_image",
                "lumewarp_gateway_image_digest",
                "lumewarp_cp_image",
                "lumewarp_cp_image_digest",
            ):
                self.assertNotIn(key, meta["config"])
                self.assertNotIn(key, meta["versions"])

    def test_host_runtime_requires_lumewarp_bin(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-nobin-") as tmp:
            with self.assertRaises(AssertionError) as ctx:
                run_write_meta(Path(tmp), lumewarp_bin=False)
            self.assertIn("--lumewarp-bin", str(ctx.exception))

    def test_container_runtime_images_and_no_lumewarp_binary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-container-") as tmp:
            run_dir = Path(tmp)
            host = run_write_meta(run_dir)
            meta = run_write_meta(
                run_dir,
                lumewarp_bin=False,
                extra=[
                    "--runtime",
                    "container",
                    "--lumewarp-gateway-image",
                    "lumewarp-gateway:bench",
                    "--lumewarp-gateway-image-digest",
                    "sha256:" + "b" * 64,
                    "--lumewarp-cp-image",
                    "lumewarp-control-plane:bench",
                    "--lumewarp-cp-image-digest",
                    "sha256:" + "c" * 64,
                ],
            )
            self.assertEqual(meta["schema_version"], 3)
            expected = {
                "lumewarp_gateway_image": "lumewarp-gateway:bench",
                "lumewarp_gateway_image_digest": "sha256:" + "b" * 64,
                "lumewarp_cp_image": "lumewarp-control-plane:bench",
                "lumewarp_cp_image_digest": "sha256:" + "c" * 64,
            }
            self.assertEqual(meta["config"]["runtime"], "container")
            for key, value in expected.items():
                self.assertEqual(meta["config"][key], value)
                self.assertEqual(meta["versions"][key], value)
            self.assertNotIn("lumewarp", meta["binaries"])
            self.assertIn("mock_upstream", meta["binaries"])
            self.assertIn("sse_bench", meta["binaries"])
            # The runtime is not part of the machine fingerprint.
            self.assertEqual(
                meta["machine"]["machine_fingerprint"],
                host["machine"]["machine_fingerprint"],
            )

    def test_p50_and_soak_profile_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-profile-") as tmp:
            run_dir = Path(tmp)
            p50 = run_write_meta(
                run_dir,
                profile="p50",
                extra=[
                    "--p50-rate",
                    "100",
                    "--p50-duration-secs",
                    "600",
                    "--p50-latencies",
                    "0 50",
                    "--p50-repetitions",
                    "3",
                ],
            )
            self.assertEqual(
                p50["config"]["p50"],
                {"rate": 100, "duration_secs": 600, "repetitions": 3, "latencies": [0, 50]},
            )

            soak = run_write_meta(
                run_dir,
                profile="soak",
                extra=[
                    "--soak-rate",
                    "1000",
                    "--soak-duration-secs",
                    "3600",
                    "--soak-max-slope-mb-h",
                    "5",
                ],
            )
            self.assertEqual(
                soak["config"]["soak"],
                {"rate": 1000, "duration_secs": 3600, "max_slope_mb_h": 5.0},
            )

    def test_sse50k_profile_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-sse50k-") as tmp:
            run_dir = Path(tmp)
            meta = run_write_meta(
                run_dir,
                profile="sse50k",
                extra=[
                    "--sse50k-concurrency",
                    "10000",
                    "--sse50k-ramp-secs",
                    "20",
                    "--sse50k-hold-secs",
                    "30",
                    "--sse50k-stream-ms",
                    "50000",
                    "--sse50k-probe-rps",
                    "10",
                    "--sse50k-source-ips",
                    "127.0.0.2 127.0.0.3",
                ],
            )
            self.assertEqual(
                meta["config"]["sse50k"],
                {
                    "concurrency": 10000,
                    "ramp_secs": 20,
                    "hold_secs": 30,
                    "stream_ms": 50000,
                    "probe_rps": 10,
                    "source_ips": ["127.0.0.2", "127.0.0.3"],
                },
            )


if __name__ == "__main__":
    unittest.main()
