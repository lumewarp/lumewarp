#!/usr/bin/env python3
"""Pure-part tests for the control-plane bench scripts (stdlib unittest).

Run with: python3 -m unittest discover -s bench/scripts/tests -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock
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


class ContainerRuntimeTest(unittest.TestCase):
    SECRET_NAMES = (
        "LUMEWARP_DATABASE_URL",
        "LUMEWARP_BREAK_GLASS_PASSWORD",
        "LUMEWARP_SECRET_KEY",
        "LUMEWARP_ENCRYPTION_KEY",
        cp_harness.ZONE_TOKEN_ENV,
    )

    def _gateway(self, **overrides) -> list[str]:
        kwargs = dict(
            image="lumewarp-bench/gateway:dev",
            name="lw-bench-gw-abcd",
            uid=1000,
            gid=1001,
            cpuset=None,
            state_dir=Path("/run/state"),
            grpc_port=50123,
            shared_limits_url=None,
        )
        kwargs.update(overrides)
        return cp_harness.docker_gateway_argv(**kwargs)

    def test_default_runtime(self) -> None:
        self.assertEqual(cp_harness.default_runtime({}), "host")
        self.assertEqual(cp_harness.default_runtime({"BENCH_RUNTIME": ""}), "host")
        self.assertEqual(cp_harness.default_runtime({"BENCH_RUNTIME": "container"}), "container")

    def test_parser_runtime_from_env(self) -> None:
        base = ["up", "--state-dir", "/tmp/x", "--gateway-port", "4210", "--mock-url", "http://127.0.0.1:9200/v1"]
        env = {"BENCH_RUNTIME": "container", "LUMEWARP_GATEWAY_IMAGE": "gw:1", "LUMEWARP_CP_IMAGE": "cp:1"}
        with mock.patch.dict(os.environ, env):
            args = cp_harness.build_parser().parse_args(base)
        self.assertEqual((args.runtime, args.gateway_image, args.cp_image), ("container", "gw:1", "cp:1"))
        with mock.patch.dict(os.environ, env):
            args = cp_harness.build_parser().parse_args(
                base + ["--runtime", "host", "--gateway-image", "gw:2", "--cp-image", "cp:2"]
            )
        self.assertEqual((args.runtime, args.gateway_image, args.cp_image), ("host", "gw:2", "cp:2"))

    def test_cp_serve_argv(self) -> None:
        argv = cp_harness.docker_cp_argv(
            image="cp:dev", name="lw-bench-cp-abcd", command="serve",
            env_names=list(self.SECRET_NAMES), cpuset="2-3",
        )
        self.assertEqual(argv[:3], ["docker", "run", "-d"])
        self.assertNotIn("--rm", argv)
        self.assertEqual(argv[-2:], ["cp:dev", "serve"])
        for flag in (["--network", "host"], ["--label", "lumewarp-bench=1"], ["--cpuset-cpus", "2-3"],
                     ["--name", "lw-bench-cp-abcd"]):
            index = argv.index(flag[0])
            self.assertEqual(argv[index : index + 2], flag)
        for name in self.SECRET_NAMES:
            index = argv.index(name)
            self.assertEqual(argv[index - 1], "-e")
        self.assertFalse(any("=" in a for a in argv if a.startswith("LUMEWARP_")))

    def test_cp_migrate_argv_no_cpuset(self) -> None:
        argv = cp_harness.docker_cp_argv(
            image="cp:dev", name="lw-bench-migrate-abcd", command="migrate",
            env_names=["LUMEWARP_DATABASE_URL"], cpuset=None,
        )
        self.assertEqual(argv[:3], ["docker", "run", "--rm"])
        self.assertNotIn("-d", argv)
        self.assertNotIn("--cpuset-cpus", argv)
        self.assertEqual(argv[-2:], ["cp:dev", "migrate"])
        with self.assertRaises(ValueError):
            cp_harness.docker_cp_argv(image="x", name="n", command="shell", env_names=[], cpuset=None)
        with self.assertRaises(ValueError):
            cp_harness.env_flags(["LUMEWARP_SECRET_KEY=leak"])

    def test_gateway_argv(self) -> None:
        argv = self._gateway()
        image = argv.index("lumewarp-bench/gateway:dev")
        docker_part, gateway_part = argv[:image], argv[image + 1 :]
        self.assertEqual(docker_part[:3], ["docker", "run", "-d"])
        self.assertIn("--user", docker_part)
        self.assertEqual(docker_part[docker_part.index("--user") + 1], "1000:1001")
        self.assertEqual(docker_part[docker_part.index("--ulimit") + 1], "nofile=1048576:1048576")
        self.assertEqual(docker_part[docker_part.index("--network") + 1], "host")
        self.assertEqual(docker_part[docker_part.index("--label") + 1], "lumewarp-bench=1")
        self.assertNotIn("--cpuset-cpus", docker_part)
        self.assertIn("/run/state/gateway.yaml:/etc/lumewarp/local.yaml:ro", docker_part)
        self.assertIn("/run/state/gateway-state:/var/lib/lumewarp/state", docker_part)
        self.assertEqual(
            gateway_part,
            [
                "--control-plane", "http://127.0.0.1:50123",
                "--gateway-token-env", cp_harness.ZONE_TOKEN_ENV,
                "--state-dir", "/var/lib/lumewarp/state",
                "--zone", "bench",
                "--local-config", "/etc/lumewarp/local.yaml",
            ],
        )
        envs = [docker_part[i + 1] for i, a in enumerate(docker_part) if a == "-e"]
        self.assertEqual(envs, [cp_harness.ZONE_TOKEN_ENV, "LUMEWARP_ENCRYPTION_KEY", "RUST_LOG"])

    def test_gateway_argv_cpuset_and_redis_secret(self) -> None:
        url = "redis://:hunter2@127.0.0.1:6390/0"
        argv = self._gateway(cpuset="4-7", shared_limits_url=url)
        self.assertEqual(argv[argv.index("--cpuset-cpus") + 1], "4-7")
        self.assertIn("LUMEWARP_SHARED_LIMITS_REDIS_URL", argv)
        self.assertNotIn("--shared-limits-redis-url", argv)
        self.assertFalse(any("hunter2" in a for a in argv))

    def test_runtime_fields(self) -> None:
        container = cp_harness.runtime_fields(
            "container", cp_container="lw-bench-cp-1", gateway_container="lw-bench-gw-1",
            cp_image="cp:dev", gateway_image="gw:dev", cp_pid=11, gateway_pid=12,
        )
        self.assertEqual(container["runtime"], "container")
        self.assertEqual(container["containers"], {"cp": "lw-bench-cp-1", "gateway": "lw-bench-gw-1"})
        self.assertEqual(container["images"], {"gateway": "gw:dev", "cp": "cp:dev"})
        self.assertEqual(container["pids"], {"cp": None, "gateway": None})
        host = cp_harness.runtime_fields("host", cp_pid=11, gateway_pid=12, cp_image="cp:dev")
        self.assertEqual(host["pids"], {"cp": 11, "gateway": 12})
        self.assertEqual(host["containers"], {"cp": None, "gateway": None})
        self.assertEqual(host["images"], {"gateway": None, "cp": None})

    def test_host_harness_unchanged(self) -> None:
        with mock.patch.dict(os.environ, {"BENCH_RUNTIME": ""}):
            args = cp_harness.build_parser().parse_args(
                ["up", "--state-dir", "/tmp/x", "--gateway-port", "4210", "--mock-url", "http://127.0.0.1:9200/v1"]
            )
            harness = cp_harness.Harness(args)
        self.assertEqual(harness.runtime, "host")
        self.assertFalse(harness.containerized)
        self.assertNotIn("LUMEWARP_SHARED_LIMITS_REDIS_URL", harness.gateway_env)
        # The host CP keeps the full inherited environment plus its own variables.
        self.assertEqual(harness.cp_env, {**harness.base_env, **harness.cp_vars})
        self.assertTrue(all(k.startswith("LUMEWARP_") for k in harness.cp_vars))

    def test_invalid_runtime(self) -> None:
        args = cp_harness.build_parser().parse_args(
            ["up", "--state-dir", "/tmp/x", "--gateway-port", "4210", "--mock-url",
             "http://127.0.0.1:9200/v1", "--runtime", "vm"]
        )
        with self.assertRaisesRegex(RuntimeError, "--runtime"):
            cp_harness.Harness(args)._validate()

    def test_container_needs_images(self) -> None:
        with mock.patch.dict(os.environ, {"LUMEWARP_GATEWAY_IMAGE": "", "LUMEWARP_CP_IMAGE": ""}):
            args = cp_harness.build_parser().parse_args(
                ["up", "--state-dir", "/tmp/x", "--gateway-port", "4210", "--mock-url",
                 "http://127.0.0.1:9200/v1", "--runtime", "container"]
            )
        harness = cp_harness.Harness(args)
        with mock.patch.object(cp_harness, "_which", return_value="/usr/bin/docker"):
            with self.assertRaisesRegex(RuntimeError, "--gateway-image"):
                harness._validate()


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
