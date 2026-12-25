#!/usr/bin/env python3
"""Tests for bench/scripts/charts.py (stdlib unittest)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "charts.py"


def _load_charts_module():
    spec = importlib.util.spec_from_file_location("charts", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


charts = _load_charts_module()


def _make_meta(run_id: str, started_at: str, profile: str) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "run_id": run_id,
        "profile": profile,
        "started_at": started_at,
        "machine": {
            "nproc": 16,
            "cpu_model": "Test CPU X1",
            "kernel": "6.8.0-test",
            "os": "Ubuntu 24.04",
            "cpusets": {"mode": "on", "gateway": "0-3"},
        },
        "git": {"sha": "abc1234", "describe": "v0.5.0-2-gabc1234", "dirty": False},
        "versions": {"litellm": "1.111.0"},
        "config": {
            "runtime": "host",
            "lumewarp_mode": "control-plane",
            "litellm_mode": "quickstart",
            "lumewarp_cpuset": "0-3",
            "litellm_workers": 4,
        },
    }


def _make_target(
    rps: float,
    ov_p50: float | None,
    ov_p99: float | None,
    *,
    error_rate: float = 0.0,
    saturated: bool = False,
    comparable: bool = True,
    cpu_avg: float = 20.0,
    cpu_max: float = 25.0,
    mem_max: float = 150.0,
    mem_kind: str = "pss",
) -> dict[str, Any]:
    return {
        "rps": rps,
        "error_rate": error_rate,
        "latency_ms": {"p50": 51.0, "p90": 52.0, "p99": 53.0},
        "overhead_ms": (
            {"p50": ov_p50, "p90": ov_p50, "p99": ov_p99}
            if ov_p50 is not None or ov_p99 is not None
            else None
        ),
        "saturated": saturated,
        "overhead_comparable": comparable,
        "cpu": {
            "avg_pct": cpu_avg,
            "max_pct": cpu_max,
            "avg_mem_mb": mem_max - 1.0,
            "max_mem_mb": mem_max,
        },
        "mem_kind": mem_kind,
    }


def _write_synthetic_run_dirs(
    base: Path, *, soak_mem_col: str = "pss_kb", embed_meta: bool = True, messages: bool = False
) -> tuple[Path, Path, Path]:
    full_dir = base / "full"
    p50_dir = base / "p50"
    soak_dir = base / "soak"
    (soak_dir / "soak").mkdir(parents=True)
    full_dir.mkdir(parents=True)
    p50_dir.mkdir(parents=True)

    full_meta = _make_meta("syn-full", "2026-11-29T12:00:00Z", "full")
    p50_meta = _make_meta("syn-p50", "2026-11-30T01:00:00Z", "p50")
    soak_meta = _make_meta("syn-soak", "2026-11-30T00:00:00Z", "soak")

    (full_dir / "meta.json").write_text(json.dumps(full_meta), encoding="utf-8")
    (p50_dir / "meta.json").write_text(json.dumps(p50_meta), encoding="utf-8")
    (soak_dir / "meta.json").write_text(json.dumps(soak_meta), encoding="utf-8")

    full_res: dict[str, Any] = {
        "nonstream": {
            "300": {
                "direct": _make_target(300.0, 0.0, 0.0),
                "lumewarp": _make_target(300.0, 0.1, 0.08, cpu_avg=14.0, mem_max=180.0, mem_kind="pss"),
                "litellm": _make_target(299.9, 380.0, 560.0, cpu_avg=394.0, mem_max=5100.0, mem_kind="cgroup_anon"),
            },
            "1000": {
                "direct": _make_target(1000.0, 0.0, 0.0),
                "lumewarp": _make_target(999.9, 0.1, -0.05, cpu_avg=28.0, mem_max=175.0, mem_kind="pss"),
                "litellm": _make_target(
                    327.0, 10766.0, 20456.0, saturated=True, comparable=False,
                    cpu_avg=396.0, mem_max=5067.0, mem_kind="cgroup_anon",
                ),
            },
            "10000": {
                "direct": _make_target(9990.0, 0.0, 0.0),
                "lumewarp": _make_target(9990.0, 0.14, 0.36, cpu_avg=98.4, mem_max=195.0, mem_kind="pss"),
                "litellm": _make_target(
                    461.0, 19214.0, 28591.0, error_rate=0.386, saturated=True, comparable=False,
                    cpu_avg=391.0, mem_max=5069.0, mem_kind="cgroup_anon",
                ),
            },
        },
        "stream": {},
    }
    if messages:
        full_res["messages_nonstream"] = {
            "1000": {
                "direct": _make_target(1000.0, 0.0, 0.0),
                "lumewarp": _make_target(1000.0, 0.35, 0.06),
                "litellm": _make_target(193.0, 13973.0, 24501.0, saturated=True, comparable=False),
                "litellm-rust": _make_target(1000.0, 1.06, 5.37, mem_max=5654.0, mem_kind="cgroup_anon"),
            },
            "5000": {
                "direct": _make_target(4997.0, 0.0, 0.0),
                "lumewarp": _make_target(4997.0, -0.14, 0.01),
                "litellm": _make_target(196.0, 20978.0, 28822.0, error_rate=0.078, saturated=True, comparable=False),
                "litellm-rust": _make_target(466.0, 1123.0, 24607.0, saturated=True, comparable=False),
            },
        }
        full_res["messages_stream"] = {
            "100": {
                "lumewarp": {"rps": 377.0, "ttft_ms": {"p50": 51.4, "p99": 52.6}, "overhead_ms": {"ttft_p99": -0.13}},
                "litellm-rust": {"rps": 377.0, "ttft_ms": {"p50": 52.4, "p99": 59.5}, "overhead_ms": {"ttft_p99": 6.88}},
            }
        }
        full_res["messages"] = {
            "ran": True,
            "model": "claude-sonnet-4-5",
            "litellm_rust": {"env": "LITELLM_RUST_FIRST=true", "gateway_header": "rust", "port": 4202},
        }
    if embed_meta:
        full_res["meta"] = full_meta
    (full_dir / "results.json").write_text(json.dumps(full_res), encoding="utf-8")

    p50_res: dict[str, Any] = {
        "p50": {
            "rate": 100,
            "duration_secs": 600,
            "repetitions": 3,
            "latencies": {
                "0": {
                    "targets": {
                        "direct": _make_target(100.0, 0.0, 0.0),
                        "lumewarp": _make_target(100.0, 0.52, 0.89),
                        "litellm": _make_target(100.0, 7.22, 9.26),
                    }
                },
                "50": {
                    "targets": {
                        "direct": _make_target(100.0, 0.0, 0.0),
                        "lumewarp": _make_target(100.0, 0.44, 0.68),
                        "litellm": _make_target(100.0, 7.84, 14.56),
                    }
                },
            },
        }
    }
    if embed_meta:
        p50_res["meta"] = p50_meta
    (p50_dir / "results.json").write_text(json.dumps(p50_res), encoding="utf-8")

    soak_res: dict[str, Any] = {
        "soak": {
            "target": "lumewarp",
            "rate": 1000,
            "duration_secs": 3600,
            "rps": 1000.0,
            "error_rate": 0.0,
            "memory": {
                "kind": "pss" if soak_mem_col == "pss_kb" else "cgroup_anon",
                "start_mb": 8.6,
                "end_mb": 27.8,
                "max_mb": 28.3,
                "slope_mb_h": 4.27,
                "slope_last_75pct_mb_h": 3.4,
                "threshold_mb_h": 5.0,
                "flag": False,
            },
            "cpu": "soak/lumewarp.cpu.csv",
        }
    }
    if embed_meta:
        soak_res["meta"] = soak_meta
    (soak_dir / "results.json").write_text(json.dumps(soak_res), encoding="utf-8")

    csv_lines = [f"elapsed_s,cpu_pct,{soak_mem_col},nprocs,fd_count"]
    for sec in range(0, 3601, 10):
        kb = int((8.6 + (27.8 - 8.6) * (sec / 3600.0)) * 1024)
        csv_lines.append(f"{sec:.3f},16.00,{kb},2,590")
    (soak_dir / "soak" / "lumewarp.cpu.csv").write_text(
        "\n".join(csv_lines) + "\n", encoding="utf-8"
    )
    return full_dir, p50_dir, soak_dir


class ChartsTest(unittest.TestCase):
    def test_extract_pss_kb_and_mem_kb(self) -> None:
        for col, expected_kind in (("pss_kb", "pss"), ("mem_kb", "cgroup_anon")):
            with self.subTest(col=col):
                with tempfile.TemporaryDirectory(prefix="lumewarp-charts-test-") as tmp:
                    full_dir, p50_dir, soak_dir = _write_synthetic_run_dirs(
                        Path(tmp), soak_mem_col=col, embed_meta=(col == "pss_kb")
                    )
                    data = charts.extract_bench_data(full_dir, p50_dir, soak_dir)
                    self.assertEqual(data["meta"]["started_at"], "2026-11-30")
                    self.assertEqual(data["meta"]["machine"]["gateway_cores"], 4)
                    self.assertEqual(data["meta"]["litellm_version"], "1.111.0")
                    self.assertEqual(data["soak"]["memory"]["kind"], expected_kind)
                    # Downsampled to 30s over 3600s -> 121 points
                    self.assertEqual(len(data["soak"]["series"]), 121)
                    self.assertAlmostEqual(data["soak"]["series"][0][1], 8.6, places=1)
                    self.assertAlmostEqual(data["soak"]["series"][-1][1], 27.8, places=1)

    def test_render_xml_accessibility_floor_and_saturated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-charts-render-") as tmp:
            full_dir, p50_dir, soak_dir = _write_synthetic_run_dirs(Path(tmp))
            data = charts.extract_bench_data(full_dir, p50_dir, soak_dir)
            svgs = charts.render_all(data)
            self.assertEqual(len(svgs), 10)

            ns = {"svg": "http://www.w3.org/2000/svg"}
            for fname, content in svgs.items():
                root = ET.fromstring(content)
                self.assertEqual(root.attrib.get("role"), "img", fname)
                self.assertTrue(root.attrib.get("aria-labelledby"), fname)
                self.assertEqual(root.attrib.get("width"), "688", fname)
                self.assertIsNotNone(root.find("svg:title", ns), fname)
                self.assertIsNotNone(root.find("svg:desc", ns), fname)
                self.assertIn("v0.5.0 \u00b7 LiteLLM 1.111.0 \u00b7 2026-11-30 \u00b7 Test CPU X1, 4 gateway cores", content)

            # Negative overhead (-0.05) clamped to floor
            ov_svg = svgs["overhead-p99-light.svg"]
            self.assertIn("\u22640.01 ms", ov_svg)
            self.assertIn("saturated", ov_svg)
            # Hollow marker fill uses background color
            self.assertIn('fill="#ffffff" stroke="#b4690e"', ov_svg)

            # Throughput error annotation
            tp_svg = svgs["throughput-dark.svg"]
            self.assertIn("38.6% err", tp_svg)

            # Resources memory kind labels
            res_svg = svgs["resources-light.svg"]
            self.assertIn("PSS", res_svg)
            self.assertIn("anon", res_svg)

    def test_messages_extract_and_charts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-charts-messages-") as tmp:
            full_dir, p50_dir, soak_dir = _write_synthetic_run_dirs(Path(tmp), messages=True)
            data = charts.extract_bench_data(full_dir, p50_dir, soak_dir)
            self.assertEqual(sorted(data["messages_nonstream"]), ["1000", "5000"])
            self.assertEqual(
                sorted(data["messages_nonstream"]["5000"]),
                ["direct", "litellm", "litellm-rust", "lumewarp"],
            )
            self.assertEqual(data["messages_stream"]["100"]["litellm-rust"]["overhead_ms"]["ttft_p99"], 6.88)
            self.assertEqual(data["meta"]["messages"]["litellm_rust"]["gateway_header"], "rust")

            svgs = charts.render_all(data)
            self.assertEqual(len(svgs), 14)
            for theme in ("light", "dark"):
                ov = svgs[f"messages-overhead-p99-{theme}.svg"]
                ET.fromstring(ov)
                self.assertIn("LiteLLM Rust", ov)
                self.assertIn("5.37 ms", ov)
                self.assertIn("24.6 s", ov)
                tp = svgs[f"messages-throughput-{theme}.svg"]
                ET.fromstring(tp)
                self.assertIn("466", tp)
                self.assertIn("7.8% err", tp)
            # Rust on top of Lumewarp at 1000 RPS is not labelled twice.
            self.assertEqual(svgs["messages-throughput-light.svg"].count(">1,000<"), 1)

    def test_rust_label_goes_below_when_python_labels_sit_above_it(self) -> None:
        # Rust at ~1 s, Python saturated at ~24 s: a label above the Rust marker
        # would run into Python's value and "saturated" notes under its marker.
        with tempfile.TemporaryDirectory(prefix="lumewarp-charts-rustlabel-") as tmp:
            full_dir, p50_dir, soak_dir = _write_synthetic_run_dirs(Path(tmp), messages=True)
            data = charts.extract_bench_data(full_dir, p50_dir, soak_dir)
            rust = data["messages_nonstream"]["1000"]["litellm-rust"]
            rust["overhead_ms"]["p99"] = 1123.55
            root = ET.fromstring(charts.render_all(data)["messages-overhead-p99-light.svg"])
            texts = {"".join(t.itertext()): t for t in root.iter("{http://www.w3.org/2000/svg}text")}
            marker_y = None
            for poly in root.iter("{http://www.w3.org/2000/svg}polygon"):
                ys = [float(pt.split(",")[1]) for pt in poly.get("points", "").split()]
                xs = [float(pt.split(",")[0]) for pt in poly.get("points", "").split()]
                if abs(sum(xs) / len(xs) - float(texts["1.1 s"].get("x"))) < 0.5:
                    marker_y = sum(ys) / len(ys)
            self.assertIsNotNone(marker_y)
            self.assertGreater(float(texts["1.1 s"].get("y")), marker_y)

    def test_runs_without_messages_keep_their_shape(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-charts-nomessages-") as tmp:
            full_dir, p50_dir, soak_dir = _write_synthetic_run_dirs(Path(tmp))
            data = charts.extract_bench_data(full_dir, p50_dir, soak_dir)
            self.assertNotIn("messages_nonstream", data)
            self.assertNotIn("messages_stream", data)
            self.assertNotIn("messages", data["meta"])

    def test_cli_extract_render_and_check_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lumewarp-charts-cli-") as tmp:
            base = Path(tmp)
            full_dir, p50_dir, soak_dir = _write_synthetic_run_dirs(base)
            data_path = base / "data" / "bench.json"
            out_dir = base / "svgs"

            r1 = subprocess.run(
                [
                    sys.executable, "-I", str(SCRIPT_PATH), "extract",
                    "--full", str(full_dir), "--p50", str(p50_dir), "--soak", str(soak_dir),
                    "-o", str(data_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue(data_path.is_file())
            self.assertLess(data_path.stat().st_size, 50_000)

            r2 = subprocess.run(
                [
                    sys.executable, "-I", str(SCRIPT_PATH), "render",
                    "--data", str(data_path), "--out-dir", str(out_dir),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)

            # Positive --check
            r3 = subprocess.run(
                [
                    sys.executable, "-I", str(SCRIPT_PATH), "render",
                    "--data", str(data_path), "--out-dir", str(out_dir), "--check",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)

            # Negative --check on modified file
            mod_file = out_dir / "soak-memory-dark.svg"
            mod_file.write_text(mod_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            r4 = subprocess.run(
                [
                    sys.executable, "-I", str(SCRIPT_PATH), "render",
                    "--data", str(data_path), "--out-dir", str(out_dir), "--check",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r4.returncode, 1)
            self.assertIn("soak-memory-dark.svg", r4.stderr)

            # Negative --check on missing file
            mod_file.unlink()
            r5 = subprocess.run(
                [
                    sys.executable, "-I", str(SCRIPT_PATH), "render",
                    "--data", str(data_path), "--out-dir", str(out_dir), "--check",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r5.returncode, 1)
            self.assertIn("soak-memory-dark.svg (missing)", r5.stderr)

    def test_missing_input_exits_nonzero(self) -> None:
        r = subprocess.run(
            [sys.executable, "-I", str(SCRIPT_PATH), "render", "--data", "/nonexistent/bench.json"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("missing required file", r.stderr)


if __name__ == "__main__":
    unittest.main()
