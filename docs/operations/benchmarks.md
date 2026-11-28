# Benchmarks

The benchmark suite in [`bench/`](https://github.com/lumewarp/lumewarp/tree/main/bench)
measures the gateway and the control plane against a mock upstream, and — where a
profile includes it — against LiteLLM on the same machine. The flag and environment
reference, the result schema and the recorded workstation numbers are in
[`bench/README.md`](https://github.com/lumewarp/lumewarp/blob/main/bench/README.md);
this page maps the measurements to the question each one answers.

## What each part answers

| Question | Entry point | Shape |
| --- | --- | --- |
| Does a change regress the request path? | `run.sh --quick` / `--full` | A6 at 1000 RPS non-stream; `--full` adds 300/1k/5k/10k RPS and stream c=100/1000 |
| Is the fixed low-load cost small? | `run.sh --p50` | 100 RPS for 600 s, 3 repetitions, mock latency 0 and 50 ms; overhead p50 gate 0.1 ms |
| Does it hold 50,000 long SSE streams? | `run.sh --sse50k` | 50,000 streams over a 120 s ramp, held 600 s, four loopback source addresses |
| Does it leak? | `run.sh --soak` | 1000 RPS for 1 h; PSS/RSS and fd count at 1 Hz, last-75 % slope |
| How fast does a config version reach a gateway? | `config_propagation.py` | API write → compiler publish → gateway apply, 100 runs on small and 10k-key snapshots; p99 gate 2 s |
| What do optional features cost? | `feature_costs.py` | 1000 RPS × 30 s × 3; standalone baseline, native and WASM routers, response rewrite, CP mode with 1/10k keys, key/local and Redis limits |
| Did this change regress against another ref? | `ab.sh` + `compare.py` | two worktree builds, alternating runs, medians/ranges and a p99 regression mark |

All measurements use the mock in `bench/mock-upstream` and `oha` for fixed-rate
non-stream load (pinned 1.16 in the scripts); the stream profiles use `sse-bench`.
Every run writes `bench/results/<RUN_ID>/` with `results.json`, `summary.md` and
`meta.json`.

## Same resources for both gateways

A comparison is only meaningful when both sides ran on the same resources.

- `run.sh` derives disjoint CPU sets from the process affinity:
  `BENCH_CPUSET_GATEWAY` (4 CPUs by default), `BENCH_CPUSET_UPSTREAM` (2),
  `BENCH_CPUSET_DB` (1), `BENCH_CPUSET_CP` (1) and `BENCH_CPUSET_LOAD` (the
  rest). The mock runs on the upstream set, `oha`/`sse-bench` and the samplers
  on the load set, and every gateway under test on the gateway set. The control
  plane has its own core, separate from the database core it shares with
  LiteLLM's Postgres. Override the sets on a machine where those cores are not
  the right ones.
- LiteLLM runs with `--cpuset-cpus=<gateway set>` and `--num_workers` equal to
  the number of CPUs in that set; Lumewarp runs under `taskset -c <gateway set>`
  as well.
- The sets, CPU model, core count, total memory and kernel major.minor are
  hashed into `machine_fingerprint` in `meta.json`. The A/B comparison refuses a
  different fingerprint, CPU set or profile.
- The default layout needs 10 available CPUs. On a smaller machine (the 4-vCPU
  GitHub runner) `run.sh` logs a warning and disables pinning instead of
  failing; explicit sets that do not fit are refused.
- The benchmark never uses the user's development gateway on port 4000 or the
  development Postgres; it picks free ports (or `MOCK_PORT=9100`,
  `LUMEWARP_PORT=4100`, `LITELLM_PORT=4101`) and throwaway containers.

## LiteLLM modes

`BENCH_LITELLM_MODE` selects the counterpart:

- **`quickstart`** (default when LiteLLM runs) follows the LiteLLM Docker
  quickstart: the pinned image with a throwaway `postgres:16`, a random
  master/salt key, spend logging on and one virtual key. Lumewarp runs through
  `cp_harness.py` with its own control plane, Postgres, API key and usage
  verification, so both gateways exercise the key, limit and usage paths. Both
  databases sit on the db CPU set; the control plane has its own core. The
  LiteLLM container is paused while another target is measured and unpaused
  with a short settle before its own scenarios; after each LiteLLM scenario the
  harness waits (bounded and logged) for the spend queue to reach the expected
  row count. Its CPU column comes from `docker stats` samples; its memory cell
  stays empty because container PSS is not comparable.
- **`nodb`** runs `litellm[proxy]` through `uvx` with no database, no spend logs
  and no client auth (unless `BENCH_AUTH=1`) against the standalone Lumewarp
  YAML. `--sse50k` is always standalone/no-DB; `--p50`, `--soak` and any run
  with `BENCH_LITELLM=0` default to nodb/standalone unless quickstart is set
  explicitly. The mode is printed in `summary.md`.

CI runs only the existing quick benchmark in **nodb** mode: it sets
`BENCH_LITELLM_MODE=nodb`, so the 4-vCPU runner does not pull the LiteLLM image
or start the quickstart containers. These profiles add no new CI runner and no
new gate: the quick run keeps `ci_check.py`'s existing A6/saturation/error gate.
The 50,000-stream, soak, propagation and feature-cost profiles are local,
controlled-machine measurements.

## Running

Prerequisites are a Rust toolchain, `oha` 1.16 (or `OHA_BIN`), the built
`bench/mock-upstream` binary, and Docker plus `uv` for `quickstart`, the
control-plane harness and the feature-cost comparison. `--sse50k` additionally
needs a raised open-file limit (`2 × concurrency + 8192`, at least 1,048,576 in
practice), a wide `net.ipv4.ip_local_port_range` and `somaxconn` of at least
4096; the profile refuses or warns when those are wrong.

```bash
bench/scripts/run.sh --quick                 # A6, quickstart (Docker + Postgres)
BENCH_LITELLM_MODE=nodb bench/scripts/run.sh --quick
bench/scripts/run.sh --full                  # 300/1k/5k/10k RPS + stream
bench/scripts/run.sh --p50                   # low-load p50, standalone/LiteLLM off
bench/scripts/run.sh --sse50k                # 50k long streams, standalone
bench/scripts/run.sh --soak                  # 1 h fixed rate, memory/fd slope

python3 bench/scripts/config_propagation.py --runs 100 --fixture both
python3 bench/scripts/feature_costs.py --duration 15 --repeat 1
```

`run.sh` builds the release gateway and mock by default; `--no-build` assumes
they exist. `ci_check.py` applies the CI gate to any run directory:

```bash
python3 bench/scripts/ci_check.py --results-dir bench/results/<RUN_ID>
```

## Reading a result

- **A6** (`results.json.a6`, `summary.md`): the non-stream p99 overhead at
  1000 RPS, the LiteLLM ratio, saturation and the pass reasons. `ci_check.py`
  hard-fails saturation/errors and the 5 ms absolute ceiling; the 1 ms and
  ratio ≤ 20 % A6 thresholds are warnings on GitHub runners.
- **p50** (`results.json.p50`): per mock-latency group, the p50/p90/p99 latency
  and overhead. The p50 gate is 0.1 ms; `ci_check.py` reports it and only fails
  with `--strict-p50`.
- **sse50k** (`results.json.sse50k`): peak established streams (2xx
  `text/event-stream`), peak in-flight attempts, errors by kind, steady-probe
  TTFT, total percentiles per phase, peak PSS, fd count and throughput. `steady
  ttft` comes from short probe streams opened at `SSE50K_PROBE_RPS` during the
  hold, so it measures TTFT at full concurrency; the ramp/steady/drain phases are
  separate and the steady RPS excludes the drain. A run is flagged when it
  errors, never establishes the requested concurrency, or exceeds 2 GiB PSS.
- **soak** (`results.json.soak`): start/end/max memory and least-squares slopes
  over the whole run and the last 75 %; the last-75 % slope flags above
  `BENCH_SOAK_MAX_SLOPE_MB_H` (5 MB/h).
- **propagation** (`propagation.json`): for each mutation, `total_ms`,
  `write_to_publish_ms` and `publish_to_apply_ms`, with p50/p90/p99 per fixture.
  The gateway metric is polled every 5 ms in its own thread from t0; the publish
  time is the new version row's `created_at` (one read after apply). Percentiles
  are nearest-rank, so with 20–50 runs p99 is the largest sample and 100 runs is
  the default. The gate is total p99 < 2000 ms; `--strict` makes a failure
  non-zero.
- **feature costs** (`feature_costs.json`): p50/p99, RPS, CPU and PSS per
  variant, each Δ against its `reference` (native vs baseline, WASM vs native,
  10k keys vs one key, Redis limits vs the same key limit without Redis, …) as
  a difference of medians, because repetitions are not interleaved. A non-zero
  `lumewarp_shared_limits_fallback` read after the load flags the shared-limits
  row.
- **meta** (`meta.json`): `schema_version`, cpusets, `machine_fingerprint`,
  governor, nofile, port range, kernel and binary hashes. Compare it before
  comparing numbers.

## A/B two refs

`ab.sh` builds two git refs into separate worktrees under a scratch directory
and alternates `run.sh --no-build` runs (A, B, A, B, …) with the same ports and
CPU sets. It defaults to `BENCH_LITELLM=0` and `BENCH_LITELLM_MODE=nodb`, so the
A/B measures the standalone gateway; pass another profile such as `--quick` or
`--full` after the refs. `.`/`WORKTREE` means this checkout, including
uncommitted changes; other refs are detached worktrees. Run directories are
`ab-<label>-<n>`, and each carries `ab-build.json` with the ref, commit and
binary sha.

```bash
AB_REPEAT=1 bench/scripts/ab.sh main . --quick
AB_REPEAT=3 bench/scripts/ab.sh v0.5.0 HEAD --full
```

The script ends with `compare.py`, which prints per-scenario medians and
min–max ranges for overhead p50/p99, RPS, CPU and memory, plus the `sse50k`
and `soak` fields when present. Δ is B − A and Δ% is relative to A; a p99 delta
is marked as a regression only when it is above +10 % and more than +0.1 ms
(it does not fail the command). The comparison refuses a different
`machine_fingerprint`, CPU set or profile;
`--force` only warns. `--json` prints the structured comparison. Pass
`AB_REPEAT` for the number of pairs (default 3), `AB_DIR` for the scratch
directory, and `RESULTS_DIR` to keep the run directories somewhere else. The
worktrees, servers and scratch directory are removed on exit.

## Baseline

The P0 baseline numbers belong in this table; they are recorded from the
`bench/` run artifacts, not from a separate production measurement. Until that
run is published, this row is a placeholder:

| Measure | Target | Baseline |
| --- | --- | --- |
| A6, p50, sse50k, soak, config propagation, feature costs | This installation's hardware | Pending P0 baseline |
