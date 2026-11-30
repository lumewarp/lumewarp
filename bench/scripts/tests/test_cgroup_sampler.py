#!/usr/bin/env python3
"""Tests for bench/scripts/cgroup_sampler.py (stdlib unittest).

Uses a fake cgroup v2 directory in a tempdir (`--cgroup-dir`), so no Docker is
needed. Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SAMPLER = Path(__file__).resolve().parents[1] / "cgroup_sampler.py"
HEADER = "elapsed_s,cpu_pct,mem_kb,mem_current_kb,nprocs,fd_count"


def _load_module():
    spec = importlib.util.spec_from_file_location("cgroup_sampler", SAMPLER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _make_cgroup(path: Path, usage_usec: int = 0, anon: int = 0, current: int = 0, procs: int = 1) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _write_atomic(
        path / "cpu.stat",
        f"usage_usec {usage_usec}\nuser_usec {usage_usec}\nsystem_usec 0\n",
    )
    _write_atomic(path / "memory.stat", f"anon {anon}\nfile 123456\nkernel 4096\n")
    _write_atomic(path / "memory.current", f"{current}\n")
    _write_atomic(path / "cgroup.procs", "".join(f"{100 + i}\n" for i in range(procs)))


class FakeLoad:
    """Advances the fake cgroup at `cores` CPUs and a growing anon size."""

    def __init__(self, cgroup: Path, cores: float) -> None:
        self.cgroup = cgroup
        self.cores = cores
        self.t0 = time.monotonic()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        step = 0
        while not self.stop.is_set():
            elapsed = time.monotonic() - self.t0
            step += 1
            try:
                _make_cgroup(
                    self.cgroup,
                    usage_usec=int(elapsed * 1_000_000 * self.cores),
                    anon=(10 * 1024 + step) * 1024,
                    current=(20 * 1024 + step) * 1024,
                    procs=3,
                )
            except OSError:
                return  # the test removed the directory
            time.sleep(0.01)

    def __enter__(self) -> "FakeLoad":
        _make_cgroup(self.cgroup, anon=10 * 1024 * 1024, current=20 * 1024 * 1024, procs=3)
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop.set()
        self.thread.join(timeout=5)


def _start(cgroup: Path, out: Path, interval: str = "0.2") -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-I",
            str(SAMPLER),
            "--container",
            "fake",
            "--cgroup-dir",
            str(cgroup),
            "--interval",
            interval,
            "--out",
            str(out),
        ],
        stderr=subprocess.PIPE,
        text=True,
    )


def _rows(out: Path) -> tuple[str, list[list[str]]]:
    lines = out.read_text(encoding="utf-8").splitlines()
    return lines[0], [line.split(",") for line in lines[1:]]


class CgroupSamplerCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lumewarp-cgroup-sampler-")
        self.tmp = Path(self._tmp.name)
        self.cgroup = self.tmp / "docker-abc.scope"
        self.out = self.tmp / "sample.cpu.csv"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rows_cpu_math_and_meta_until_sigterm(self) -> None:
        with FakeLoad(self.cgroup, cores=1.5):
            sampler = _start(self.cgroup, self.out)
            try:
                time.sleep(1.3)
            finally:
                sampler.send_signal(signal.SIGTERM)
                _, stderr = sampler.communicate(timeout=10)
        self.assertEqual(sampler.returncode, 0, stderr)

        header, rows = _rows(self.out)
        self.assertEqual(header, HEADER)
        self.assertGreaterEqual(len(rows), 4, rows)
        previous = 0.0
        for row in rows:
            self.assertEqual(len(row), 6, row)
            elapsed, cpu, mem, mem_current, nprocs, fd = row
            self.assertGreater(float(elapsed), previous)
            previous = float(elapsed)
            # 1.5 cores of usage_usec per wall second -> ~150%.
            self.assertAlmostEqual(float(cpu), 150.0, delta=25.0, msg=row)
            self.assertGreaterEqual(int(mem), 10 * 1024)  # anon bytes / 1024
            self.assertGreaterEqual(int(mem_current), 20 * 1024)
            self.assertGreater(int(mem_current), int(mem))
            self.assertEqual(int(nprocs), 3)
            self.assertEqual(fd, "")
        self.assertGreater(int(rows[-1][2]), int(rows[0][2]), "anon tracks memory.stat")

        meta = json.loads(Path(str(self.out) + ".meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["mem_kind"], "cgroup_anon")
        self.assertEqual(meta["source"], "cgroup_v2")
        self.assertEqual(meta["cgroup_dir"], str(self.cgroup))
        self.assertEqual(meta["container"], "fake")
        self.assertIsNone(meta["nofile_soft"])
        self.assertIsNone(meta["nofile_hard"])

    def test_idle_cgroup_reports_zero_cpu(self) -> None:
        _make_cgroup(self.cgroup, usage_usec=5_000_000, anon=4096 * 1024, current=8192 * 1024)
        sampler = _start(self.cgroup, self.out)
        try:
            time.sleep(0.7)
        finally:
            sampler.send_signal(signal.SIGTERM)
            sampler.communicate(timeout=10)
        self.assertEqual(sampler.returncode, 0)
        _, rows = _rows(self.out)
        self.assertGreaterEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row[1], "0.00")
            self.assertEqual(row[2], "4096")
            self.assertEqual(row[3], "8192")

    def test_exits_0_when_cgroup_disappears(self) -> None:
        with FakeLoad(self.cgroup, cores=0.5) as load:
            sampler = _start(self.cgroup, self.out)
            time.sleep(0.7)
            load.stop.set()
            load.thread.join(timeout=5)
            shutil.rmtree(self.cgroup)
            try:
                _, stderr = sampler.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                sampler.kill()
                self.fail("sampler did not exit after the cgroup disappeared")
        self.assertEqual(sampler.returncode, 0, stderr)
        _, rows = _rows(self.out)
        self.assertGreaterEqual(len(rows), 1)

    def test_missing_cgroup_fails_loudly(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(SAMPLER),
                "--container",
                "fake",
                "--cgroup-dir",
                str(self.tmp / "nope"),
                "--out",
                str(self.out),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("cgroup_sampler:", result.stderr)
        self.assertFalse(self.out.exists(), "no CSV of zeros for an unreadable cgroup")

    def test_cgroup_without_memory_stat_fails(self) -> None:
        _make_cgroup(self.cgroup)
        (self.cgroup / "memory.stat").unlink()
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(SAMPLER),
                "--container",
                "fake",
                "--cgroup-dir",
                str(self.cgroup),
                "--out",
                str(self.out),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("memory.stat", result.stderr)


class CgroupSamplerUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module()
        self._tmp = tempfile.TemporaryDirectory(prefix="lumewarp-cgroup-resolve-")
        self.root = Path(self._tmp.name) / "cgroup"
        self.proc = Path(self._tmp.name) / "proc"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resolves_systemd_scope_first(self) -> None:
        scope = self.root / "system.slice" / "docker-abc123.scope"
        _make_cgroup(scope)
        found, tried = self.mod.resolve_cgroup_dir(self.root, "abc123", 4242, self.proc)
        self.assertEqual(found, scope)
        self.assertEqual(tried, [str(scope)])

    def test_falls_back_to_proc_cgroup(self) -> None:
        target = self.root / "docker" / "abc123"
        _make_cgroup(target)
        (self.proc / "4242").mkdir(parents=True)
        (self.proc / "4242" / "cgroup").write_text("0::/docker/abc123\n", encoding="utf-8")
        found, _ = self.mod.resolve_cgroup_dir(self.root, "abc123", 4242, self.proc)
        self.assertEqual(found, target)

    def test_unresolved_lists_tried_paths(self) -> None:
        (self.proc / "4242").mkdir(parents=True)
        (self.proc / "4242" / "cgroup").write_text("0::/elsewhere\n", encoding="utf-8")
        found, tried = self.mod.resolve_cgroup_dir(self.root, "abc123", 4242, self.proc)
        self.assertIsNone(found)
        self.assertTrue(any(entry.startswith(str(self.root / "elsewhere")) for entry in tried))
        found, tried = self.mod.resolve_cgroup_dir(self.root, "abc123", 0, self.proc)
        self.assertIsNone(found)
        self.assertTrue(any("not running" in entry for entry in tried))

    def test_fallback_ignores_cgroup_not_naming_the_container(self) -> None:
        # A pid from another pid namespace (Docker Desktop, remote daemon) can
        # name an unrelated local process whose cgroup is usable: never sample it.
        unrelated = self.root / "user.slice" / "user-1000.slice"
        _make_cgroup(unrelated)
        (self.proc / "4242").mkdir(parents=True)
        (self.proc / "4242" / "cgroup").write_text(
            "0::/user.slice/user-1000.slice\n", encoding="utf-8"
        )
        found, tried = self.mod.resolve_cgroup_dir(self.root, "abc123", 4242, self.proc)
        self.assertIsNone(found)
        self.assertTrue(any("does not name the container" in entry for entry in tried))

    def test_nprocs_counts_child_cgroups(self) -> None:
        _make_cgroup(self.root, procs=2)
        child = self.root / "init.scope"
        child.mkdir()
        (child / "cgroup.procs").write_text("7\n8\n9\n", encoding="utf-8")
        self.assertEqual(self.mod.count_procs(self.root), 5)


if __name__ == "__main__":
    unittest.main()
