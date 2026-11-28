#!/usr/bin/env python3
"""Pure-part tests for the control-plane bench scripts (stdlib unittest).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cp_harness  # noqa: E402
import config_propagation  # noqa: E402
import feature_costs  # noqa: E402


class PercentilesTest(unittest.TestCase):
    def test_empty_and_single(self) -> None:
        self.assertEqual(
            cp_harness.percentiles([]), {"p50": None, "p90": None, "p99": None, "max": None}
        )
        self.assertEqual(
            cp_harness.percentiles([7.0]),
            {"p50": 7.0, "p90": 7.0, "p99": 7.0, "max": 7.0},
        )

    def test_nearest_rank(self) -> None:
        # 1..100: nearest rank gives the value at ceil(p/100 * n).
        values = [float(v) for v in range(1, 101)]
        self.assertEqual(
            cp_harness.percentiles(values),
            {"p50": 50.0, "p90": 90.0, "p99": 99.0, "max": 100.0},
        )
        self.assertEqual(
            cp_harness.percentiles([1, 2, 3, 4]),
            {"p50": 2.0, "p90": 4.0, "p99": 4.0, "max": 4.0},
        )

    def test_median_ignores_none(self) -> None:
        self.assertEqual(cp_harness.median([1.0, None, 3.0]), 2.0)
        self.assertIsNone(cp_harness.median([None]))


class PrometheusTest(unittest.TestCase):
    TEXT = """# HELP lumewarp_config_version Applied config version.
# TYPE lumewarp_config_version gauge
lumewarp_config_version 42
lumewarp_requests_total{code="200",error_source="none"} 17
lumewarp_requests_total{code="500",error_source="upstream"} 3
other_metric{z="a"} 3.5

"""

    def test_parse_value(self) -> None:
        value = cp_harness.parse_prometheus_value(self.TEXT, "lumewarp_config_version")
        self.assertEqual(value, 42.0)
        self.assertIsNone(cp_harness.parse_prometheus_value(self.TEXT, "missing"))

    def test_parse_labels_and_comments(self) -> None:
        values = cp_harness.parse_prometheus(self.TEXT)
        self.assertEqual(values["lumewarp_config_version"], 42.0)
        self.assertEqual(values["lumewarp_requests_total"], 17.0)  # first label set wins
        self.assertEqual(values["other_metric"], 3.5)
        self.assertNotIn("HELP", values)

    def test_crlf_and_float_forms(self) -> None:
        text = "lumewarp_config_version 7.0\r\n# TYPE x gauge\r\nx 1e3\r\n"
        self.assertEqual(cp_harness.parse_prometheus_value(text, "lumewarp_config_version"), 7.0)
        self.assertEqual(cp_harness.parse_prometheus_value(text, "x"), 1000.0)


class VersionSplitTest(unittest.TestCase):
    def test_split(self) -> None:
        timings = cp_harness.split_timings(0.0, 0.010, 0.050, 0.200)
        self.assertEqual(
            timings,
            {
                "write_ms": 10.0,
                "write_to_publish_ms": 50.0,
                "publish_to_apply_ms": 150.0,
                "total_ms": 200.0,
            },
        )

    def test_split_within_roundoff(self) -> None:
        t0 = 100.0
        timings = cp_harness.split_timings(t0, t0 + 0.001, t0 + 0.002, t0 + 0.004)
        self.assertAlmostEqual(
            timings["write_to_publish_ms"] + timings["publish_to_apply_ms"],
            timings["total_ms"],
            places=3,
        )


class CookieAndEnvTest(unittest.TestCase):
    def test_session_cookie(self) -> None:
        headers = [
            "other=1; Path=/",
            "lumewarp_session=abc123; Path=/; HttpOnly; SameSite=lax",
        ]
        self.assertEqual(cp_harness.parse_session_cookie(headers), "abc123")
        self.assertIsNone(cp_harness.parse_session_cookie(["other=1; Path=/"]))

    def test_zone_token_env(self) -> None:
        self.assertEqual(
            cp_harness.zone_token_env("bench"), "LUMEWARP_GATEWAY_ZONE_BENCH_TOKEN"
        )
        self.assertEqual(
            cp_harness.zone_token_env("bench-a"), "LUMEWARP_GATEWAY_ZONE_BENCH_A_TOKEN"
        )


class OhaSummaryTest(unittest.TestCase):
    def test_ok_with_deadline_aborts(self) -> None:
        doc = {
            "latencyPercentiles": {"p50": 0.050, "p90": 0.060, "p99": 0.070},
            "metrics": {
                "requests_per_sec": 1000.0,
                "latency_ms": {"max": 80.0, "p50": 50.0, "p99": 70.0},
            },
            "statusCodeDistribution": {"200": 1000},
            "errorDistribution": {"aborted due to deadline": 2},
        }
        summary = cp_harness.summarize_oha(doc)
        self.assertEqual(summary["latency_ms"]["p50"], 50.0)
        self.assertEqual(summary["latency_ms"]["p90"], 60.0)
        self.assertEqual(summary["latency_ms"]["p99"], 70.0)
        self.assertEqual(summary["latency_ms"]["max"], 80.0)
        self.assertEqual(summary["rps"], 1000.0)
        self.assertEqual(summary["error_rate"], 0.0)
        self.assertEqual(summary["deadline_aborts"], 2)

    def test_errors(self) -> None:
        doc = {
            "latencyPercentiles": {"p50": 0.001},
            "metrics": {"requests_per_sec": 10.0},
            "statusCodeDistribution": {"200": 90, "500": 10},
            "errorDistribution": {},
        }
        self.assertEqual(cp_harness.summarize_oha(doc)["error_rate"], 0.1)


class SamplesTest(unittest.TestCase):
    def test_new_csv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lw-cp-samples-") as tmp:
            path = Path(tmp) / "samples.csv"
            path.write_text(
                "elapsed_s,cpu_pct,pss_kb,nprocs,fd_count\n"
                "0.0,10.0,10240,1,5\n"
                "1.0,30.0,20480,1,9\n",
                encoding="utf-8",
            )
            summary = cp_harness.summarize_samples(path)
            self.assertEqual(summary["avg_pct"], 20.0)
            self.assertEqual(summary["max_pct"], 30.0)
            self.assertEqual(summary["avg_mem_mb"], 15.0)
            self.assertEqual(summary["max_mem_mb"], 20.0)
            self.assertEqual(summary["max_fd"], 9)
            self.assertEqual(summary["mem_kind"], "pss")
            self.assertEqual(summary["samples"], 2)

    def test_old_csv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lw-cp-samples-old-") as tmp:
            path = Path(tmp) / "samples.csv"
            path.write_text(
                "elapsed_s,cpu_pct,rss_kb,nprocs\n0.0,1.0,1024,1\n", encoding="utf-8"
            )
            summary = cp_harness.summarize_samples(path)
            self.assertEqual(summary["mem_kind"], "rss")
            self.assertEqual(summary["max_mem_mb"], 1.0)
            self.assertIsNone(summary["max_fd"])

    def test_missing_file(self) -> None:
        summary = cp_harness.summarize_samples(Path("/nonexistent/samples.csv"))
        self.assertIsNone(summary["avg_pct"])
        self.assertEqual(summary["samples"], 0)


class TemplateTest(unittest.TestCase):
    CONFIG = """server:
  listen: 127.0.0.1:4000
  api_keys: []

