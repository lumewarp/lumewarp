# Benchmarks

The benchmark suite in [`bench/`](https://github.com/lumewarp/lumewarp/tree/main/bench)
measures the gateway and the control plane against a mock upstream, and — where a
profile includes it — against LiteLLM on the same machine. The flag and environment
reference and the result schema are in
[`bench/README.md`](https://github.com/lumewarp/lumewarp/blob/main/bench/README.md);
this page maps the measurements to the question each one answers.

## Headline numbers

From the baseline on the 12-thread Ryzen 5 5500GT described under [Baseline](#baseline),
in Docker mode (not a target for other hardware):

| Measure | Result |
| --- | --- |
| Non-stream, 10,000 RPS, four cores | 9,990 rps, 0 errors, p99 overhead 2.77 ms |
| Same four cores, LiteLLM offered 10,000 RPS | 309 rps, 29.2% errors, saturated |
| Stream, 1,000 concurrent | 3,680 rps, 0 errors, TTFT overhead p99 2.37 ms |
| `/v1/messages`, 1,000 RPS: Lumewarp / LiteLLM Rust gateway | p99 overhead 0.12 ms / 1.1 s, both 1,000 rps |
| 50,000 held SSE streams | 50,000 open, 0 errors, 1,878 MiB anon, steady TTFT p50 51.7 ms |
| 1 h soak at 1,000 RPS | last-75% slope 4.76 MB/h, 0 errors |
| Config propagation p99, small / 10k keys | 243 / 1,080 ms |
| Overhead p50 at 100 RPS, mock 0 / 50 ms | 0.19 / 0.24 ms (the 0.1 ms gate is not met on this host) |

<BenchChart name="overhead-p99" alt="p99 latency overhead from 300 to 10,000 RPS: Lumewarp rises from 0.12 ms to 2.77 ms, while LiteLLM saturates at 9.9 s at 300 RPS and 23.6 to 29.0 s from 1,000 RPS on." caption="p99 latency overhead above the direct mock at 300–10,000 RPS (median of three repetitions). Values at or below 0.01 ms are clamped to the 0.01 ms floor; saturated LiteLLM points are marked." />

The rest of this page explains each profile, how to run it, and how to read and compare
results.

## What each part answers

| Question | Entry point | Shape |
| --- | --- | --- |
| Does a change regress the request path? | `run.sh --quick` / `--full` | A6 at 1000 RPS non-stream; `--full` adds 300/1k/5k/10k RPS and stream c=100/1000 |
| Is the fixed low-load cost small? | `run.sh --p50` | 100 RPS for 600 s, 3 repetitions, mock latency 0 and 50 ms; overhead p50 gate 0.1 ms |
| How does LiteLLM's Rust gateway compare? | `run.sh --quick` / `--full` (quickstart, `BENCH_MESSAGES=1` by default) | `POST /v1/messages` non-stream and stream on direct, Lumewarp, LiteLLM and LiteLLM with `LITELLM_RUST_FIRST=true`; reported, not gated |
| Does it hold 50,000 long SSE streams? | `run.sh --sse50k` | 50,000 streams over a 120 s ramp, held 600 s, four loopback source addresses |
| Does it leak? | `run.sh --soak` | 1000 RPS for 1 h; memory (PSS, or `anon` for a container) and fd count at 1 Hz, last-75 % slope |
| How fast does a config version reach a gateway? | `config_propagation.py` | API write → compiler publish → gateway apply, 100 runs on small and 10k-key snapshots; p99 gate 2 s |
| What do optional features cost? | `feature_costs.py` | 1000 RPS × 30 s × 3; standalone baseline, native and WASM routers, response rewrite, CP mode with 1/10k keys, key/local and Redis limits |
| Did this change regress against another ref? | `ab.sh` + `compare.py` | two worktree builds, alternating runs, medians/ranges and a p99 regression mark |

All measurements use the mock in `bench/mock-upstream` and `oha` for fixed-rate
non-stream load (pinned 1.16 in the scripts); the stream profiles use `sse-bench`.
Every run writes `bench/results/<RUN_ID>/` with `results.json`, `summary.md` and
`meta.json`.

## Host, container or Docker runtime

`BENCH_RUNTIME` selects how Lumewarp runs in a local checkout: `host` (the
default, and what CI uses) or `container`. Docker mode runs the whole bench in
containers; its results record `config.runtime = docker`.

- **`host`**: the release binary (`LUMEWARP_BIN`), standalone or through
  `cp_harness.py` with the control plane run by `uv`; nodb LiteLLM runs from
  `uvx`. Host processes are sampled from `/proc` by `proc_sampler.py`: CPU, PSS
  and the fd count.
- **`container`**: the standalone gateway runs from the gateway image;
  quickstart runs the control plane, its migration and the gateway as containers
  through `cp_harness.py --runtime container --gateway-image --cp-image`; nodb
  LiteLLM runs the pinned LiteLLM image without a database. The mock and the
  load generators stay on the host.
- **`docker`**: the fully containerized bench started by `docker-bench.sh`: the
  runner container runs `run.sh`, the mock, `oha`, `sse-bench` and the samplers,
  and starts the gateway, control plane, LiteLLM and Postgres as sibling
  containers. See [Docker mode](#docker-mode).

LiteLLM quickstart is a container in all three runtimes. Every container target is
sampled by `cgroup_sampler.py` from its cgroup v2 files: CPU from `cpu.stat`
and memory as `anon` from `memory.stat`, the processes' memory without page
cache. `memory.current` is recorded in the CSV as well. There is no fd count
for a container.

Containers run with `--network host`, so ports and URLs are the same as on the
host. A gateway container gets the gateway CPU set (`--cpuset-cpus`) and
`--ulimit nofile=1048576:1048576`; the Lumewarp gateway runs as the invoking
user (`--user <uid>:<gid>`) so it can read its mounted config and write its
state directory. The control plane and its migration get the cp CPU set.

The images come from three variables:

- `LUMEWARP_GATEWAY_IMAGE` and `LUMEWARP_CP_IMAGE` name them; a named image is
  pulled when it is not present.
- `LUMEWARP_IMAGE_VERSION=<v>` selects `ghcr.io/lumewarp/lumewarp-gateway:<v>`
  and `ghcr.io/lumewarp/lumewarp-control-plane:<v>`. An explicit `*_IMAGE`
  wins.
- With none of them set, `run.sh` builds both Dockerfiles from the tree as
  `lumewarp-bench/gateway:<short sha>[-dirty-<hash>]` and
  `lumewarp-bench/control-plane:<short sha>[-dirty-<hash>]`, where the hash
  covers modified and untracked files. With `--no-build` those tags must
  already exist.

The container runtime needs Linux with cgroup v2 and a reachable Docker daemon.
`feature_costs.py` reads the same variables (it pulls but never builds), and
`ab.sh` refuses `BENCH_RUNTIME=container`.

Host, container and Docker results are not comparable: PSS and `anon` count
different memory, and the processes run differently. `meta.json` (schema 3)
records `config.runtime`, and in the container and Docker runtimes the gateway
and control-plane images with their digests in place of `binaries.lumewarp`.
`compare.py` refuses runs of different runtimes unless `--force` is passed.

## Docker mode

Docker mode runs the whole bench in containers. The host needs only bash, git
and Docker Engine on Linux (cgroup v2); Rust, uv, `oha` and Python stay inside
the images. Nothing is published: the images are built locally from the clone.

`bench/scripts/docker-bench.sh prepare` runs the preflight and builds three
images from the tree: `lumewarp-bench/gateway:<tag>`,
`lumewarp-bench/control-plane:<tag>` and `lumewarp-bench/runner:<tag>`, where
`<tag>` is the short commit sha, with `-dirty-<hash>` when the working tree has
changes. It pulls the pinned LiteLLM 1.115.0 image and `postgres:16` as well.
The first `prepare` takes a while (the Rust gateway and control plane compile
inside their images). `prepare --check` runs only the preflight, and
`--with-plugins` (or `WITH_PLUGINS=1`) builds the `cheapest-first` router WASM
plugin into the runner image, which `BENCH_POLICY=cheapest-first` needs.

The preflight refuses anything except native Docker Engine on Linux with cgroup
v2: macOS and Windows, Docker Desktop, OrbStack, Rancher Desktop, Colima, a
remote daemon, and a daemon whose container cgroups are not visible under
`/sys/fs/cgroup` (it starts a short-lived probe container to check).

The three commands are:

```bash
bench/scripts/docker-bench.sh prepare [--check] [--with-plugins]
bench/scripts/docker-bench.sh run [run.sh args...]      # e.g. run --quick
bench/scripts/docker-bench.sh pack [RUN_ID]             # tar.gz of the run dir
```

`run` starts the runner image with `--network host --pid host --cgroupns host`,
the Docker socket, `/sys/fs/cgroup` read-only and a shared directory mounted at
the identical path on host and runner (`BENCH_SHARED_DIR`, default
`/var/tmp/lumewarp-bench`). The identical path is required because sibling
containers started through the host Docker daemon resolve bind mounts on the
host. The wrapper writes a `.host-marker` nonce and `run.sh` checks it, so a run
whose shared directory is not the host mount stops at startup. `run.sh` forces
`BENCH_RUNTIME=container` internally, uses the images built by `prepare` (it
does not build anything inside the runner), takes the host CPU count and CPU
sets from the wrapper, and records `config.runtime = docker` in `meta.json`.
Results land under `$BENCH_SHARED_DIR/results/<RUN_ID>`; `pack` archives one
run directory into `lumewarp-bench-<RUN_ID>.tar.gz` in the current directory.
`shell` opens a shell in the runner image for debugging.

The runner container has the host's Docker socket, host PID namespace, host
cgroup filesystem and host network: it can control the host Docker daemon and is
effectively root on the host. Run it only on a dedicated bench machine.

Docker mode is a separate runtime: its numbers are not comparable with `host` or
`container` runs (the mock, `oha` and the load generator run in a container
too), and `compare.py` refuses to mix the runtimes.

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
- A LiteLLM container runs with `--cpuset-cpus=<gateway set>` (uvx LiteLLM
  under `taskset`) and `--num_workers` equal to the number of CPUs in that set.
  A host Lumewarp runs under `taskset -c <gateway set>`, a Lumewarp container
  with `--cpuset-cpus=<gateway set>`.
- The sets, CPU model, core count, total memory and kernel major.minor are
  hashed into `machine_fingerprint` in `meta.json`. The A/B comparison refuses a
  different fingerprint, CPU set, profile or runtime.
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
  row count. Its CPU and memory come from its cgroup; `summary.md` shows the
  memory as `anon`, for example `4797.6 (anon)`, next to Lumewarp's PSS in the
  host runtime.
- **`nodb`** runs `litellm[proxy]` through `uvx` (in the container runtime, the
  pinned image without a database) with no database, no spend logs and no
  client auth (unless `BENCH_AUTH=1`) against the standalone Lumewarp YAML. `--sse50k` is always standalone/no-DB; `--p50`, `--soak` and any run
  with `BENCH_LITELLM=0` default to nodb/standalone unless quickstart is set
  explicitly. The mode is printed in `summary.md`.

### LiteLLM's Rust gateway

With `LITELLM_RUST_FIRST=true`, LiteLLM 1.115.0 answers `POST /v1/messages` for
Claude models on the Anthropic provider in Rust and forwards everything else,
`/chat/completions` included, to its Python workers. In quickstart mode `--quick`
and `--full` therefore add `/v1/messages` scenarios (`BENCH_MESSAGES`, on by
default there, off in nodb) with a fourth target, `litellm-rust`: the same image
and quickstart setup on `LITELLM_RUST_PORT` (4002) with
`bench/litellm/config-rust.yaml`, its own database and virtual key. Lumewarp
serves the same model name from a `vllm` upstream, which receives `/v1/messages`
unchanged.

The Rust config differs from the quickstart one only where LiteLLM requires it:
without `turn_off_message_logging` and `disable_error_logs`, and with
`num_retries` under `router_settings`; each of those settings otherwise sends
every request to Python. The run stops unless `litellm-rust` answers with
`x-litellm-gateway: rust` before the load and after it. Its spend rows are
counted like LiteLLM's, and it is paused while any other target is measured.

`summary.md` reports the scenarios in their own "Messages non-stream" and
"Messages stream" sections (rates and concurrencies follow `RATES` and
`STREAM_CONCURRENCIES` unless `MESSAGES_RATES` or
`MESSAGES_STREAM_CONCURRENCIES` are set). They are informational: A6 and the
CI gate read only the chat rows.

CI runs only the existing quick benchmark, in the host runtime and **nodb** mode: it sets
`BENCH_LITELLM_MODE=nodb`, so the 4-vCPU runner does not pull the LiteLLM image
or start the quickstart containers. These profiles add no new CI runner and no
new gate: the quick run keeps `ci_check.py`'s existing A6/saturation/error gate.
The 50,000-stream, soak, propagation and feature-cost profiles are local,
controlled-machine measurements.

## Running

Prerequisites for a local checkout are Python ≥ 3.10 (stdlib only, for the
bench scripts), a Rust toolchain, `oha` 1.16 (or `OHA_BIN`), the built
`bench/mock-upstream` binary, and Docker plus `uv` for `quickstart`, the
control-plane harness and the feature-cost comparison. The container runtime
needs Docker and cgroup v2 instead of `uv`; Docker mode needs only bash, git and
Docker Engine on Linux (see [Docker mode](#docker-mode)). `--sse50k` additionally
needs a raised open-file limit (`2 × concurrency + 8192`, at least 1,048,576 in
practice), a wide `net.ipv4.ip_local_port_range` and `somaxconn` of at least
4096; the profile refuses or warns when those are wrong. In the container
runtime the gateway gets its fd limit from `--ulimit`, and the shell needs
`concurrency + 8192` for the load generator.

```bash
bench/scripts/run.sh --quick                 # A6, quickstart (Docker + Postgres)
BENCH_LITELLM_MODE=nodb bench/scripts/run.sh --quick
bench/scripts/run.sh --full                  # 300/1k/5k/10k RPS + stream
bench/scripts/run.sh --p50                   # low-load p50, standalone/LiteLLM off
bench/scripts/run.sh --sse50k                # 50k long streams, standalone
bench/scripts/run.sh --soak                  # 1 h fixed rate, memory/fd slope

python3 bench/scripts/config_propagation.py --runs 100 --fixture both
python3 bench/scripts/feature_costs.py --duration 15 --repeat 1

# Container runtime: images built from the tree, nodb LiteLLM as a container
BENCH_RUNTIME=container BENCH_LITELLM_MODE=nodb bench/scripts/run.sh --quick
# Container runtime with released images
BENCH_RUNTIME=container LUMEWARP_IMAGE_VERSION=0.5.0 bench/scripts/run.sh --quick

# Docker mode: every process in containers, host needs only Linux Docker Engine
bench/scripts/docker-bench.sh prepare
bench/scripts/docker-bench.sh run --quick
bench/scripts/docker-bench.sh pack
```

`run.sh` builds the release gateway and mock by default (in the container
runtime, the mock and the `lumewarp-bench/*` images); `--no-build` assumes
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
  TTFT, total percentiles per phase, peak memory (PSS, or `anon` in the
  container runtime), fd count (host runtime only) and throughput. `steady
  ttft` comes from short probe streams opened at `SSE50K_PROBE_RPS` during the
  hold, so it measures TTFT at full concurrency; the ramp/steady/drain phases are
  separate and the steady RPS excludes the drain. A run is flagged when it
  errors, never establishes the requested concurrency, or exceeds 2 GiB of PSS
  or `anon`.
- **soak** (`results.json.soak`): start/end/max memory and least-squares slopes
  over the whole run and the last 75 %; the last-75 % slope flags above
  `BENCH_SOAK_MAX_SLOPE_MB_H` (5 MB/h). The slope applies to `anon` in the
  container runtime, where the fd columns are `n/a`.
- **propagation** (`propagation.json`): for each mutation, `total_ms`,
  `write_to_publish_ms` and `publish_to_apply_ms`, with p50/p90/p99 per fixture.
  The gateway metric is polled every 5 ms in its own thread from t0; the publish
  time is the new version row's `created_at` (one read after apply). Percentiles
  are nearest-rank, so with 20–50 runs p99 is the largest sample and 100 runs is
  the default. The gate is total p99 < 2000 ms; `--strict` makes a failure
  non-zero.
- **feature costs** (`feature_costs.json`): p50/p99, RPS, CPU and memory (PSS,
  or `anon` in the container runtime) per variant, each Δ against its `reference` (native vs baseline, WASM vs native,
  10k keys vs one key, Redis limits vs the same key limit without Redis, …) as
  a difference of medians, because repetitions are not interleaved. A non-zero
  `lumewarp_shared_limits_fallback` read after the load flags the shared-limits
  row.
- **meta** (`meta.json`): `schema_version`, `config.runtime`, cpusets,
  `machine_fingerprint`, governor, nofile, port range, kernel, `machine.nproc`
  (the host CPU count; `machine.affinity_cpus` equals it on a host and is smaller
  inside a cpuset-restricted container), git info, and binary hashes or, in the
  container and Docker runtimes, image digests. Compare it before comparing
  numbers.

## Charts

The charts on this page are generated from the committed data file
`docs/public/charts/data/bench.json`, which holds the numbers extracted from the
three baseline runs (`20261225T073354Z`, `20261225T091332Z`,
`20261225T121420Z`; the run directories themselves stay on the bench machine). `bench/scripts/charts.py` (Python ≥ 3.10, stdlib only) writes
the data and renders each chart as a light and a dark SVG under
`docs/public/charts/` (`<name>-light.svg`, `<name>-dark.svg`). A full run with
the `/v1/messages` scenarios also yields `messages-overhead-p99` and
`messages-throughput`, which add LiteLLM's Rust gateway.

```bash
# Extract the compact data from the run directories
python3 bench/scripts/charts.py extract \
  --full /var/tmp/lumewarp-bench/results/20261225T073354Z \
  --p50 /var/tmp/lumewarp-bench/results/20261225T091332Z \
  --soak /var/tmp/lumewarp-bench/results/20261225T121420Z
# Render the light and dark SVGs from bench.json
python3 bench/scripts/charts.py render
# Verify the committed SVGs match bench.json without writing
python3 bench/scripts/charts.py render --check
# Self-test on synthetic fixture data
python3 bench/scripts/charts.py --selftest
```

`render` is deterministic; `render --check` exits non-zero when a committed SVG
is missing or differs from the freshly rendered output. CI runs
`charts.py --selftest` and `charts.py render --check`, so a change to `bench.json`
or the renderer needs the re-rendered SVGs committed with it. The manual embeds
the charts with the `BenchChart` component, which selects the dark or light file
from the site theme and resolves the path with `withBase`.

## A/B two refs

`ab.sh` builds two git refs into separate worktrees under a scratch directory
and alternates `run.sh --no-build` runs (A, B, A, B, …) with the same ports and
CPU sets. It defaults to `BENCH_LITELLM=0` and `BENCH_LITELLM_MODE=nodb`, so the
A/B measures the standalone gateway; pass another profile such as `--quick` or
`--full` after the refs. `.`/`WORKTREE` means this checkout, including
uncommitted changes; other refs are detached worktrees. Run directories are
`ab-<label>-<n>`, and each carries `ab-build.json` with the ref, commit and
binary sha. It compares host binaries only and stops when
`BENCH_RUNTIME=container`.

```bash
AB_REPEAT=1 bench/scripts/ab.sh main . --quick
AB_REPEAT=3 bench/scripts/ab.sh v0.5.0 HEAD --full
```

The script ends with `compare.py`, which prints per-scenario medians and
min–max ranges for overhead p50/p99, RPS, CPU and memory, plus the `sse50k`
and `soak` fields when present. Δ is B − A and Δ% is relative to A; a p99 delta
is marked as a regression only when it is above +10 % and more than +0.1 ms
(it does not fail the command). The comparison refuses a different
`machine_fingerprint`, CPU set, profile or runtime;
`--force` only warns. `--json` prints the structured comparison. Pass
`AB_REPEAT` for the number of pairs (default 3), `AB_DIR` for the scratch
directory, and `RESULTS_DIR` to keep the run directories somewhere else. The
worktrees, servers and scratch directory are removed on exit.

## Baseline

The baseline was recorded on 2026-12-25 at `v0.6.1-6-g65ab583` with LiteLLM
1.115.0. The machine is not a dedicated bench host: a 12-thread AMD Ryzen 5
5500GT with 17.4 GiB of memory on Debian 12 (kernel 6.12, `amd-pstate-epp` with
the `performance` governor, fingerprint `a892a216a9d4`), which runs other
services as well, with the default CPU sets (gateway 0-3, upstream 4-5, db 6,
control plane 7, load 8-11). `--full`, `--p50`, `--soak` and `--sse50k` ran in
Docker mode; config propagation and feature costs ran in the container runtime
with the images that `docker-bench.sh prepare` built from the same commit. Treat
these numbers as this machine's reference rather than a target for other
hardware.

### Lumewarp and LiteLLM

Both gateways had the same four cores (0-3), LiteLLM with 4 workers in
quickstart mode with its own Postgres and Lumewarp in control-plane mode, both
with client keys, against the same mock upstream (50 ms unless a row says
otherwise). Overhead is the latency through the gateway minus the latency direct
to the mock at the same offered load, the median of three repetitions. The
100 RPS rows come from one `--p50` run with `BENCH_LITELLM=1` (standalone
Lumewarp and nodb LiteLLM, no client auth). Memory is the container's `anon`.

| Measure | Lumewarp | LiteLLM |
| --- | --- | --- |
| Non-stream, 300 RPS: achieved rps, errors, overhead p99 | 300, 0%, 0.12 ms | 205, 0%, 9.9 s (saturated) |
| Non-stream, 1000 RPS (A6): achieved rps, errors, overhead p99 | 1000, 0%, 0.32 ms | 220, 0%, 23.6 s (saturated) |
| Non-stream, 5000 RPS: achieved rps, errors, overhead p99 | 4998, 0%, 1.02 ms | 195, 8.8%, 28.8 s (saturated) |
| Non-stream, 10000 RPS: achieved rps, errors, overhead p99 | 9990, 0%, 2.77 ms | 309, 29.2%, 29.0 s (saturated) |
| Stream, 1000 concurrent: rps, errors, TTFT overhead p99 | 3680, 0%, 2.37 ms | 105, 0%, 12.2 s |
| CPU at its highest load (of one core) | about 85% at 10000 RPS | about 390%, every core busy from 300 RPS |
| Memory | about 200 MiB | about 4.2 GiB |
| Overhead p50 at 100 RPS, mock 0 / 50 ms | 0.19 / 0.24 ms | 10.99 / 12.13 ms |
| Overhead p99 at 100 RPS, mock 0 / 50 ms | 0.23 / 0.30 ms | 19.81 / 22.78 ms |

A6 passes: Lumewarp's overhead p99 at 1000 RPS is 0.32 ms (0.27 to 0.40 ms
across the repetitions), and LiteLLM cannot hold 300 RPS on four cores. Above
1000 RPS Lumewarp's p99 overhead passes 1 ms on this machine (1.02 ms at 5000,
2.77 ms at 10000 RPS, where the gateway uses about 85% of one core). The p50
gate (< 0.1 ms at 100 RPS) is not met here either, and the low-load cause has
not been established yet.

<BenchChart name="throughput" alt="Achieved throughput vs offered load from 300 to 10,000 RPS: Lumewarp reaches 9,990 RPS with 0 errors at 10,000 RPS, while LiteLLM reaches 309 RPS with 29.2% errors." caption="Achieved RPS against offered load. Lumewarp holds the offered rate through 10,000 RPS; LiteLLM saturates below 300 RPS and serves 195–309 RPS at the higher offered rates." />

<BenchChart name="low-load" alt="Low-load latency overhead at 100 RPS: with a 0 ms mock, Lumewarp p50 0.19 ms and p99 0.23 ms against LiteLLM p50 10.99 ms and p99 19.81 ms; with a 50 ms mock, Lumewarp p50 0.24 ms and p99 0.30 ms against LiteLLM p50 12.13 ms and p99 22.78 ms." caption="Latency overhead at 100 RPS over 600 s with mock latency 0 ms and 50 ms. The p50 gate (0.1 ms) is not met on this host." />

<BenchChart name="resources" alt="Resource usage at peak sustained load: Lumewarp 84.8% of one core and 200 MiB anon at 10,000 RPS; LiteLLM 391.3% of one core and 4,185 MiB anon at 300 RPS." caption="Gateway CPU (average percent of one core) and peak memory at each gateway's highest sustained offered load: Lumewarp at 10,000 RPS, LiteLLM at 300 RPS. Container memory is the cgroup's anon; host memory is PSS." />

### `/v1/messages` and LiteLLM's Rust gateway

The same full run measured `POST /v1/messages` on Lumewarp (passed through to a
`vllm` upstream), LiteLLM on Python and the same LiteLLM image with
`LITELLM_RUST_FIRST=true`, where its Rust gateway answers (checked by the
`x-litellm-gateway: rust` response header). These rows are informational and
not part of A6. The Rust gateway had the same four cores.

| Measure | Lumewarp | LiteLLM Rust | LiteLLM Python |
| --- | --- | --- | --- |
| Non-stream, 300 RPS: rps, overhead p99 | 300, 0.06 ms | 300, 2.33 ms | 209, 9.4 s (saturated) |
| Non-stream, 1000 RPS: rps, overhead p99 | 1000, 0.12 ms | 1000, 1.1 s | 204, 24.1 s (saturated) |
| Non-stream, 5000 RPS: rps, errors | 4998, 0% | 467, 0% (saturated) | 198, 5.2% (saturated) |
| Non-stream, 10000 RPS: rps, errors | 9990, 0% | 572, 9.2% (saturated) | 348, 24.0% (saturated) |
| Stream, 100 concurrent: TTFT overhead p99 | below noise (−0.13 ms) | 10.4 ms | 20.7 s |
| Stream, 1000 concurrent: rps, TTFT overhead p99 | 3669, 4.80 ms | 1185, 388 ms | 128, 9.5 s |
| Memory | about 200 MiB | about 4.3 to 4.7 GiB | about 3.4 to 4.0 GiB |

The Rust gateway holds 1000 RPS but not steadily: its overhead p99 there was
0.85 to 2.66 s across the three repetitions, and it serves about 470 to
570 RPS when offered more. In the non-stream scenarios it averaged about 140% of one core of
the 400% its four cores allow.

<BenchChart name="messages-overhead-p99" alt="p99 latency overhead of POST /v1/messages from 300 to 10,000 RPS: Lumewarp stays at or below 0.47 ms; LiteLLM's Rust gateway is 2.33 ms at 300 RPS, 1.1 s at 1,000 RPS and saturates at 24.7 to 26.3 s; LiteLLM on Python saturates at 9.4 to 28.9 s." caption="p99 latency overhead of POST /v1/messages above the direct mock (median of three repetitions). Values at or below 0.01 ms are clamped to the 0.01 ms floor; hollow markers are saturated." />

<BenchChart name="messages-throughput" alt="Achieved throughput of POST /v1/messages vs offered load: Lumewarp reaches 9,990 RPS at 10,000 RPS; LiteLLM's Rust gateway holds 1,000 RPS and then serves 467 and 572 RPS; LiteLLM on Python serves 198 to 348 RPS." caption="Achieved RPS of POST /v1/messages against offered load, with error rates above 1%." />

### Lumewarp only

These profiles have no LiteLLM counterpart: `--sse50k` and `--soak` run
Lumewarp only, and config propagation and feature costs measure Lumewarp's own
control plane and features. Memory is the container's `anon`.

| Measure | Result | Runtime | Gate |
| --- | --- | --- | --- |
| 50k held SSE streams | 50,000 open, 0 errors, 1878 MiB, steady TTFT p50 51.7 ms | Docker mode | pass (< 2 GiB) |
| Soak, 1000 RPS for 1 h | 14.0 to 21.0 MiB, last-75% slope 4.76 MB/h, 0 errors | Docker mode | pass (< 5 MB/h) |
| Config propagation p99, small / 10k keys | 243 / 1080 ms | container | pass (< 2000 ms) |
| Feature costs at 1000 RPS, largest Δp99 | 0.06 ms | container | informational |

The soak's memory is flat except for one step of about 2 MiB at 36 minutes,
which accounts for most of its slope. In the 10k-key propagation runs most of
the time is publish to apply (p99 907 ms), the gateway taking in the larger
snapshot. In the feature-cost runs, the control-plane variants (key auth and
usage) raise gateway CPU from about 8.5% to about 15% of one core at 1000 RPS
with no measurable latency difference; the WASM router and the WASM guardrail
each add about 12 to 14 MiB of memory, and the guardrail about 3% of one core.

<BenchChart name="soak-memory" alt="Lumewarp anon memory over a 60-minute soak at 1,000 RPS: 14.0 MiB at start, 21.0 MiB at end, maximum 21.4 MiB, last-75% slope 4.76 MB/h." caption="Lumewarp anon memory across the 60-minute soak at 1,000 RPS, downsampled to 30 s; last-75% slope 4.76 MB/h against the 5 MB/h gate, with 0% errors." />
