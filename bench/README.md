# bench

Compares gateway overhead of Lumewarp vs LiteLLM on the same machine (the
gate: Lumewarp p99 overhead clearly below LiteLLM's).

- `mock-upstream/` — Rust mock upstream with fixed latency and SSE streaming,
  plus `sse-bench` (concurrent SSE clients).
- `Dockerfile` — runner image for Docker mode: mock-upstream, sse-bench, oha
  1.16, python3, the Docker CLI and the bench scripts.
- `scripts/docker-bench.sh` — host-side wrapper for Docker mode (`prepare`,
  `run`, `pack`, `shell`); needs only bash, git and Docker Engine on Linux.
- `scripts/run.sh` — the benchmark driver: builds release binaries (or, with
  `BENCH_RUNTIME=container`, the gateway and control-plane images), starts mock /
  Lumewarp / LiteLLM, runs the load, samples CPU and memory, aggregates results.
- `scripts/cp_harness.py` — throwaway control-plane stack (Postgres, control
  plane and a CP-mode gateway with a real key and usage reporting) used by the
  default quickstart mode, as host processes or containers.
- `scripts/proc_sampler.py` — 1 Hz CPU, PSS and fd samples of a host process
  tree from `/proc`.
- `scripts/cgroup_sampler.py` — 1 Hz CPU and memory samples of a Docker
  container from its cgroup v2 files.
- `scripts/ci_check.py` — CI gate over the latest `results.json` (used by the
  `bench` workflow).
- `scripts/charts.py` — extract the compact chart data and render the light and
  dark SVGs (`docs/public/charts/`).
- `lumewarp/config.yaml` — standalone gateway config for the no-DB mode (open
  by default; `BENCH_AUTH=1` templates a per-run key into `server.api_keys`).
- `lumewarp/config-sse50k.yaml` — standalone config for `--sse50k`: four
  upstreams and the `weighted` router `mock` over them.
- `litellm/config-quickstart.yaml` — LiteLLM for the default quickstart mode
  (database, virtual key, spend logs).
- `litellm/config.yaml` — LiteLLM for the no-DB mode, quiet settings.
- `litellm/config-cheapest-first.yaml` — the five-deployment policy comparison.
- `results/` — run output (gitignored; only `.gitkeep` is tracked).

## What is measured

Three targets on the same machine, all running concurrently, measured in turn
with the same request body:

| target   | listens on | server |
|----------|-----------|--------|
| `direct` | :9000     | mock upstream (baseline) |
| `lumewarp` | :4000   | `gateway/target/release/lumewarp`, or the gateway image with `BENCH_RUNTIME=container` (standalone, or CP mode via `cp_harness.py`) |
| `litellm` | :4001   | `litellm[proxy]==1.115.0` via `uvx` (nodb), the pinned Docker image without a database (nodb with `BENCH_RUNTIME=container`), or that image with Postgres (quickstart) |
| `litellm-rust` | :4002 | the quickstart image with `LITELLM_RUST_FIRST=true`, `/v1/messages` scenarios only (see [Messages and LiteLLM's Rust gateway](#messages-and-litellms-rust-gateway-bench_messages)) |

### Host or container runtime

`BENCH_RUNTIME` (`host` by default; CI uses `host`) selects how Lumewarp and the
nodb LiteLLM run:

| | `host` | `container` |
| --- | --- | --- |
| standalone Lumewarp | `LUMEWARP_BIN` under `taskset` | the gateway image |
| CP-mode Lumewarp (`cp_harness.py`) | host gateway, control plane via `uv` | gateway, control plane and `migrate` as containers |
| LiteLLM nodb | `uvx` | `LITELLM_IMAGE`, no `DATABASE_URL` |
| LiteLLM quickstart | the image with Postgres | the same |
| sampler for Lumewarp | `proc_sampler.py` (PSS, fds) | `cgroup_sampler.py` (anon) |

The mock, `oha` and `sse-bench` stay host processes in both runtimes. Every
container uses `--network host`, so all URLs stay `127.0.0.1` and the ports are
the same as in the host runtime. A gateway container (Lumewarp, or nodb
LiteLLM) gets `--cpuset-cpus=<gateway set>` and `--ulimit
nofile=1048576:1048576`. The Lumewarp gateway also runs with `--user
<uid>:<gid>`, so it can read its mounted config (`/etc/lumewarp/config.yaml`,
read-only) and write the harness state directory. With
`BENCH_POLICY=cheapest-first` the router plugin directory is mounted read-only
at `/plugins/router`. Environment values (OTEL, tokens) reach a container as
`-e NAME`, never on the `docker` command line.

Images:

- `LUMEWARP_GATEWAY_IMAGE` and `LUMEWARP_CP_IMAGE` name the images. A named
  image is pulled if it is not present.
- `LUMEWARP_IMAGE_VERSION=<v>` is shorthand for
  `ghcr.io/lumewarp/lumewarp-gateway:<v>` and
  `ghcr.io/lumewarp/lumewarp-control-plane:<v>`; an explicit `*_IMAGE` wins.
- With neither set, `run.sh` builds `gateway/Dockerfile` and
  `control-plane/Dockerfile` from the tree as
  `lumewarp-bench/gateway:<short sha>[-dirty-<hash>]` and
  `lumewarp-bench/control-plane:<short sha>[-dirty-<hash>]`. A tree with
  modified or untracked (not ignored) files gets `-dirty-<hash>`, a hash of
  those changes, so two different dirty trees never share a tag. The build logs are `logs/docker-build-*.log`. With
  `--no-build` those tags must already exist; the run stops otherwise.
- The container runtime does not build or need the gateway binary;
  `mock-upstream` and `sse-bench` are still built.

`meta.json` records `config.runtime`; in the container runtime it records the
gateway and control-plane image and digest instead of `binaries.lumewarp`.
`lumewarp-run.json` and `litellm-run.json` carry `runtime` too. Host and
container results are not comparable (a different memory measure, and a
different way of running the same code): `compare.py` refuses runs of different runtimes
unless `--force` is passed, and `ab.sh` refuses `BENCH_RUNTIME=container`.

The third runtime, `docker`, runs the whole bench in containers through
`bench/scripts/docker-bench.sh` (see [Docker mode](#docker-mode) below) and
records `config.runtime = docker`; its results are not comparable with `host` or
`container` runs either.

```sh
# Lumewarp and nodb LiteLLM in containers, images built from the tree
BENCH_RUNTIME=container BENCH_LITELLM_MODE=nodb \
  MOCK_PORT=9100 LUMEWARP_PORT=4100 LITELLM_PORT=4101 bench/scripts/run.sh --quick
# A released version from ghcr.io, quickstart with the CP harness in containers
BENCH_RUNTIME=container LUMEWARP_IMAGE_VERSION=0.5.0 \
  MOCK_PORT=9100 LUMEWARP_PORT=4100 LITELLM_PORT=4101 bench/scripts/run.sh --quick
```

### LiteLLM modes and equal resources

`BENCH_LITELLM_MODE` selects how LiteLLM and its counterpart are set up:

- **`quickstart` (default when LiteLLM runs)** follows the LiteLLM Docker
  quickstart: the pinned
  `docker.litellm.ai/berriai/litellm:v1.115.0` image with a throwaway
  `postgres:16`, random `LITELLM_MASTER_KEY` / `LITELLM_SALT_KEY`,
  `STORE_MODEL_IN_DB=True`, spend logs **on**, and one virtual key created with
  `POST /key/generate` that every LiteLLM request uses. The run records the
  resolved image digest and waits (`LITELLM_SPEND_WAIT_SECS`, 180 s) for the
  number of `LiteLLM_SpendLogs` rows to reach the successful request count
  before recording it; after each LiteLLM scenario it additionally waits a
  bounded `LITELLM_SPEND_SETTLE_SECS` (60 s) for the queue to catch up. The mock
  returns one fixed response id (`mock-001`), which LiteLLM uses as the
  spend-log primary key, so the driver installs a bench-only trigger on the
  throwaway database that appends a unique suffix to each request id; the
  gateway itself and the spend pipeline are unchanged. The `lumewarp` target
  is the realistic counterpart: `cp_harness.py` starts a real control plane,
  Postgres and a CP-mode gateway, seeds one API key, and the run verifies that
  `usage_events` rows were reported. Both containers are removed on exit
  (including after a failure). The LiteLLM container is paused while another
  target is measured and unpaused with a short settle before its own scenarios,
  so its spend drain and periodic jobs do not run on the gateway cores during
  Lumewarp's measurement. Its CPU and memory come from its cgroup
  (`cgroup_sampler.py`); the memory is `anon`, shown as `(anon)`, not PSS.
- **`nodb`** is the previous comparison: `uvx litellm[proxy]==1.115.0` with no
  database, no spend logging and no client auth unless `BENCH_AUTH=1`, against
  the standalone Lumewarp YAML. With `BENCH_RUNTIME=container`, LiteLLM is the
  pinned image without `DATABASE_URL` instead (`--num_workers` as above), named
  `lumewarp-bench-litellm-<run>`; it is not paused between targets. `BENCH_POLICY=cheapest-first` and `--sse50k`
  are no-DB by definition, and `--p50`, `--soak` or `BENCH_LITELLM=0` default
  to nodb/standalone: set `BENCH_LITELLM_MODE=quickstart` explicitly to measure
  the CP path without LiteLLM.

Both gateways under test get the **same CPU set** (`BENCH_CPUSET_GATEWAY`, 4
CPUs by default): a LiteLLM container gets `--cpuset-cpus=<gateway set>` (uvx
LiteLLM runs under `taskset`) and `--num_workers` = the size of that set; a
host Lumewarp runs under `taskset -c <gateway set>`, a Lumewarp container
with `--cpuset-cpus=<gateway set>`. In the container runtime the control
plane and its migration get `--cpuset-cpus=<cp set>`. The mock, the load generator/samplers, both Postgres
instances and the control plane have disjoint sets: `BENCH_CPUSET_UPSTREAM`,
`BENCH_CPUSET_LOAD`, `BENCH_CPUSET_DB` and `BENCH_CPUSET_CP`. The cpusets and
worker count are recorded in `meta.json`, and a `machine_fingerprint` refuses
comparisons across different layouts.

In quickstart mode both gateways require a key (Lumewarp's control-plane API
key, LiteLLM's virtual key); `direct` stays unauthenticated. In nodb mode,
`BENCH_AUTH=1` generates one random key per run, writes its SHA-256 into the
standalone `server.api_keys`, sets LiteLLM's master key and sends a bearer from
`oha` and `sse-bench`. Spend logs are on only in quickstart; message logging and
retries are off everywhere. Do not deploy these configs.

- **Non-stream**: fixed-rate `POST /v1/chat/completions`, keep-alive, via `oha`
  with `--latency-correction` (coordinated-omission correction). Rates 1000 RPS
  (`--quick`, 15 s) or 300/1000/5000/10000 RPS (`--full`, 30 s each, plus a
  discarded 5 s warmup). `-c = max(rate × 0.5 s, 64)`, capped by the open-file
  limit, so the connection pool is not the bottleneck. 300 RPS is included
  because LiteLLM can hold it on a typical machine, giving an apples-to-apples
  overhead number. Reported: p50/p90/p99 latency, achieved RPS, error rate,
  CPU avg/max, peak PSS.
- **Stream**: `sse-bench` SSE clients at concurrency 100 (`--quick`) or
  100/1000 (`--full`). Reported: TTFT p50/p99, total p50/p99, successful RPS
  (`ok_rps` when available), errors, CPU avg/max, peak PSS.
- **Repetitions**: each scenario runs `REPEAT` times (1 for `--quick`, 3 for
  `--full`) with the target order rotated per repetition
  (`direct/lumewarp/litellm`, then `lumewarp/litellm/direct`, …). Results report
  medians; overhead p99 also reports min/max across repetitions.

**Overhead** = latency through the gateway − latency direct to the mock upstream,
at the same offered load on the same machine (negative = run-to-run noise). It is
only comparable where **both** direct and the target achieved ≥ 90% of the offered
rate with ≤ 1% errors; summary rows carry a `cmp` column (`yes` / `no`, with
`baseline` for direct) and non-comparable rows are informational only.

`results.json.a6` computes `lumewarp p99 overhead / litellm p99 overhead` and
passes only when: the ratio is ≤ 20%, Lumewarp's p99 overhead is < 1 ms,
Lumewarp is not saturated (median RPS ≥ 90% and no repetition saturated), its
error rate is ≤ 1%, and direct is not saturated. **A6 is judged at 1000 RPS**;
the 300 RPS row (and any other rate) is informational but shown in the same
table with reasons.


The mock only has fast paths for model `mock`; the driver always sends
`"model": "mock"` (dynamic model names are serialized per request and would skew
the baseline). Benchmarks must keep using it.

Set `MOCK_HEADERS_FIRST=1` to pass `--headers-first` to the mock: SSE responses
send headers immediately and only then wait `MOCK_LATENCY_MS` before the first
event, matching vLLM/OpenAI prefill-after-headers behavior. This is useful when
validating gateway TTFT/overhead metrics; it does not affect non-stream or
embedding responses. Default off.

## Docker mode

`bench/scripts/docker-bench.sh` runs the whole bench in containers; the host
needs only bash, git and Docker Engine on Linux with cgroup v2 (Docker Desktop,
OrbStack, Rancher Desktop, Colima and remote daemons are refused). It builds
`gateway`, `control-plane` and `runner` images locally from the tree, pulls
LiteLLM 1.115.0 and `postgres:16`, and never publishes anything.

```sh
bench/scripts/docker-bench.sh prepare [--check] [--with-plugins]
bench/scripts/docker-bench.sh run --quick        # any run.sh arguments
bench/scripts/docker-bench.sh pack [RUN_ID]
bench/scripts/docker-bench.sh shell              # debugging shell in the runner
```

Results land under `$BENCH_SHARED_DIR/results/<RUN_ID>` (default
`/var/tmp/lumewarp-bench`), which must be mounted at the same path on host and
runner; `run.sh` checks a `.host-marker` nonce written by the wrapper. `run`
starts the runner with `--network host --pid host --cgroupns host`, the Docker
socket and `/sys/fs/cgroup:ro`, so it effectively has root on the host: use a
dedicated bench machine. `meta.json` records `config.runtime = docker`; those
results are not comparable with `host` or `container` runs. `--with-plugins`
builds the `cheapest-first` router WASM into the runner image (needed for
`BENCH_POLICY=cheapest-first`). The first `prepare` builds three images and
takes a while. See the [benchmarks page](https://lumewarp.github.io/lumewarp/operations/benchmarks#docker-mode)
for details.

## 50,000 concurrent streams (`--sse50k`)

`--sse50k` measures Lumewarp standalone (no LiteLLM, no direct baseline) with a
long-lived SSE workload: `SSE50K_CONCURRENCY` streams opened linearly over
`SSE50K_RAMP_SECS`, held through `SSE50K_HOLD_SECS`, then drained. While streams
are held, `sse-bench` opens short probe streams at `SSE50K_PROBE_RPS` (default
10) on their own client and reads their first token; that histogram is the
reported **steady TTFT** at full concurrency. Reported: peak established
streams (2xx `text/event-stream`), peak in-flight attempts, errors by kind,
steady TTFT and all-stream TTFT, total percentiles, per-phase ramp/steady/drain
statistics, peak memory (PSS, or `anon` in the container runtime) and fd count
(host runtime only), retries and throughput.

Loopback has ~28,232 ephemeral ports per 4-tuple. The profile therefore runs the
mock as one process with four listeners (`MOCK_PORT` … `MOCK_PORT+3`, see
`lumewarp/config-sse50k.yaml`) and passes four client source addresses
(`SSE50K_SOURCE_IPS`, default 127.0.0.2–127.0.0.5) to `sse-bench`. Both sides
need a raised fd limit: the profile refuses to start below
`2 × SSE50K_CONCURRENCY + 8192` and warns below 1,048,576. It also warns about
`net.core.somaxconn < 4096`, a narrow `ip_local_port_range`, and
`tcp_tw_reuse=0`. In the container runtime the gateway container gets
`--ulimit nofile=1048576:1048576`, and the shell only needs
`SSE50K_CONCURRENCY + 8192` for the load generator.

Streams last `SSE50K_STREAM_MS` (default `(ramp + hold) × 1000`), so the full
concurrency is held from the end of the ramp; in-flight streams drain after the
hold, and the `drain` phase starts at the hold boundary with no new streams. The
probe, not the long streams, supplies the TTFT measured while 50k streams are
held. The run is flagged when it has errors, never establishes the requested
concurrency (the old in-flight count can reach it with connections still stuck
before headers), or exceeds the 2 GiB memory target for 50k streams (PSS, or
`anon` in the container runtime). A slot that
fails backs off 100 ms ± jitter instead of retrying in a tight loop. Example:

```sh
ulimit -n 1048576
SSE50K_CONCURRENCY=10000 SSE50K_RAMP_SECS=20 SSE50K_HOLD_SECS=30 \
MOCK_PORT=9100 LUMEWARP_PORT=4110 \
  bench/scripts/run.sh --sse50k --no-build
```

The raw JSON is `sse50k/lumewarp.json`; `results.json.sse50k` and `summary.md`
carry the aggregated section. `--sse50k` never runs LiteLLM and always uses the
standalone gateway (so it is unaffected by `BENCH_LITELLM_MODE`).

## Routing policy: cheapest-first, plugin vs LiteLLM custom strategy

`BENCH_POLICY=cheapest-first` makes both gateways run **the same routing policy**
over **the same five deployments**: one router (called `mock`) over five members
pointing at the same mock upstream model, priced 1..5 nano-USD per million input
tokens. The cheapest member (`m0`) therefore serves every request on both sides,
so the run compares the gateways, not the policies.

| | Lumewarp | LiteLLM 1.115.0 |
| --- | --- | --- |
| router | `gateway/plugins/router/cheapest-first` (WASM), loaded from `LUMEWARP_ROUTER_PLUGIN_DIR` | `CustomRoutingStrategyBase.async_get_available_deployment` in `bench/litellm/cheapest_first_strategy.py` |
| config | `bench/lumewarp/config-cheapest-first.yaml` (`strategy: cheapest_first`, per-member `input_price_nano_usd_per_mtok`) | `bench/litellm/config-cheapest-first.yaml` (five deployments, `model_info.input_cost_per_token`) |
| healthy set | the gateway's eligible members (all healthy here) | `router.async_get_healthy_deployments` (the set its own strategies use) |
| tie-break | price, then in-flight, then declaration order | price, then deployment id (`m0`..`m4`, declared in order) |

The bench uses distinct prices, so the tie-break never decides a request.

LiteLLM's config schema only accepts its built-in strategy names, so the proxy
cannot be told about a custom class in `config.yaml` (this comparison runs in
`BENCH_LITELLM_MODE=nodb`). The strategy is installed
through a supported extension point instead: `run.sh` starts the proxy with
`LITELLM_WORKER_STARTUP_HOOKS=cheapest_first_strategy:install` and
`PYTHONPATH=bench/litellm`, and `install()` wraps `Router.routing_strategy_init`,
the one place LiteLLM builds a strategy, so every worker's router gets it right
after its built-in setup. No LiteLLM source is patched and no database is used.

Before any load, the driver sends one request to each gateway and fails the run
(exit 2) unless LiteLLM's strategy recorded that it ran and picked `m0`
(`logs/litellm-policy-used.txt`); Lumewarp would not have started at all if the
plugin had not loaded, because the router names it as a capability. `meta.json`
records `config.policy`.

```sh
MOCK_PORT=9100 LUMEWARP_PORT=4100 LITELLM_PORT=4101 \
  BENCH_POLICY=cheapest-first bench/scripts/run.sh --full
# A native strategy on the same branch (no plugin, no policy):
BENCH_LITELLM=0 bench/scripts/run.sh --quick
```

Self-test of the LiteLLM side (no proxy, no network):

```sh
uvx --from 'litellm[proxy]==1.115.0' python -I \
  bench/litellm/cheapest_first_strategy.py --selftest
```

Overhead is computed as in every other mode: latency through the gateway minus
latency direct to the mock upstream, same offered load, same run.

## Response rewrite and large responses

The default targets call `mock`, whose `upstream_model` is also `mock`: the fast
path, which never scans a response. Request-path changes to the rewrite must also
measure the scanner:

- `BENCH_REWRITE=1` adds the target `lumewarp-rewrite`: the same gateway process,
  calling the router `mock-renamed` over the same pool, so every response goes
  through the scanner and is chunked. `summary.md` gets a "Response rewrite" table
  (`results.json.rewrite`): overhead p99 of both paths and the paired per-repetition
  delta. A6 stays judged on `lumewarp`. The driver first checks that the fast path
  answers `mock` with `Content-Length` and the rewrite path answers `mock-renamed`
  chunked, and stops otherwise.
- `BENCH_EMBED_BYTES=<n>` starts the mock with `--large-embedding-bytes` and adds a
  non-stream `POST /v1/embeddings` scenario (`EMBED_RATES`, default 50 RPS) with a
  response of at least `n` bytes, `model` after `data`, so the scanner reads all of
  it. It calls `mock-embedding` (and `mock-embedding-renamed` on the rewrite path),
  the bench's `embedding` model. LiteLLM is left out of this one. Keep `n` at or below 4 MiB to include usage
  parsing as well: larger bodies skip it (`MAX_JSON_CAPTURE`, reported INVALID).
- `BENCH_LITELLM=0` skips LiteLLM, for runs that only compare the gateway's two
  paths. A6 then reports a missing LiteLLM result.

```sh
BENCH_AUTH=1 BENCH_REWRITE=1 BENCH_EMBED_BYTES=3145728 \
  MOCK_PORT=9100 LUMEWARP_PORT=4100 LITELLM_PORT=4101 bench/scripts/run.sh --full
```

## Scope overhead (A6, quota hierarchy)

`bench/scripts/scope_overhead.py` isolates the request-path cost of rate-limit scopes: the
release gateway in standalone mode, one key per scenario, same mock and load generator.

| scenario | scopes on the key |
| --- | --- |
| `scopes-0` | none (baseline) |
| `scopes-2` | `team:` + `key:` |
| `scopes-4` | `org:` + `team:` + `sa:` + `key:` (the maximum) |
| `scopes-org-shared` | 8 keys, all on one `org:` bucket, 8 parallel `oha` processes |

It reports each scenario's p99 and the overhead against the 0-scope key on the same
gateway; the gate is no regression (p99 overhead <= 0.2 ms, zero errors). This is not the
LiteLLM A6 ratio; `bench/scripts/run.sh --quick` remains that gate.

```sh
# 9000 may be MinIO and 9100 may be a dev mock upstream on this box
MOCK_PORT=9200 GATEWAY_PORT=4100 bench/scripts/scope_overhead.py
MOCK_PORT=9200 GATEWAY_PORT=4100 bench/scripts/scope_overhead.py --full --no-build
```

The standalone YAML expresses the scopes with `keys[].scopes` (explicit ids and limits),
which replaces the `teams[].rate_limits` / `keys[].rate_limits` shorthand for that key;
the control plane emits the same `RateLimitScope`s.

## Messages and LiteLLM's Rust gateway (`BENCH_MESSAGES`)

LiteLLM 1.113 and later put a Rust gateway in front of the proxy with
`LITELLM_RUST_FIRST=true`. In 1.115.0 it answers only `POST /v1/messages` for
Claude models on the Anthropic provider; every other request, `/chat/completions`
included, goes to the Python workers unchanged. The chat scenarios above therefore
cannot show it, so `run.sh` adds a `/v1/messages` pair of scenarios with a fourth
target:

| target | listens on | server |
| --- | --- | --- |
| `direct` | `MOCK_PORT` | mock `/v1/messages` |
| `lumewarp` | `LUMEWARP_PORT` | the CP-mode gateway; the harness seeds `claude-sonnet-4-5` on a `vllm` upstream, which receives `/v1/messages` unchanged |
| `litellm` | `LITELLM_PORT` | the quickstart container (Python), `bench/litellm/config-quickstart.yaml` |
| `litellm-rust` | `LITELLM_RUST_PORT` (4002) | the same image with `LITELLM_RUST_FIRST=true` and `bench/litellm/config-rust.yaml`, its own database in the same throwaway Postgres, its own virtual key |

Every target is called with model `claude-sonnet-4-5` (a name in LiteLLM's cost
map: its Rust spend writer refuses a model it cannot price; the mock answers any
name). `config-rust.yaml` leaves out `turn_off_message_logging` and
`disable_error_logs` and sets `num_retries` under `router_settings`, because each
of those, as the quickstart config has them, sends every request to Python
(`x-litellm-gateway: python; reason=settings`). Before measuring and after the
last scenario, `run.sh` sends one request to `litellm-rust` and stops the run
unless the response carries `x-litellm-gateway: rust`; it also waits for its spend
rows, as for `litellm`. Both LiteLLM containers use the gateway cpuset and
`LITELLM_WORKERS`, and each is paused while any other target is measured.

The scenarios are `messages-nonstream` (oha at `MESSAGES_RATES`, default
`RATES`) and `messages-stream` (`sse-bench --endpoint messages` at
`MESSAGES_STREAM_CONCURRENCIES`, default `STREAM_CONCURRENCIES`; TTFT is the
first non-empty `content_block_delta`, the end is `message_stop`). They run after
the chat scenarios of each repetition, with the same rotation, and `summary.md`
reports them in two sections of their own with the usual `cmp` and saturation
flags. They are informational: A6 and `ci_check.py` read only the chat rows.

`BENCH_MESSAGES` defaults to 1 for `--quick` and `--full` in quickstart mode
with LiteLLM running and to 0 otherwise (CI runs nodb, so it is off there);
`BENCH_MESSAGES=1` with nodb is refused. `BENCH_MESSAGES=0` drops the scenarios
and the fourth container. `messages-run.json` in the run directory records the
model, the loads and the `litellm-rust` image, port and spend rows.

## Anthropic Messages overhead (`/v1/messages`)

`bench/scripts/messages_overhead.py` measures the Messages endpoint against the
same mock and CPU sets, next to the chat baseline. One standalone gateway
(`bench/scripts/messages-config.yaml`) has two upstreams pointing at the mock:
`vllm` for the native passthrough path and `openai_compatible` for translation
(the gateway sends `/chat/completions` and transcodes the response, SSE
included).

| scenario | call | reference |
| --- | --- | --- |
| `chat-direct` | mock `/v1/chat/completions` | — |
| `chat-gateway` | gateway `/v1/chat/completions`, model `mock` (fast path) | `chat-direct` |
| `chat-renamed` | gateway `/v1/chat/completions`, model `chat-renamed` (response rewrite) | `chat-direct` |
| `messages-direct` | mock `/v1/messages` | — |
| `messages-passthrough` | gateway `/v1/messages`, vLLM upstream | `messages-direct` |
| `messages-translate` | gateway `/v1/messages`, OpenAI-compatible upstream | `chat-direct` |

Non-stream latency comes from oha (end-to-end) and stream latency from a small
threaded SSE client (TTFT = first content delta, total = `message_stop` or
`[DONE]`). The script reports p50/p99 and the overhead against the row's
reference for both, plus rps/streams and errors. Overhead is the difference of
the two medians at the same offered load; the rows share one mock, one gateway
and the CPU sets. `messages-translate` includes translation and transcoding;
`chat-renamed` is the same chat path with the response rewrite that a called
name different from the upstream model triggers, so `messages-translate -
chat-renamed` isolates the translation itself.

```sh
cargo build --release -p lumewarp-gateway
(cd bench/mock-upstream && cargo build --release)
# 9000 is MinIO here and 9100/4100 may be a dev stack
MOCK_PORT=9200 GATEWAY_PORT=4200 bench/scripts/messages_overhead.py
```

Knobs: `--rate` (500), `--duration` (15 s), `--repeat` (1), `--warmup-secs` (3),
`--stream-concurrency` (50), `--mock-latency-ms` (50), `--out-dir` (default
`bench/results/<UTC>/messages`). Output is `messages_overhead.json` and
`messages_overhead.md`. It exits non-zero above 1% errors. `BENCH_CPUSET_*`
from `run.sh` pin the processes when set. This is not an A6 run; A6 remains
`bench/scripts/run.sh --quick`.

## Prerequisites

These are for a local checkout. Docker mode needs only bash, git and Docker
Engine on Linux (cgroup v2), with no Rust, uv, oha or Python on the host; see
[Docker mode](#docker-mode).

- Rust toolchain (asdf) for release builds.
- `oha` 1.16 (`oha --version`; uses `--output-format json` and
  `--latency-correction`).
- Docker (daemon reachable) for the default quickstart mode: it pulls
  `docker.litellm.ai/berriai/litellm:v1.115.0` (about 2.3 GB) and
  `postgres:16` on the first run, and starts the CP harness's own Postgres.
  `BENCH_LITELLM_MODE=nodb` in the host runtime needs no Docker.
- For `BENCH_RUNTIME=container`: Linux with cgroup v2 (`stat -fc %T
  /sys/fs/cgroup` prints `cgroup2fs`) and Docker. `cgroup_sampler.py` reads the
  container's cgroup directory and stops the run if it cannot.
- `uv`/`uvx` for nodb mode and for the control plane inside `cp_harness.py`, in
  the host runtime.
  LiteLLM is pinned to 1.115.0 (`LITELLM_VERSION` in `run.sh`, documented in
  `litellm/config*.yaml`). First run downloads the wheel.
- `taskset` (util-linux) and at least 10 available CPUs for the default
  cpuset layout (4 gateway + 2 upstream + 1 db + 1 cp + 2 load). On smaller
  machines pinning is disabled with a warning; the 4-vCPU CI runner runs
  unpinned.
- Python ≥ 3.10 (stdlib only) for the bench scripts (`/proc` and cgroup
  sampling, aggregation, `charts.py`, `feature_costs.py`). No `jq` needed.
- Free TCP ports unless overridden: 9000 (mock), 4000 (Lumewarp), 4001
  (LiteLLM), a startup-picked free port for the throwaway LiteLLM Postgres
  (`LITELLM_PG_PORT` pins it), and 9001–9003 for `--sse50k`. The latter also
  needs `ulimit -n` (see the 50k section).

## Usage

```sh
bench/scripts/run.sh --quick        # default: LiteLLM quickstart + CP Lumewarp
bench/scripts/run.sh --full         # 3 reps of 300/1k/5k/10k + stream 100/1000, ~30 min
BENCH_LITELLM_MODE=nodb bench/scripts/run.sh --quick   # the old no-DB comparison
BENCH_AUTH=1 BENCH_LITELLM_MODE=nodb bench/scripts/run.sh --quick  # keyed no-DB
bench/scripts/run.sh --p50          # 100 RPS x 600 s x 3, standalone (LiteLLM off)
bench/scripts/run.sh --soak         # Lumewarp only, 1 h at 1000 RPS
ulimit -n 1048576 SSE50K_CONCURRENCY=10000 \
  bench/scripts/run.sh --sse50k     # held-stream profile (see above)
BENCH_RUNTIME=container bench/scripts/run.sh --quick   # Lumewarp from images
bench/scripts/run.sh --help         # all environment overrides
bench/scripts/docker-bench.sh run --quick   # fully containerized, see Docker mode
```

Release binaries are rebuilt with `cargo build --release` on every run unless
`--no-build` is passed (an unchanged build is a fast no-op; this avoids
benchmarking a stale binary). In the container runtime the images built from
the tree are rebuilt the same way; images named by `LUMEWARP_*_IMAGE` or
`LUMEWARP_IMAGE_VERSION` are never built. Ports can be moved, e.g. on a box where something
already listens on 9000 (MinIO does, on some dev machines):

```sh
MOCK_PORT=9100 LUMEWARP_PORT=4100 LITELLM_PORT=4101 bench/scripts/run.sh --quick
```

`BENCH_POLICY=cheapest-first` runs the same routing policy on both gateways (see
"Routing policy" above); it builds the router plugin components, needs
`LUMEWARP_ROUTER_PLUGIN_DIR` (default `gateway/target/plugins/router`) and is
only available in `BENCH_LITELLM_MODE=nodb`.

`BENCH_REWRITE` and `BENCH_OTEL` are likewise no-DB features: the default
quickstart mode has no standalone config to add the rewrite route to and
`cp_harness.py` does not forward OTEL environment variables. `--sse50k` ignores
both.

Other useful overrides: `BENCH_RUNTIME` (`host`/`container`),
`LUMEWARP_GATEWAY_IMAGE`, `LUMEWARP_CP_IMAGE`, `LUMEWARP_IMAGE_VERSION`,
`MOCK_LATENCY_MS` (default 50), `MOCK_STREAM_CHUNKS`,
`MOCK_CHUNK_INTERVAL_MS`, `MOCK_HEADERS_FIRST` (see below), `BENCH_AUTH`
(`0`/`1`, default `0`, no-DB only), `BENCH_LITELLM_MODE` (`quickstart`/`nodb`),
`LITELLM_IMAGE`, `LITELLM_PG_IMAGE`, `LITELLM_PG_PORT` (free by default),
`LITELLM_HEALTH_TIMEOUT_SECS`, `LITELLM_SPEND_WAIT_SECS`,
`LITELLM_SPEND_SETTLE_SECS`, `LITELLM_SETTLE_SECS`, `BENCH_REWRITE`, `BENCH_EMBED_BYTES`,
`EMBED_RATES`, `BENCH_LITELLM`, `LITELLM_WORKERS`, `LITELLM_VERSION`,
`DURATION_SECS`, `WARMUP_SECS`, `RATES`, `STREAM_CONCURRENCIES`, `REPEAT`,
`SETTLE_SECS`, `HEALTH_TIMEOUT_SECS`, `BENCH_CPUSET_GATEWAY`,
`BENCH_CPUSET_UPSTREAM`, `BENCH_CPUSET_LOAD`, `BENCH_CPUSET_DB`,
`BENCH_CPUSET_CP`, `BENCH_P50_DURATION`, `BENCH_SOAK_RATE`, `BENCH_SOAK_DURATION`,
`BENCH_SOAK_MAX_SLOPE_MB_H`, `SSE50K_CONCURRENCY`, `SSE50K_RAMP_SECS`,
`SSE50K_HOLD_SECS`, `SSE50K_STREAM_MS`, `SSE50K_CHUNK_INTERVAL_MS`,
`SSE50K_TIMEOUT_SECS`, `SSE50K_PROBE_RPS`, `SSE50K_SOURCE_IPS`, `RESULTS_DIR`, `RUN_ID`, plus
`MOCK_BIN`/`SSE_BENCH_BIN`/`LUMEWARP_BIN` for prebuilt binaries (`LUMEWARP_BIN`
is not used in the container runtime).

Exit code: **0** for a completed run (saturation is recorded, not fatal), **2**
for infrastructure failure (missing tool/binary, port in use, a server that fails
to start or dies mid-run). Ctrl-C kills the whole process tree.

## Saturation flags

A non-stream scenario is flagged when achieved RPS < 90% of the offered rate or
the error rate is > 1%; a stream scenario when its error rate is > 1% (stream
load is concurrency-based, so there is no target RPS). With repetitions, the
summary says how many repetitions were affected. Flags go to `summary.md` and
`results.json.flags` and never abort the run. If `direct` itself is flagged, the
machine or mock could not hold that load and gateway comparisons at that rate are
not meaningful.

`oha`'s end-of-run `aborted due to deadline` requests are reported as
`deadline_aborts` but not counted as errors.

## Output

```
bench/results/<UTC timestamp>/
  meta.json                  schema v3: runtime, machine, cpusets, fingerprint,
                             git sha, versions, LiteLLM mode/image/digest,
                             Lumewarp images/digests (container and docker
                             runtimes), knobs
  results.json               per target/scenario medians + overhead + flags
  summary.md                 markdown tables + machine info
  scenarios.jsonl            manifest consumed by the aggregator
  litellm-run.json           mode, runtime, image, digest, spend rows, cpuset,
                             workers
  lumewarp-run.json          standalone/control-plane, runtime, images and
                             digests, CP url/zone, usage rows
  nonstream/<target>/rate-<N>.rep<M>.json      raw oha JSON
  nonstream/<target>/rate-<N>.rep<M>.cpu.csv   1 Hz samples: /proc (PSS, fds)
                                               or cgroup (anon); .meta.json
                                               sidecar
  stream/<target>/c<N>.rep<M>.json             raw sse-bench JSON
  stream/<target>/c<N>.rep<M>.cpu.csv
  embeddings/<target>/rate-<N>.rep<M>.json     with BENCH_EMBED_BYTES
  p50/lat-<N>/<target>/rate-<N>.rep<M>.json    --p50
  soak/lumewarp.json + .cpu.csv                --soak
  sse50k/lumewarp.json + .cpu.csv              --sse50k
  configs/                   templated configs actually used
  logs/                      server, container, harness + sampler logs
  cp/                        cp_harness.py state (harness.json, CP logs)
```

`results.json` layout: `nonstream[rate][target]` and `stream[concurrency][target]`
each contain median `latency_ms`/`ttft_ms`, `rps`, `error_rate`, `repetitions`,
`overhead_ms`, `overhead_p99_min`/`overhead_p99_max`, `overhead_comparable`,
`cpu {avg_pct, max_pct, avg_mem_mb, max_mem_mb}` plus `mem_kind`, `saturated`,
`saturated_repetitions`, `saturation_reasons` and the raw file list. `a6` holds
the per-rate pass/reasons; `p50` and `soak` are the extra profiles (empty/null
elsewhere). `litellm` and `lumewarp` repeat the engine sidecars, and `sse50k`
contains the held-stream section (peak established and in-flight streams,
steady-probe TTFT, per-kind errors, phase detail, peak memory/fds, retries).

`mem_kind` says what the memory columns measure:

- `pss` for host processes (`proc_sampler.py`, `smaps_rollup`, so LiteLLM
  worker pages are not double-counted); `rss` for old runs sampled before PSS
  support.
- `cgroup_anon` for containers (`cgroup_sampler.py`): `anon` from the cgroup's
  `memory.stat`, the processes' memory without page cache. The CSV also records
  `memory.current` (`mem_current_kb`, page cache included), which the
  aggregator does not use. There is no fd count; fd cells are empty or `n/a`.

`summary.md` shows a non-PSS value with its kind, as `123.4 (anon)`; the
`--sse50k` and `--soak` sections name `anon` in their notes, and `--sse50k` in
its memory column. The 2 GiB
`--sse50k` flag and the soak slope apply to `anon` as they do to PSS. A
container target's numbers are not comparable with a host target's: `anon`
excludes kernel memory such as socket buffers, and PSS and `anon` count
different pages.

CPU% is summed over the process tree (LiteLLM forks `--num_workers` processes,
`uvx` wraps the server), or over the container's cgroup (`usage_usec` delta per
wall second), and can exceed 100%. Negative CPU deltas (a worker exits between
samples) are clamped to 0.

The aggregation helper can be tested without running a benchmark (includes
multi-repetition medians and an "all 404 must fail A6" case):

```sh
python3 -I bench/scripts/aggregate.py --selftest
```

## Charts

`scripts/charts.py` (Python ≥ 3.10, stdlib only) extracts the compact data
behind the charts in the manual from three run directories and renders the
deterministic light and dark SVGs:

```sh
python3 bench/scripts/charts.py extract \
  --full /var/tmp/lumewarp-bench/results/20261225T073354Z \
  --p50 /var/tmp/lumewarp-bench/results/20261225T091332Z \
  --soak /var/tmp/lumewarp-bench/results/20261225T121420Z
python3 bench/scripts/charts.py render
python3 bench/scripts/charts.py render --check
python3 bench/scripts/charts.py --selftest
```

`docs/public/charts/data/bench.json` is the committed data (from the Docker-mode
baseline runs of 2026-12-25) and `docs/public/charts/<name>-{light,dark}.svg` are
generated from it for `overhead-p99`, `throughput`, `low-load`, `resources` and
`soak-memory`. When the full run has the `/v1/messages` scenarios
(`BENCH_MESSAGES=1`, see above), `extract` also keeps `messages_nonstream`,
`messages_stream` and the Rust gateway's settings, and `render` adds
`messages-overhead-p99` and `messages-throughput`, which plot Lumewarp, LiteLLM's
Rust gateway and LiteLLM on Python. `render --check` exits non-zero when a
committed SVG is missing or out of date.

## Locust suite

`bench/scripts/run-locust.sh` is an end-to-end load test on the same setup: the
same mock upstream, the same templated Lumewarp/LiteLLM configs and the same
`BENCH_AUTH` handling, comparing `direct` / `lumewarp` / `litellm`. Where `oha`
and `sse-bench` measure one request shape each, Locust drives a mixed workload
and checks every response.

```sh
bench/scripts/run-locust.sh --quick            # step load, ~2 min per target
bench/scripts/run-locust.sh --full             # 300/1k/5k/10k RPS stages + soak, 3 reps
BENCH_AUTH=1 bench/scripts/run-locust.sh --quick
bench/scripts/run-locust.sh --help             # all overrides
```

- **Tooling**: `locust==2.32.4` (+ `geventhttpclient==2.6.1`) through `uvx`, no
  global install. `FastHttpUser`, headless, `--processes LOCUST_PROCESSES`
  (quick 8, full 12) so the generator is not the bottleneck.
- **Ports** default to `MOCK_PORT=19100 LUMEWARP_PORT=4100 LITELLM_PORT=4101`.
  9000, 5432, 8080 and 8081 are reserved on bench machines; 4000, 9464, 8091,
  50051, 9100 and 55432 are refused because they belong to live services. The
  generated gateway config sets `admin_listen: 127.0.0.1:0`, so the admin
  listener never takes the default 9464.
- **Workload** (`LOCUST_WEIGHTS`, defaults): chat non-stream 55, chat stream 25
  (half with `stream_options.include_usage`, `STREAM_USAGE_SHARE`), completions
  5, embeddings 10 (two inputs, on `mock-embedding`, `LW_EMBEDDING_MODEL`), models 5, plus negative 2 on the gateways only:
  unknown model and, with `BENCH_AUTH=1`, a bad key. Negatives are reported as
  `neg_*` and pass on any 4xx; they never count as failures, but a negative the
  gateway accepts is flagged. `LW_MAX_TOKENS` (16) sets the requested output
  limit and `LW_ACCEPT_MODELS` (comma-separated, default `mock`) the response
  model names accepted by the checks.
- **Keys**: with `BENCH_AUTH=1`, `LOCUST_KEYS` (8) random keys per run.
  Lumewarp gets all their SHA-256s and users spread over them. LiteLLM without
  a database only has `general_settings.master_key` (virtual keys need
  Postgres), so it gets the first key and its users all send it. The direct
  target stays open.
- **Checks** on every response: status 200; JSON shape per endpoint
  (`chat.completion`, `text_completion`, embedding list with one numeric vector
  per input, model list containing `mock`); the model is echoed; SSE is
  well-formed (each event is one `data: ` line holding a JSON
  `chat.completion.chunk` or `[DONE]`, `[DONE]` is last); without
  `include_usage` no chunk with a non-null `usage` reaches the client; with it,
  exactly one, as the last chunk.
- **Profiles**: each user runs `USER_RPS` (2) tasks/s (`constant_throughput`), so
  offered load = users × 2. `--quick` steps through `QUICK_STEPS`
  (`100 200 300 400 500`) with `QUICK_STEP_SECS` (24 s) per step, offered
  200→1000 RPS. `--full` runs constant-rate stages at the run.sh rates
  (`RATES`, users = rate / `USER_RPS`, 5 s warmup excluded + 30 s) and a soak
  stage (`SOAK_RATE=1000`, `SOAK_SECS=300`). `REPEAT` and the per-repetition
  target rotation match run.sh. LiteLLM defaults to `LITELLM_WORKERS=4` (sized
  for the 4-vCPU CI runner), unlike run.sh's `nproc`.
- **Metrics**: Locust's CSV percentiles are rounded to whole ms, too coarse for
  sub-ms overhead, so each worker process dumps full-precision samples and
  `bench/scripts/aggregate_locust.py` computes per target: non-stream
  p50/p90/p99/max (chat + completions + embeddings; `models` is only in the
  per-endpoint table because Lumewarp answers it without the upstream), RPS vs
  offered, failure %, stream total p99, TTFT p99 and its overhead,
  per-endpoint p50/p99, negative status counts, server CPU/PSS
  (`proc_sampler.py`) and generator CPU per process.
  - **TTFT**: `ttft_any_ms` is the first non-empty `reasoning`,
    `reasoning_content` or `content` delta; `ttft_content_ms` is the first
    non-empty `content` delta. `ttft_headline_ms` in `results.json` is
    `ttft_any_ms`, and the headline TTFT columns and overhead use it. Legacy
    dumps that lack a field fall back to their old `ttft_ms` distribution.
  - **Overhead**: paired target − direct within the same repetition, then the
    median across repetitions, shown as `median [min–max]`. With fewer than 5
    paired repetitions the uncertainty column is `range (n=N)`, not a
    confidence interval; with 5 or more it is a seeded bootstrap 95% CI of the
    paired median. The noise floor is max−min of direct's same percentile
    across repetitions; an overhead inside it gets a `(within floor X)`
    annotation, but the value is always shown.
  - **Per-step rate**: taken from `locust_stats_history.csv`, not Locust's
    sliding-window RPS. A step starts at the first history row that reaches its
    user count, skips `max(3 s worker report, observed spawn) + 1 s` of
    lead-in, and measures from the first count-changing report to the latest
    report in the same 3 s phase (±0.5 s) inside the step. The span must be at
    least 6 s; otherwise the step is reported as `incomplete history`
    (diagnostic, not a failure). An achieved rate below 90% of the step's
    offered rate flags the step, and so does a declared user count that never
    appears once the history covers the stage (`users never reached`).
- **Flags**: > 1% failures, < 90% of the offered rate (run or step), generator
  average CPU per process > `GEN_CPU_LIMIT_PCT` (85) or Locust's own "CPU usage
  above 90%" warning, a negative not rejected, or a step whose users were never
  reached. Overhead of a flagged row is marked `n/c` (not comparable).
- Locust is closed-loop (a slow target lowers the offered rate; no
  coordinated-omission correction), and Python adds per-request cost to every
  sample. Use it for correctness under load and relative comparisons; the
  `oha` numbers from `run.sh` remain the A6 reference.

Output, next to a run.sh run of the same `RUN_ID` (the section is also inserted
into its `summary.md` between `<!-- locust:begin/end -->` markers):

```
bench/results/<RUN_ID>/locust/
  meta.json  results.json  summary.md  scenarios.jsonl
  configs/  logs/                       templated configs, server logs
  <scenario>/<target>.rep<M>/           scenario = step | rate-<N> | soak
    locust_stats.csv  locust_stats_history.csv  locust_failures.csv
    locust_exceptions.csv  report.html  locust.log
    samples/samples-<pid>.json          full-precision samples per process
    server.cpu.csv  generator.cpu.csv   /proc samples (1 Hz, PSS)
```

`results.json` keeps the per-repetition runs and the per-scenario medians. TTFT
is exposed as `ttft_any_ms`, `ttft_content_ms` and the headline alias
`ttft_headline_ms`.

Self-tests:

```sh
python3 -I bench/locust/locustfile.py --selftest
uvx --from locust==2.32.4 --with geventhttpclient==2.6.1 \
  python -I bench/locust/locustfile.py --selftest-wiring
python3 -I bench/scripts/aggregate_locust.py --selftest
```

The first and third need only `python3`; `--selftest-wiring` loads `GatewayUser`
against a temporary loopback HTTP server and needs Locust. The `bench` workflow
runs all three before the smoke.

The smoke uses `QUICK_STEPS="20 50"`, `QUICK_STEP_SECS=15`, `BENCH_AUTH=1`,
`LOCUST_PROCESSES=2` and 4 keys, then runs `run-locust.sh --quick --no-build`
and `bench/scripts/aggregate_locust.py --ci-check --run-dir
bench/results/<RUN_ID>/locust`. `--ci-check` reads the already aggregated
`results.json` (it does not re-aggregate) and fails the job when direct or
Lumewarp has any flagged repetition — failures, an achieved rate or step below
90%, generator saturation, a step whose users were never reached — or when
Lumewarp accepts a negative request. Latency is not gated there.

## Notes

- LiteLLM quickstart startup includes Prisma migrations: allow up to
  `LITELLM_HEALTH_TIMEOUT_SECS` (300 s by default; the nodb path still uses
  `HEALTH_TIMEOUT_SECS`). The first run also pulls the image (~2.3 GB).
- The driver removes `lumewarp-bench-litellm-<run>`,
  `lumewarp-bench-litellm-pg-<run>` and, in the container runtime,
  `lw-bench-gw-<run>` (`docker stop -t 5`, then `docker rm -f`) on exit, and
  calls `cp_harness.py down`, which removes its `lw-bench-pg-*`,
  `lw-bench-cp-*` and `lw-bench-gw-*` containers. A final sweep removes any
  container labelled `lumewarp-bench=1` whose name contains the run id. After a
  run, `docker ps -a --filter label=lumewarp-bench=1` should be empty;
  `--sse50k` in the host runtime needs no Docker.
- The control plane runs on `BENCH_CPUSET_CP` (its own core by default),
  separate from `BENCH_CPUSET_DB` that both gateway databases share. In
  quickstart the LiteLLM container is paused while direct or Lumewarp is
  measured and unpaused with `LITELLM_SETTLE_SECS` before its own scenarios;
  each LiteLLM scenario ends with a bounded `LITELLM_SPEND_SETTLE_SECS` wait
  for the spend queue.
- A container's processes belong to another UID, so the host `/proc` sampler
  cannot read them (and `kill -0` returns EPERM). The driver asks Docker for
  liveness (`docker inspect`) and samples every container target with
  `cgroup_sampler.py`, which resolves the cgroup from `docker inspect`
  (`system.slice/docker-<id>.scope`, then `/proc/<pid>/cgroup`).
- LiteLLM startup takes ~10–60 s in nodb mode with 20 workers (health check
  timeout is 180 s by default; `SETTLE_SECS` lets workers finish booting).
- The full profile's 5 s warmup is only for non-stream scenarios, and is repeated
  for every repetition.
- Run on an otherwise idle machine; all three servers share the CPU with the
  load generator.
- Benchmark results are local artifacts: `bench/results/*` is gitignored.

## Recorded results

> **Old setup.** The table below predates the P0 bench: LiteLLM 1.106.2 in
> no-db mode with 20 workers (`nproc`), standalone Lumewarp and no CPU pinning.
> New runs use the LiteLLM quickstart (Docker, Postgres, virtual key, spend
> logs), the CP-mode Lumewarp counterpart, a 4-core gateway cpuset (LiteLLM
> workers = cores) and a different `machine_fingerprint`. These numbers are
> kept for history and are not comparable with new runs.

Same machine for every run: 20 × i7-12700, WSL2, idle, mock latency 50 ms,
20 SSE chunks × 10 ms, LiteLLM 1.106.2 with 20 workers, medians of 3 runs.
Overhead p99 is the median with the min–max across runs.

| run | auth | rate / conc | Lumewarp ovh p99 ms | LiteLLM ovh p99 ms |
|---|---|---|---:|---:|
| quick (`1cf38c7`) | off | 1000 RPS | 0.10 [0.08–0.23] | 3882 (saturated) |
| quick (`1cf38c7`) | off | stream c=100, TTFT | 0.51 [0.16–0.70] | – |
| full (`2a60f24`) | key | 300 RPS | 0.20 [0.15–0.21] | 40.0 |
| full (`2a60f24`) | key | 1000 RPS | 0.07 [0.00–0.12] | 4288 (saturated) |
| full (`2a60f24`) | key | 5000 RPS | 0.20 [0.12–0.24] | 25128 (saturated) |
| full (`2a60f24`) | key | 10000 RPS | 0.23 [0.08–0.27] | 27581 (saturated, 3% errors) |
| full (`2a60f24`) | key | stream c=100, TTFT | 0.67 [-2.98–0.77] | 518 |
| full (`2a60f24`) | key | stream c=1000, TTFT | 2.30 [2.05–2.40] | 4678 |

Keyed runs' streams carry the injected `include_usage` and strip the extra event, since
clients in the bench do not ask for usage. LiteLLM could not hold 1000 RPS on
this machine. Lumewarp used 65 % CPU on average at 10k RPS.

Stream TTFT overhead p99 at c=100 is noisy on this box (single quick runs have
shown 0.5–1.8 ms for the same binary). A same-session A/B with key auth, quick
profile, 5 repetitions: the `1cf38c7` binary 0.15 ms non-stream / 1.44
[0.03–1.70] ms stream TTFT; the later binary 0.10 ms / 0.74 [0.19–4.48] ms. No regression.

## Config propagation and feature costs

`config_propagation.py` measures one model-price PATCH per run: the gateway
`/metrics` is polled every 5 ms in its own thread from t0, while the publish
time is the new version row's `created_at` read once after the apply, so
control-plane polling does not slow the compile it measures. `--runs` defaults
to 100 because percentiles are nearest-rank (20–50 runs make p99 the maximum);
the total p99 gate is 2000 ms and `--strict` makes it non-zero.

`feature_costs.py` runs `baseline`, `native-router` (built-in weighted over the
same five members), `wasm-router` (cheapest-first plugin over those members),
`rewrite`, `cp-1key`, `cp-10kkeys`, `cp-key-limit` (the same rpm limit without
Redis), `cp-shared-limits` (that limit with Redis) and `wasm-guardrail` (the
`cp-1key` setup plus one enforcing `pii-redact` guardrail bound to the key's
team; the harness starts the gateway with the component directory and the run
fails unless the gateway records a guardrail decision before the load). Each
row's Δ is against its `reference`: native vs baseline isolates the router
topology, WASM vs native isolates the router implementation, 10k vs one key
isolates snapshot size, Redis vs key-limit isolates shared-limit counting, and
wasm-guardrail vs cp-1key isolates the WASM request hook. Repetitions are
not interleaved, so Δ is a difference of medians, not a paired difference. A
non-zero `lumewarp_shared_limits_fallback` after the load flags the shared
limits row; oha candidates outside `OHA_BIN`/`PATH` are sha256-verified for the
host architecture (amd64 or arm64).
It honours `BENCH_RUNTIME` and the image variables: in the container runtime the
standalone variants run the gateway image (each with its own config mounted),
the CP variants run `cp_harness.py up --runtime container`, the gateways are
sampled by `cgroup_sampler.py`, and `feature_costs.json` records `runtime` and
the image digests. It does not build images.

## A/B (two refs)

`bench/scripts/ab.sh <ref-a> <ref-b> [run.sh args...]` builds each ref in its own
`git worktree`, then alternates `run.sh --no-build` runs (A, B, A, B, ...) with
the same ports and CPU sets. It defaults to `BENCH_LITELLM=0` and
`BENCH_LITELLM_MODE=nodb`, records each binary in `ab-build.json`, and ends with
`bench/scripts/compare.py`, which refuses mismatched machine fingerprints, CPU
sets, profiles or runtimes and marks a p99 delta as a regression only when it is above
+10 % and more than +0.1 ms. `AB_REPEAT` controls the
pairs (default 3); the worktrees and scratch directory are removed on exit.
`ab.sh` compares host binaries only and stops when `BENCH_RUNTIME=container`.

```bash
AB_REPEAT=1 bench/scripts/ab.sh main . --quick
```

## CI

- The `ci` workflow's `bench-crate` job runs `cargo fmt/clippy/test` for
  `bench/mock-upstream`, `bash -n` on the bench shell scripts, the
  `aggregate.py`, `ci_check.py`, `compare.py` and `charts.py` self-tests, the
  `bench/scripts/tests` unit tests on Python 3.12 and `charts.py render --check`
  when `bench/` or `docs/public/charts/` changes. Its `bench-image` job runs
  `docker-bench.sh prepare --check`, builds `bench/Dockerfile` (never pushed)
  and runs the unit tests and self-tests inside the image. Its
  `control-plane` job also runs the `tests/load` helper unit tests; a manual
  `workflow_dispatch` of that workflow runs `load-e2e` (and every other job with
  `full`).
- The `bench` workflow runs `bench/scripts/run.sh --quick` and the Locust smoke
  on every release and by hand, not on push: run `bench/` locally for a change on
  the request path. A `workflow_dispatch` run can choose `profile` (`quick` or `full`), `repeat`
  (repetitions; default 1) and `runtime` (`host`, or `docker` to run
  `docker-bench.sh prepare` and `run`, with results under
  `/var/tmp/lumewarp-bench/results/${RUN_ID}`). It pins `LITELLM_VERSION=1.115.0`, raises
  `ulimit -n`, installs prebuilt, sha256-verified oha 1.16 and caches the
  uv/LiteLLM cache. CI uses the host runtime and sets `BENCH_LITELLM_MODE=nodb`, so it does not pull the
  LiteLLM image or start the throwaway Postgres containers; the runner has 4
  vCPUs, so pinning is disabled and both gateways share the machine (the
  quickstart mode is for local runs). Dispatch inputs are passed to the scripts
  through `env:`.
- The run directory is deterministic: `RUN_ID=<github.run_id>-<run_attempt>`,
  so the benchmark, `ci_check.py` and the step summary all use
  `bench/results/${RUN_ID}` (no mtime-based guessing).
- Every run uploads `bench/results/` as an artifact and appends that run's
  `summary.md` to the job summary.
- `bench/scripts/ci_check.py` hard-fails on: a non-zero `run.sh` exit, any
  Lumewarp scenario with > 1% errors or saturation, Lumewarp non-stream
  overhead p99 > 5 ms (when Lumewarp is not saturated), Lumewarp stream TTFT
  overhead p99 > 10 ms (when not saturated), or Lumewarp's non-stream p99
  overhead being worse than LiteLLM's at the A6 rate (1000 RPS). It also
  reports the LiteLLM mode/spend rows, the Lumewarp mode/usage rows and the
  `sse50k` section; on an `--sse50k`-only run that section replaces the A6 gate
  (errors, a peak below the requested established concurrency, or PSS above
  2048 MiB fail). The `p50` and `soak` profiles are their own sections and are
  exempt from the A6 row / non-stream scenario requirement.
- The absolute A6 thresholds (p99 < 1 ms, ratio ≤ 20%) remain
  `::warning::`-only annotations: GitHub runners are noisy and A6 is judged on
  an idle machine.
- On runners with ≤ 4 CPUs (GitHub-hosted `ubuntu-latest`), Lumewarp
  saturation and >1% error failures are only hard failures at non-stream rates
  ≤ 1000 RPS. Saturation/errors at 5k/10k RPS become warnings, so a manual
  `profile=full` dispatch can run without being dominated by the small runner's
  capacity. Use a bigger runner (or `--cpus` on a local run) to enforce all
  rates.
- CI is for catching gross regressions, not for certifying A6.