upstreams:
  - name: mock
    base_url: http://127.0.0.1:9000/v1
"""

    def test_ports_and_admin(self) -> None:
        text = cp_harness.template_standalone_config(
            self.CONFIG, mock_port=9100, gateway_port=4100, admin_port=4500
        )
        self.assertIn("base_url: http://127.0.0.1:9100/v1", text)
        self.assertIn("listen: 127.0.0.1:4100", text)
        self.assertIn("admin_listen: 127.0.0.1:4500", text)
        self.assertNotIn("127.0.0.1:9000", text)
        self.assertNotIn("127.0.0.1:4000", text)

    def test_no_duplicate_admin(self) -> None:
        text = self.CONFIG.replace(
            "  listen: 127.0.0.1:4000\n", "  listen: 127.0.0.1:4000\n  admin_listen: 127.0.0.1:1\n"
        )
        templated = cp_harness.template_standalone_config(
            text, mock_port=9000, gateway_port=4000, admin_port=4500
        )
        self.assertEqual(templated.count("admin_listen:"), 1)

    def test_pinned_argv(self) -> None:
        self.assertEqual(cp_harness.pinned_argv(None, ["oha"]), ["oha"])
        self.assertEqual(
            cp_harness.pinned_argv("0-3", ["oha"]), ["taskset", "-c", "0-3", "oha"]
        )


class CliTest(unittest.TestCase):
    def test_harness_up_defaults(self) -> None:
        parser = cp_harness.build_parser()
        args = parser.parse_args(
            [
                "up",
                "--state-dir",
                "/tmp/lw-state",
                "--gateway-port",
                "4210",
                "--mock-url",
                "http://127.0.0.1:9200/v1",
            ]
        )
        self.assertEqual(args.auth_keys, 1)
        self.assertEqual(args.keys, 0)
        self.assertFalse(args.embedding)
        self.assertIsNone(args.cpuset_gateway)

    def test_propagation_parser(self) -> None:
        parser = config_propagation.build_parser()
        args = parser.parse_args(["--runs", "20", "--fixture", "both"])
        self.assertEqual(args.runs, 20)
        self.assertFalse(args.strict)

    def test_variant_selection(self) -> None:
        self.assertEqual(
            feature_costs.decode_variants("baseline,rewrite"), ["baseline", "rewrite"]
        )
        with self.assertRaises(SystemExit):
            feature_costs.decode_variants("baseline,nope")

    def test_config_propagation_fixtures(self) -> None:
        self.assertEqual(config_propagation.FIXTURES, {"small": 0, "10k": 10_000})
        self.assertEqual(config_propagation.GATE_MS, 2000.0)


if __name__ == "__main__":
    unittest.main()
