#!/usr/bin/env python3
"""Tests for bench/scripts/feature_costs.py (stdlib unittest).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import feature_costs  # noqa: E402


class OhaAssetTest(unittest.TestCase):
    def test_amd64_asset(self) -> None:
        expected = (
            "https://github.com/hatoo/oha/releases/download/v1.16.0/oha-linux-amd64",
            "620bb9e16fb53eabc9a3fc45f88bdb41fefa3fee5c05e75892011ce320391716",
        )
        for machine in ("x86_64", "amd64"):
            with self.subTest(machine=machine):
                self.assertEqual(feature_costs.oha_release(machine), expected)

    def test_arm64_asset(self) -> None:
        expected = (
            "https://github.com/hatoo/oha/releases/download/v1.16.0/oha-linux-arm64",
            "99a790eb8c3e0feaca974bd6b32f0f8d4426a0c5b289f39e833e5b2c7529cd39",
        )
        for machine in ("aarch64", "arm64", "ARM64"):
            with self.subTest(machine=machine):
                self.assertEqual(feature_costs.oha_release(machine), expected)

    def test_default_uses_platform_machine(self) -> None:
        with mock.patch.object(
            feature_costs.platform, "machine", return_value="aarch64"
        ):
            self.assertEqual(feature_costs.oha_release(), feature_costs.oha_release("arm64"))

    def test_unsupported_arch_points_at_oha_bin(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            feature_costs.oha_release("riscv64")
        self.assertIn("OHA_BIN", str(ctx.exception))

    def test_explicit_oha_bin_and_path_still_win(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-oha-") as tmp:
            fake = Path(tmp) / "oha"
            fake.write_text("#!/bin/sh\n", encoding="utf-8")
            fake.chmod(0o755)
            bench = feature_costs.FeatureCosts.__new__(feature_costs.FeatureCosts)
            bench.out_dir = Path(tmp) / "out"

            with mock.patch.dict(os.environ, {"OHA_BIN": str(fake)}, clear=True):
                self.assertEqual(bench._ensure_oha(), fake)

            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                feature_costs.shutil, "which", return_value=str(fake)
            ), mock.patch.object(
                feature_costs.urllib.request, "urlopen", side_effect=AssertionError
            ):
                self.assertEqual(bench._ensure_oha(), fake)


if __name__ == "__main__":
    unittest.main()
