#!/usr/bin/env python3
"""Tests for bench/scripts/proc_sampler.py (stdlib unittest).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SAMPLER = Path(__file__).resolve().parents[1] / "proc_sampler.py"


class ProcSamplerTest(unittest.TestCase):
    def test_csv_appends_fd_count_and_writes_limits(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-proc-sampler-") as tmp:
            out = Path(tmp) / "sample.cpu.csv"
            target = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            sampler = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    str(SAMPLER),
                    "--pid",
                    str(target.pid),
                    "--interval",
                    "0.2",
                    "--out",
                    str(out),
                ]
            )
            try:
                time.sleep(0.9)
            finally:
                if sampler.poll() is None:
                    sampler.send_signal(signal.SIGTERM)
                sampler.wait(timeout=10)
                target.terminate()
                target.wait(timeout=10)

            self.assertEqual(sampler.returncode, 0, "sampler should exit 0 on SIGTERM")
            lines = out.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], "elapsed_s,cpu_pct,pss_kb,nprocs,fd_count")
            self.assertGreaterEqual(len(lines), 3, f"expected >= 3 samples, got {lines}")
            for line in lines[1:]:
                columns = line.split(",")
                self.assertEqual(len(columns), 5, line)
                int(columns[2])  # pss_kb
                int(columns[3])  # nprocs
                self.assertGreaterEqual(int(columns[4]), 3)  # stdin/stdout/stderr at least

            meta = json.loads(Path(str(out) + ".meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["pid"], target.pid)
            self.assertIsInstance(meta["nofile_soft"], int)
            self.assertIsInstance(meta["nofile_hard"], int)
            self.assertGreater(meta["nofile_soft"], 0)
            self.assertGreaterEqual(meta["nofile_hard"], meta["nofile_soft"])

    def test_missing_root_exits_1(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-proc-sampler-missing-") as tmp:
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(SAMPLER),
                    "--pid",
                    "999999999",
                    "--out",
                    str(Path(tmp) / "none.csv"),
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("does not exist", result.stderr)


if __name__ == "__main__":
    unittest.main()
