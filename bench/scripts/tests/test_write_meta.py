#!/usr/bin/env python3
"""Tests for bench/scripts/write_meta.py (stdlib unittest).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WRITE_META = Path(__file__).resolve().parents[1] / "write_meta.py"
sys.path.insert(0, str(WRITE_META.parent))

import write_meta  # noqa: E402


def write_meta_args(
    run_dir: Path,
    *,
    profile: str = "quick",
    cpuset_gateway: str = "0-3",
    mock_latency_ms: int = 50,
    extra: list[str] | None = None,
    lumewarp_bin: bool = True,
) -> list[str]:
    args = [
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
    return args


def run_write_meta(
    run_dir: Path,
    *,
    profile: str = "quick",
    cpuset_gateway: str = "0-3",
    mock_latency_ms: int = 50,
    extra: list[str] | None = None,
    lumewarp_bin: bool = True,
    env_extra: dict[str, str] | None = None,
) -> dict:
    args = [
        sys.executable,
        "-I",
        str(WRITE_META),
        *write_meta_args(
            run_dir,
            profile=profile,
            cpuset_gateway=cpuset_gateway,
            mock_latency_ms=mock_latency_ms,
            extra=extra,
            lumewarp_bin=lumewarp_bin,
        ),
    ]
    env = {**os.environ, **env_extra} if env_extra else None
    result = subprocess.run(args, capture_output=True, text=True, timeout=30, env=env)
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
            self.assertIsInstance(machine["affinity_cpus"], int)
            self.assertIn("kernel", machine)
            self.assertIn("kernel_major_minor", machine)
            self.assertIn("governor", machine)
            self.assertIn("somaxconn", machine)
            self.assertIn("nofile", machine)
            self.assertIsInstance(machine["nofile"]["soft"], int)
            self.assertIsInstance(machine["nofile"]["hard"], int)
            self.assertIn("ip_local_port_range", machine)
            if sys.platform.startswith("linux"):
                port_range = machine["ip_local_port_range"]
                self.assertIsInstance(port_range, dict)
                self.assertIsInstance(port_range["min"], int)
                self.assertIsInstance(port_range["max"], int)
                self.assertLess(port_range["min"], port_range["max"])
            else:
                # No /proc outside Linux.
                self.assertIsNone(machine["ip_local_port_range"])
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

    def test_docker_runtime_accepted_and_recorded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-docker-") as tmp:
            run_dir = Path(tmp)
            meta = run_write_meta(
                run_dir,
                lumewarp_bin=False,
                extra=[
                    "--runtime",
                    "docker",
                    "--lumewarp-gateway-image",
                    "lumewarp-gateway:bench",
                    "--lumewarp-gateway-image-digest",
                    "sha256:" + "d" * 64,
                    "--lumewarp-cp-image",
                    "lumewarp-control-plane:bench",
                    "--lumewarp-cp-image-digest",
                    "sha256:" + "e" * 64,
                ],
            )
            self.assertEqual(meta["schema_version"], 3)
            self.assertEqual(meta["config"]["runtime"], "docker")
            self.assertEqual(
                meta["config"]["lumewarp_gateway_image"], "lumewarp-gateway:bench"
            )
            self.assertEqual(
                meta["config"]["lumewarp_cp_image_digest"], "sha256:" + "e" * 64
            )
            self.assertEqual(
                meta["versions"]["lumewarp_gateway_image"], "lumewarp-gateway:bench"
            )
            self.assertEqual(
                meta["versions"]["lumewarp_cp_image_digest"], "sha256:" + "e" * 64
            )
            self.assertNotIn("lumewarp", meta["binaries"])
            self.assertIn("mock_upstream", meta["binaries"])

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


class WriteMetaUnitTest(unittest.TestCase):
    @staticmethod
    def _expected_fingerprint(cores: int) -> str:
        payload = {
            "cpu_model": "Test CPU",
            "cores": cores,
            "mem_total_mb": 65536,
            "kernel": "6.1",
            "cpusets": {
                "mode": "on",
                "gateway": "0-3",
                "upstream": "4-5",
                "load": "7-21",
                "db": "6",
                "cp": None,
            },
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]

    def _run_main_mocked(
        self, run_dir: Path, *, host_cpus: int, affinity_cpus: int
    ) -> dict:
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("_cpu_model", "Test CPU"),
                ("_mem_total_mb", 65536),
                ("_kernel_major_minor", "6.1"),
                ("_os_name", "Test OS"),
                ("_governor", None),
                ("_nofile", {"soft": 1024, "hard": 4096}),
                ("_ip_local_port_range", {"min": 32768, "max": 60999}),
                ("_int_file", 4096),
                ("_git_info", {"sha": None, "describe": None, "dirty": False}),
                ("_binary_info", {"path": "test", "exists": False}),
                ("_run", ""),
            ):
                stack.enter_context(
                    mock.patch.object(write_meta, name, return_value=value)
                )
            stack.enter_context(
                mock.patch.object(write_meta, "_host_cpu_count", return_value=host_cpus)
            )
            stack.enter_context(
                mock.patch.object(write_meta, "_affinity_cpus", return_value=affinity_cpus)
            )
            stack.enter_context(
                mock.patch.object(write_meta.platform, "release", return_value="6.1.0-test")
            )
            with contextlib.redirect_stdout(io.StringIO()):
                rc = write_meta.main(write_meta_args(run_dir))
            self.assertEqual(rc, 0)
        return json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))

    def test_host_cpu_count_and_affinity_split_preserve_host_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-cpu-") as tmp:
            run_dir = Path(tmp)
            restricted = self._run_main_mocked(run_dir, host_cpus=16, affinity_cpus=4)
            self.assertEqual(restricted["machine"]["nproc"], 16)
            self.assertEqual(restricted["machine"]["affinity_cpus"], 4)
            self.assertEqual(
                restricted["machine"]["machine_fingerprint"],
                self._expected_fingerprint(16),
            )

            # On a host run host CPUs == affinity CPUs, and the fingerprint is
            # the same hash of the old payload (nproc as `cores`).
            host = self._run_main_mocked(run_dir, host_cpus=8, affinity_cpus=8)
            self.assertEqual(host["machine"]["nproc"], 8)
            self.assertEqual(host["machine"]["affinity_cpus"], 8)
            self.assertEqual(
                host["machine"]["machine_fingerprint"],
                self._expected_fingerprint(8),
            )

            # The affinity count is recorded but not part of the fingerprint.
            other_affinity = self._run_main_mocked(
                run_dir, host_cpus=16, affinity_cpus=2
            )
            self.assertEqual(other_affinity["machine"]["affinity_cpus"], 2)
            self.assertEqual(
                other_affinity["machine"]["machine_fingerprint"],
                self._expected_fingerprint(16),
            )

            # A different host CPU count does change the fingerprint.
            other_host = self._run_main_mocked(run_dir, host_cpus=32, affinity_cpus=4)
            self.assertNotEqual(
                other_host["machine"]["machine_fingerprint"],
                self._expected_fingerprint(16),
            )

    def test_affinity_falls_back_without_sched_getaffinity(self) -> None:
        expected = write_meta.os.cpu_count()
        with mock.patch.object(write_meta.os, "sched_getaffinity", None, create=True):
            self.assertEqual(write_meta._affinity_cpus(), expected)
        with mock.patch.object(
            write_meta.os, "sched_getaffinity", side_effect=OSError("eperm"), create=True
        ):
            self.assertEqual(write_meta._affinity_cpus(), expected)

    def test_affinity_prefers_sched_getaffinity(self) -> None:
        with mock.patch.object(
            write_meta.os, "sched_getaffinity", return_value={0, 1, 2}, create=True
        ):
            self.assertEqual(write_meta._affinity_cpus(), 3)

    def test_cpuinfo_processor_lines_count(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-cpuinfo-") as tmp:
            cpuinfo = Path(tmp) / "cpuinfo"
            cpuinfo.write_text(
                "processor\t: 0\nmodel name\t: Test CPU\n\n"
                "processor\t: 1\nmodel name\t: Test CPU\n",
                encoding="utf-8",
            )
            self.assertEqual(write_meta._cpuinfo_processors(str(cpuinfo)), 2)
            self.assertIsNone(
                write_meta._cpuinfo_processors(str(Path(tmp) / "missing"))
            )

    def test_host_cpu_count_falls_back_to_os_cpu_count(self) -> None:
        with mock.patch.object(
            write_meta, "_cpuinfo_processors", return_value=None
        ), mock.patch.object(write_meta.os, "cpu_count", return_value=7):
            self.assertEqual(write_meta._host_cpu_count(), 7)

    def test_git_info_from_env_skips_git(self) -> None:
        env = {
            "BENCH_GIT_SHA": "deadbeef",
            "BENCH_GIT_DESCRIBE": "v1.2.3-docker",
            "BENCH_GIT_DIRTY": "1",
        }
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            write_meta, "_run"
        ) as run:
            info = write_meta._git_info(Path("/nonexistent/repo"))
        run.assert_not_called()
        self.assertEqual(
            info, {"sha": "deadbeef", "describe": "v1.2.3-docker", "dirty": True}
        )

        with mock.patch.dict(
            os.environ, {**env, "BENCH_GIT_DIRTY": "0"}, clear=True
        ), mock.patch.object(write_meta, "_run") as run:
            info = write_meta._git_info(Path("/nonexistent/repo"))
        run.assert_not_called()
        self.assertFalse(info["dirty"])

    def test_git_info_from_partial_env_does_not_call_git(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"BENCH_GIT_SHA": "abc1234", "BENCH_GIT_DESCRIBE": "", "BENCH_GIT_DIRTY": ""},
            clear=True,
        ), mock.patch.object(write_meta, "_run") as run:
            info = write_meta._git_info(Path("."))
        run.assert_not_called()
        self.assertEqual(info, {"sha": "abc1234", "describe": None, "dirty": False})

    def test_git_failure_records_nulls(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            write_meta, "_run", return_value=""
        ):
            info = write_meta._git_info(Path("."))
        self.assertEqual(info, {"sha": None, "describe": None, "dirty": False})

    def test_env_git_info_recorded_in_meta(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-write-meta-git-") as tmp:
            meta = run_write_meta(
                Path(tmp),
                env_extra={
                    "BENCH_GIT_SHA": "cafebabe",
                    "BENCH_GIT_DESCRIBE": "v9.9.9-test",
                    "BENCH_GIT_DIRTY": "1",
                    "PATH": "/nonexistent",
                },
            )
            self.assertEqual(
                meta["git"],
                {"sha": "cafebabe", "describe": "v9.9.9-test", "dirty": True},
            )


if __name__ == "__main__":
    unittest.main()
