#!/usr/bin/env python3
"""Hermetic unit tests for docker-bench.sh and run.sh docker mode.

Run with:
    uv run --python 3.12 --no-project python -m unittest bench/scripts/tests/test_docker_mode.py
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
DOCKER_BENCH = SCRIPTS_DIR / "docker-bench.sh"
RUN_SH = SCRIPTS_DIR / "run.sh"

sys.path.insert(0, str(SCRIPTS_DIR))
import cp_harness  # noqa: E402


def _write_exe(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class DockerBenchPreflightTest(unittest.TestCase):
    def _run_preflight(
        self,
        *,
        uname_s: str = "Linux",
        cgroup_fs: str = "cgroup2fs",
        docker_os: str = "Ubuntu 24.04.1 LTS",
        probe_visible: bool = True,
        nproc: int = 16,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub_bin = root / "bin"
            stub_bin.mkdir()
            cg_root = root / "cgroup"
            proc_root = root / "proc"
            cg_root.mkdir()
            proc_root.mkdir()

            fake_cid = "a" * 64
            if probe_visible:
                scope = cg_root / "system.slice" / f"docker-{fake_cid}.scope"
                scope.mkdir(parents=True)
                (scope / "cpu.stat").write_text("usage_usec 100\n", encoding="utf-8")
                (scope / "memory.stat").write_text("anon 1024\n", encoding="utf-8")

            _write_exe(stub_bin, "git", "exit 0\n")
            _write_exe(stub_bin, "uname", f'printf "%s\\n" "{uname_s}"\n')
            _write_exe(stub_bin, "stat", f'printf "%s\\n" "{cgroup_fs}"\n')
            _write_exe(stub_bin, "nproc", f'printf "%s\\n" "{nproc}"\n')
            _write_exe(
                stub_bin,
                "taskset",
                f'printf "pid 1 current affinity list: 0-%d\\n" {nproc - 1}\n',
            )
            _write_exe(
                stub_bin,
                "docker",
                f"""
case "$1" in
  info)
    printf "%s\\n" "{docker_os}"
    exit 0
    ;;
  run)
    printf "%s\\n" "{fake_cid}"
    exit 0
    ;;
  inspect)
    printf "%s 4242\\n" "{fake_cid}"
    exit 0
    ;;
  rm)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
""",
            )

            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
            env["BENCH_CGROUP_ROOT"] = str(cg_root)
            env["BENCH_PROC_ROOT"] = str(proc_root)
            return subprocess.run(
                ["bash", str(DOCKER_BENCH), "prepare", "--check"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

    def test_refuses_macos(self) -> None:
        res = self._run_preflight(uname_s="Darwin")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Linux", res.stderr)

    def test_refuses_non_cgroup_v2(self) -> None:
        res = self._run_preflight(cgroup_fs="tmpfs")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("cgroup v2", res.stderr)

    def test_refuses_docker_desktop(self) -> None:
        res = self._run_preflight(docker_os="Docker Desktop")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Docker Desktop", res.stderr)

    def test_refuses_orbstack(self) -> None:
        res = self._run_preflight(docker_os="OrbStack")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("OrbStack", res.stderr)

    def test_refuses_invisible_host_cgroup(self) -> None:
        res = self._run_preflight(probe_visible=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("cgroup", res.stderr)

    def test_accepts_linux_docker_engine_cgroup_v2(self) -> None:
        res = self._run_preflight(
            uname_s="Linux",
            cgroup_fs="cgroup2fs",
            docker_os="Ubuntu 24.04.1 LTS",
            probe_visible=True,
            nproc=16,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("preflight OK", res.stderr)

    def test_warns_below_10_cpus_but_passes(self) -> None:
        res = self._run_preflight(nproc=4)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("pinning will be disabled", res.stderr)


class DockerBenchPackTest(unittest.TestCase):
    def test_pack_latest_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            run_dir = shared / "results" / "20261224T000000Z"
            run_dir.mkdir(parents=True)
            (run_dir / "summary.md").write_text("# summary\n", encoding="utf-8")
            out_cwd = root / "out"
            out_cwd.mkdir()

            env = os.environ.copy()
            env["BENCH_SHARED_DIR"] = str(shared)
            env.pop("RESULTS_DIR", None)
            res = subprocess.run(
                ["bash", str(DOCKER_BENCH), "pack"],
                cwd=out_cwd,
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            archive = out_cwd / "lumewarp-bench-20261224T000000Z.tar.gz"
            self.assertTrue(archive.is_file(), msg=res.stdout)
            self.assertIn(str(archive), res.stdout)
            with tarfile.open(archive, "r:gz") as tf:
                names = tf.getnames()
            self.assertIn("20261224T000000Z/summary.md", names)


class RunShDockerModeTest(unittest.TestCase):
    def _run_sh_in_docker_mode(
        self,
        *,
        shared_dir: Path,
        results_dir: Path,
        marker_file_content: str | None = "nonce-123",
        marker_env: str | None = "nonce-123",
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as stub_tmp:
            stub_bin = Path(stub_tmp)
            for tool in ("oha", "curl", "docker", "nproc", "taskset"):
                _write_exe(stub_bin, tool, "exit 0\n")
            mock_bin = _write_exe(stub_bin, "mock-upstream", "exit 0\n")
            sse_bin = _write_exe(stub_bin, "sse-bench", "exit 0\n")

            if marker_file_content is not None:
                shared_dir.mkdir(parents=True, exist_ok=True)
                (shared_dir / ".host-marker").write_text(
                    marker_file_content + "\n", encoding="utf-8"
                )

            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
            env["BENCH_IN_DOCKER"] = "1"
            env["BENCH_SHARED_DIR"] = str(shared_dir)
            env["RESULTS_DIR"] = str(results_dir)
            env["MOCK_BIN"] = str(mock_bin)
            env["SSE_BENCH_BIN"] = str(sse_bin)
            if marker_env is not None:
                env["BENCH_HOST_MARKER"] = marker_env
            else:
                env.pop("BENCH_HOST_MARKER", None)

            return subprocess.run(
                ["bash", str(RUN_SH), "--quick"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )

    def test_rejects_results_dir_outside_shared_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            outside = root / "elsewhere" / "results"
            res = self._run_sh_in_docker_mode(shared_dir=shared, results_dir=outside)
            self.assertEqual(res.returncode, 2)
            self.assertIn("RESULTS_DIR", res.stderr)
            self.assertIn("BENCH_SHARED_DIR", res.stderr)

    def test_rejects_missing_host_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            shared.mkdir()
            results = shared / "results"
            res = self._run_sh_in_docker_mode(
                shared_dir=shared,
                results_dir=results,
                marker_file_content=None,
                marker_env="nonce-123",
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn(".host-marker", res.stderr)

    def test_rejects_mismatched_host_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            results = shared / "results"
            res = self._run_sh_in_docker_mode(
                shared_dir=shared,
                results_dir=results,
                marker_file_content="nonce-host",
                marker_env="nonce-other",
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn("mismatch", res.stderr)


class CpHarnessHostUidGidTest(unittest.TestCase):
    def test_honours_env_uid_gid(self) -> None:
        self.assertEqual(
            cp_harness.host_uid_gid({"BENCH_HOST_UID": "1001", "BENCH_HOST_GID": "1002"}),
            (1001, 1002),
        )

    def test_falls_back_to_process_uid_gid(self) -> None:
        self.assertEqual(cp_harness.host_uid_gid({}), (os.getuid(), os.getgid()))


if __name__ == "__main__":
    unittest.main()
