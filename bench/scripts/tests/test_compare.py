#!/usr/bin/env python3
"""Tests for bench/scripts/compare.py (stdlib unittest).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import compare  # noqa: E402


class CompareTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lw-compare-test-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_a(self, name: str = "a", **kwargs):
        return compare._write_run(self.root / name, **kwargs)

    def run_b(self, name: str = "b", **kwargs):
        return compare._write_run(self.root / name, **kwargs)

    def test_match_and_regression(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(p99=1.2)
        compatibility = compare.check_compatibility([a], [b])
        self.assertEqual(compatibility["warnings"], [])
        comparison = compare.build_comparison([a], [b])
        scenarios = {(s["scenario"], s["target"]): s for s in comparison["scenarios"]}
        row = scenarios[("non-stream 1000 RPS", "lumewarp")]["metrics"]["ovh p99 ms"]
        self.assertEqual(row["a"]["median"], 1.0)
        self.assertEqual(row["b"]["median"], 1.2)
        self.assertEqual(row["delta"], 0.2)
        self.assertEqual(row["delta_pct"], 20.0)
        self.assertTrue(row["regression"])
        # The p50 p99 moved +0.1 ms exactly, which is not "more than 0.1 ms".
        p50_row = scenarios[("p50 latency 0 ms", "lumewarp")]["metrics"]["ovh p99 ms"]
        self.assertFalse(p50_row["regression"])
        self.assertEqual(len(comparison["regressions"]), 3)
        markdown = compare.render_markdown(comparison, compatibility)
        self.assertIn("⚠ regression", markdown)
        self.assertIn("## Regressions", markdown)
        self.assertIn("| non-stream 1000 RPS | lumewarp | ovh p99 ms |", markdown)
        self.assertIn("| soak 1000 RPS | lumewarp | slope 75% MB/h |", markdown)
        self.assertIn("| sse50k c=10000 | lumewarp | ttft p99 ms |", markdown)
        json.dumps(comparison)  # must be serializable

    def test_threshold_is_strictly_above_ten_percent(self) -> None:
        a = self.run_a(p99=1.0)
        below = self.run_b("below", p99=1.09)
        comparison = compare.build_comparison([a], [below])
        row = {
            (s["scenario"], s["target"]): s for s in comparison["scenarios"]
        }[("non-stream 1000 RPS", "lumewarp")]["metrics"]["ovh p99 ms"]
        self.assertFalse(row["regression"])
        above = self.run_b("above", p99=1.11)
        comparison = compare.build_comparison([a], [above])
        row = {
            (s["scenario"], s["target"]): s for s in comparison["scenarios"]
        }[("non-stream 1000 RPS", "lumewarp")]["metrics"]["ovh p99 ms"]
        self.assertTrue(row["regression"])

    def test_ranges_across_runs(self) -> None:
        a1 = self.run_a("a1", p99=1.0)
        a2 = self.run_a("a2", p99=1.4)
        b = self.run_b(p99=1.2)
        comparison = compare.build_comparison([a1, a2], [b])
        row = {
            (s["scenario"], s["target"]): s for s in comparison["scenarios"]
        }[("non-stream 1000 RPS", "lumewarp")]["metrics"]["ovh p99 ms"]
        self.assertEqual(row["a"]["n"], 2)
        self.assertEqual(row["a"]["median"], 1.2)
        self.assertEqual(row["a"]["min"], 1.0)
        self.assertEqual(row["a"]["max"], 1.4)
        self.assertEqual(row["b"]["n"], 1)
        markdown = compare.render_markdown(comparison, compare.check_compatibility([a1, a2], [b]))
        self.assertIn("1.20 [1.00–1.40]", markdown)

    def test_refuses_mismatched_fingerprint(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(p99=1.2, fingerprint="fp-other")
        with self.assertRaises(compare.CompatibilityError) as ctx:
            compare.check_compatibility([a], [b])
        self.assertIn("machine_fingerprint differs", str(ctx.exception))
        forced = compare.check_compatibility([a], [b], force=True)
        self.assertTrue(forced["forced"])
        self.assertTrue(any("forced" in warning for warning in forced["warnings"]))
        markdown = compare.render_markdown(compare.build_comparison([a], [b]), forced)
        self.assertIn("⚠", markdown)

    def test_refuses_mismatched_cpuset(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(
            p99=1.2,
            cpusets={
                "mode": "on",
                "gateway": "4-7",
                "upstream": "8-9",
                "load": "10-21",
                "db": "6",
            },
        )
        with self.assertRaises(compare.CompatibilityError) as ctx:
            compare.check_compatibility([a], [b])
        self.assertIn("cpusets differ", str(ctx.exception))

    def test_refuses_mismatched_profile(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(p99=1.2, profile="full")
        with self.assertRaises(compare.CompatibilityError) as ctx:
            compare.check_compatibility([a], [b])
        self.assertIn("profile differs", str(ctx.exception))

    def test_refuses_mismatched_runtime(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(p99=1.2, runtime="container")
        with self.assertRaises(compare.CompatibilityError) as ctx:
            compare.check_compatibility([a], [b])
        self.assertIn("runtime differs: container, host", str(ctx.exception))
        forced = compare.check_compatibility([a], [b], force=True)
        self.assertTrue(forced["forced"])
        markdown = compare.render_markdown(compare.build_comparison([a], [b]), forced)
        self.assertIn("- runtime: host / container", markdown)

    def test_schema2_meta_counts_as_host(self) -> None:
        legacy = self.run_a(p99=1.0, schema_version=2, runtime=None)
        self.assertNotIn("runtime", legacy["meta"]["config"])
        current = self.run_b(p99=1.2)
        self.assertEqual(current["meta"]["schema_version"], 3)
        compatibility = compare.check_compatibility([legacy], [current])
        self.assertEqual(compatibility["runtimes"], ["host"])
        self.assertFalse(compatibility["forced"])
        # A schema-2 host baseline is still refused against a container run.
        container = self.run_b("c", p99=1.2, runtime="container")
        with self.assertRaises(compare.CompatibilityError):
            compare.check_compatibility([legacy], [container])

    def test_config_difference_is_a_warning(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(p99=1.2)
        b["meta"]["config"]["duration_secs"] = 30
        compatibility = compare.check_compatibility([a], [b])
        self.assertTrue(any("duration_secs" in warning for warning in compatibility["warnings"]))
        self.assertFalse(compatibility["forced"])

    def test_missing_section_renders_dash(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(p99=1.2)
        b["results"]["sse50k"] = None
        comparison = compare.build_comparison([a], [b])
        scenario = {
            (s["scenario"], s["target"]): s for s in comparison["scenarios"]
        }[("sse50k c=10000", "lumewarp")]
        self.assertEqual(scenario["metrics"]["ttft p99 ms"]["b"]["median"], None)
        markdown = compare.render_markdown(comparison, compare.check_compatibility([a], [b]))
        self.assertIn("| sse50k c=10000 | lumewarp | ttft p99 ms |", markdown)

    def test_metric_order_starts_with_overhead(self) -> None:
        a = self.run_a(p99=1.0)
        b = self.run_b(p99=1.2)
        comparison = compare.build_comparison([a], [b])
        scenarios = {(s["scenario"], s["target"]): s for s in comparison["scenarios"]}
        nonstream = list(scenarios[("non-stream 1000 RPS", "lumewarp")]["metrics"])
        self.assertEqual(nonstream[:3], ["ovh p50 ms", "ovh p99 ms", "rps"])
        stream = list(scenarios[("stream c=100", "lumewarp")]["metrics"])
        self.assertEqual(stream[:2], ["ttft ovh p50 ms", "ttft ovh p99 ms"])
        soak = list(scenarios[("soak 1000 RPS", "lumewarp")]["metrics"])
        self.assertIn("slope 75% MB/h", soak)

    def test_missing_result_file(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        with self.assertRaises(FileNotFoundError):
            compare.load_run(empty)

    def test_no_runs(self) -> None:
        with self.assertRaises(compare.CompatibilityError):
            compare.check_compatibility([], [])


if __name__ == "__main__":
    unittest.main()
