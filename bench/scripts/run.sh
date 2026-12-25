#!/usr/bin/env bash
#
# Benchmark Lumewarp against LiteLLM on this machine.
#
# For each target (mock upstream directly, Lumewarp, LiteLLM) the script runs
# the same offered load: fixed-rate non-streaming chat completions with oha and
# concurrent SSE clients with sse-bench, while sampling CPU/PSS from /proc.
# Results go to bench/results/<UTC timestamp>/ (results.json + summary.md).
#
# The mock, every gateway and the load generator run on disjoint CPU sets
# (BENCH_CPUSET_*, recorded in meta.json). The control plane has its own core,
# separate from both databases. --p50 is the low-load p50 profile; --soak is
# the fixed-rate memory/fd soak.
#
# BENCH_RUNTIME=container runs Lumewarp (standalone gateway, or the control
# plane and gateway through cp_harness.py) and nodb LiteLLM from Docker images
# instead of host processes; container targets are sampled from their cgroup
# (cgroup_sampler.py, memory = anon). Host and container runs are not compared.
#
# Overhead = latency through a gateway - latency direct to the mock upstream at
# the same offered load. Saturation is recorded and flagged, never fatal.
#
# Usage: bench/scripts/run.sh [--quick|--full|--p50|--soak] [--no-build] [-h|--help]
#
# Exit codes: 0 for a completed run (even with saturation flags),
#             2 for infrastructure failure (missing tool/binary, port in use,
#             server failed to start or died mid-run).
#
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BENCH_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd -- "$BENCH_DIR/.." && pwd)"

log() { printf '[bench] %s\n' "$*" >&2; }
die() {
  printf '[bench] ERROR: %s\n' "$*" >&2
  exit 2
}

usage() {
  cat <<'EOF'
Benchmark Lumewarp vs LiteLLM vs the mock upstream directly.

Usage: bench/scripts/run.sh [--quick|--full|--p50|--soak|--sse50k] [--no-build] [-h|--help]

  --quick     1k RPS non-stream (15 s) + stream at concurrency 100 (default)
  --full      300/1000/5000/10000 RPS non-stream (30 s + 5 s warmup) +
              stream at concurrency 100 and 1000 (30 s each)
  --p50       low load: 100 RPS non-stream for BENCH_P50_DURATION (600 s),
              REPEAT 3, once with mock latency 0 and once with MOCK_LATENCY_MS
              (50); standalone Lumewarp with LiteLLM off unless BENCH_LITELLM=1
  --soak      Lumewarp only at BENCH_SOAK_RATE (1000 RPS) for
              BENCH_SOAK_DURATION (3600 s), sampling memory and fds at 1 Hz
  --sse50k    Lumewarp standalone only: SSH-like long SSE streams at
              SSE50K_CONCURRENCY (50000), linear ramp SSE50K_RAMP_SECS (120)
              and hold SSE50K_HOLD_SECS (600) over four mock listeners and
              four client source IPs; reports peak PSS, fds, TTFT and errors
  --no-build  do not run `cargo build --release` for mock/gateway, and in
              BENCH_RUNTIME=container do not build the Lumewarp images (the
              lumewarp-bench/* tags for this commit must already exist)

Each scenario is repeated REPEAT times (1 for --quick, 3 for --full and
--p50), with the per-repetition target order rotated; results report medians.

Environment overrides (defaults):
  BENCH_RUNTIME=host          host: Lumewarp is the host binary (LUMEWARP_BIN),
                              sampled from /proc (PSS); nodb LiteLLM runs with uvx.
                              container: Lumewarp runs from the gateway image
                              (standalone) or the gateway + control-plane images
                              (quickstart, via cp_harness.py), nodb LiteLLM runs
                              LITELLM_IMAGE without a database, and every
                              container target is sampled from its cgroup
                              (memory = anon, no fd count). ab.sh refuses it.
  LUMEWARP_GATEWAY_IMAGE      container runtime: gateway image (pulled if
                              missing); unset builds gateway/Dockerfile from the
                              tree as lumewarp-bench/gateway:<short sha>[-dirty-<hash>]
  LUMEWARP_CP_IMAGE           container runtime: control-plane image (pulled if
                              missing); unset builds control-plane/Dockerfile as
                              lumewarp-bench/control-plane:<short sha>[-dirty-<hash>]
  LUMEWARP_IMAGE_VERSION      shorthand for both: ghcr.io/lumewarp/lumewarp-gateway:<v>
                              and ghcr.io/lumewarp/lumewarp-control-plane:<v>
                              (an explicit *_IMAGE still wins)
  MOCK_PORT=9000              Lumewarp-facing mock upstream port
  LUMEWARP_PORT=4000          Lumewarp listen port
  LITELLM_PORT=4001           LiteLLM listen port
  MOCK_LATENCY_MS=50          mock upstream fixed latency
  MOCK_STREAM_CHUNKS=20       mock SSE chunks per response
  MOCK_CHUNK_INTERVAL_MS=10   delay between mock SSE chunks
  MOCK_HEADERS_FIRST=0        pass --headers-first to the mock (SSE headers
                              before the prefill delay, like vLLM/OpenAI)
  BENCH_AUTH=0                client auth: 1 generates one random key per run,
                              configures it on both gateways and sends it as a
                              bearer (the direct mock target stays open)
  BENCH_OTEL=0                1 exports Lumewarp's traces to a local OTLP sink on
                              OTLP_SINK_PORT (default 4318), at 100% sampling with
                              a queue sized not to drop; report it separately
  BENCH_REWRITE=0             1 adds the target lumewarp-rewrite: the same gateway
                              called as mock-renamed, so every response goes through
                              the model scanner; reported against the lumewarp target
                              (the fast path) in the "Response rewrite" section
  BENCH_MESSAGES=<1 in quickstart --quick/--full, else 0>
                              1 adds POST /v1/messages scenarios (non-stream at
                              MESSAGES_RATES, SSE at MESSAGES_STREAM_CONCURRENCIES)
                              on four targets: direct, lumewarp (a `vllm` upstream,
                              passed through), litellm (Python) and litellm-rust
                              (the same image with LITELLM_RUST_FIRST=true and
                              bench/litellm/config-rust.yaml); reported, not gated.
                              Needs BENCH_LITELLM_MODE=quickstart
  MESSAGES_RATES=<RATES>      offered RPS of the messages non-stream scenario
  MESSAGES_STREAM_CONCURRENCIES=<STREAM_CONCURRENCIES>
                              concurrency of the messages stream scenario
  LITELLM_RUST_PORT=4002      litellm-rust listen port
  BENCH_EMBED_BYTES=0         >0 adds non-stream POST /v1/embeddings with a response of
                              at least this many bytes (model after data), on direct
                              and the lumewarp targets only
  EMBED_RATES="50"            offered RPS of the embeddings scenario
  BENCH_LITELLM=1             0 skips LiteLLM (no A6 ratio; for rewrite-only runs);
                              --p50 and --soak default it to 0, --sse50k forces 0,
                              and --soak refuses 1
  BENCH_LITELLM_MODE=quickstart
                              quickstart: Docker LiteLLM image + throwaway
                              postgres:16, virtual key and spend logs, with the
                              Lumewarp target in control-plane mode (real key,
                              usage reporting) via bench/scripts/cp_harness.py
                              nodb: the old uvx litellm[proxy] without a DB (in
                              BENCH_RUNTIME=container: LITELLM_IMAGE without a
                              DB) and standalone Lumewarp. Defaults to nodb when LiteLLM
                              is not run (BENCH_LITELLM=0, --p50, --soak, --sse50k)
                              or BENCH_POLICY=cheapest-first; set quickstart
                              explicitly to measure the CP instead.
  LITELLM_IMAGE=docker.litellm.ai/berriai/litellm:v$LITELLM_VERSION
                              image used by quickstart mode, and by nodb mode in
                              BENCH_RUNTIME=container (pulled if missing)
  LITELLM_PG_IMAGE=postgres:16  throwaway database image for quickstart mode
  LITELLM_PG_PORT=<free port> host port of that throwaway Postgres (picked at
                              startup; override to pin it)
  LITELLM_HEALTH_TIMEOUT_SECS=300  health wait for the quickstart container
                              (Prisma migrations); nodb uses HEALTH_TIMEOUT_SECS
  LITELLM_SPEND_WAIT_SECS=180 wait at the end for LiteLLM_SpendLogs to reach the
                              load's successful request count before recording it
  LITELLM_SPEND_SETTLE_SECS=60 bounded wait after each LiteLLM scenario for its
                              spend queue to drain before the next target
  LITELLM_SETTLE_SECS=5       settle after unpausing LiteLLM for its scenarios
  BENCH_POLICY=off            cheapest-first: both gateways route one router over
                              five priced deployments with the same cheapest-first
                              policy (Lumewarp: the WASM plugin from
                              LUMEWARP_ROUTER_PLUGIN_DIR; LiteLLM: the custom
                              strategy in bench/litellm/cheapest_first_strategy.py)
  BENCH_POLICY_RUN=           (internal) set by the driver; off/cheapest-first
  LUMEWARP_ROUTER_PLUGIN_DIR=  plugin directory used with BENCH_POLICY=cheapest-first
                              (default gateway/target/plugins/router)
  LITELLM_VERSION=1.115.0     LiteLLM pin (image tag and uvx package; must match
                              bench/litellm/config*.yaml)
  LITELLM_WORKERS=<gateway cores>  LiteLLM --num_workers (size of the gateway cpuset)
  DURATION_SECS               measured duration per scenario (profile default)
  WARMUP_SECS                 non-stream warmup per scenario (full: 5, quick: 0)
  RATES=<profile default>     offered non-stream RPS (full: 300 1000 5000 10000)
  STREAM_CONCURRENCIES="100"  stream concurrency levels
  REPEAT=<profile>            repetitions per scenario (quick 1, full 3)
  SETTLE_SECS=10              idle time after all servers are healthy
  HEALTH_TIMEOUT_SECS=180     per-server health check timeout
  RESULTS_DIR=bench/results   output root
  RUN_ID=<UTC timestamp>      output directory name
  BENCH_CPUSET_GATEWAY        CPUs for every gateway under test (default: the
                              first 4 available; also the LiteLLM worker count)
  BENCH_CPUSET_UPSTREAM       CPUs for the mock upstream (default: next 2)
  BENCH_CPUSET_LOAD           CPUs for oha / sse-bench (default: all remaining)
  BENCH_CPUSET_DB             CPUs for both gateway databases (default: next 1)
  BENCH_CPUSET_CP             CPUs for the control plane (default: next 1,
                              separate from the db core)
                              The default layout needs 10 available CPUs (4
                              gateway + 2 upstream + 1 db + 1 cp + 2 load);
                              below that, pinning is disabled with a warning.
  BENCH_P50_DURATION=600      seconds per p50 scenario
  BENCH_SOAK_RATE=1000        offered RPS of --soak
  BENCH_SOAK_DURATION=3600    seconds of --soak
  BENCH_SOAK_MAX_SLOPE_MB_H=5 memory growth over the last 75% that flags a soak
  SSE50K_CONCURRENCY=50000    --sse50k held streams
  SSE50K_RAMP_SECS=120        linear opening window
  SSE50K_HOLD_SECS=600        steady window after the ramp
  SSE50K_STREAM_MS=<ramp+hold>*1000  mock --stream-duration-ms (0 keeps the
                              fixed MOCK_STREAM_CHUNKS count)
  SSE50K_CHUNK_INTERVAL_MS=1000     mock chunk pacing for those long streams
  SSE50K_TIMEOUT_SECS=<stream/1000+120>  sse-bench per-request timeout
  SSE50K_PROBE_RPS=10         short probe streams per second during the hold;
                              their TTFT is the reported steady TTFT (0 disables)
  SSE50K_SOURCE_IPS="127.0.0.2 127.0.0.3 127.0.0.4 127.0.0.5"
                              client source addresses (each gets one client)
  MOCK_BIN / SSE_BENCH_BIN / LUMEWARP_BIN   override binary paths (LUMEWARP_BIN
                              is not used in BENCH_RUNTIME=container)
EOF
}

PROFILE=quick
BUILD=1
while (($# > 0)); do
  case "$1" in
    --quick)
      PROFILE=quick
      ;;
    --full)
      PROFILE=full
      ;;
    --p50)
      PROFILE=p50
      ;;
    --soak)
      PROFILE=soak
      ;;
    --sse50k)
      PROFILE=sse50k
      ;;
    --no-build)
      BUILD=0
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      die "unknown argument: $1 (try --help)"
      ;;
  esac
  shift
done

# --------------------------------------------------------------------------- #
# Knobs
# --------------------------------------------------------------------------- #

MOCK_PORT="${MOCK_PORT:-9000}"
LUMEWARP_PORT="${LUMEWARP_PORT:-4000}"
LITELLM_PORT="${LITELLM_PORT:-4001}"
MOCK_LATENCY_MS="${MOCK_LATENCY_MS:-50}"
MOCK_STREAM_CHUNKS="${MOCK_STREAM_CHUNKS:-20}"
MOCK_CHUNK_INTERVAL_MS="${MOCK_CHUNK_INTERVAL_MS:-10}"
MOCK_HEADERS_FIRST="${MOCK_HEADERS_FIRST:-0}"
BENCH_AUTH="${BENCH_AUTH:-0}"
BENCH_OTEL="${BENCH_OTEL:-0}"
OTLP_SINK_PORT="${OTLP_SINK_PORT:-4318}"
BENCH_REWRITE="${BENCH_REWRITE:-0}"
BENCH_EMBED_BYTES="${BENCH_EMBED_BYTES:-0}"
EMBED_RATES="${EMBED_RATES:-50}"
if [[ -z "${BENCH_LITELLM+x}" ]]; then
  case "$PROFILE" in
    p50 | soak) BENCH_LITELLM=0 ;;
    *) BENCH_LITELLM=1 ;;
  esac
fi
BENCH_POLICY="${BENCH_POLICY:-off}"
LUMEWARP_ROUTER_PLUGIN_DIR="${LUMEWARP_ROUTER_PLUGIN_DIR:-$REPO_ROOT/gateway/target/plugins/router}"
LITELLM_VERSION="${LITELLM_VERSION:-1.115.0}"
BENCH_LITELLM_MODE="${BENCH_LITELLM_MODE:-}"
LITELLM_IMAGE="${LITELLM_IMAGE:-docker.litellm.ai/berriai/litellm:v${LITELLM_VERSION}}"
LITELLM_PG_IMAGE="${LITELLM_PG_IMAGE:-postgres:16}"
LITELLM_PG_PORT="${LITELLM_PG_PORT:-$(python3 -I -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')}"
LITELLM_HEALTH_TIMEOUT_SECS="${LITELLM_HEALTH_TIMEOUT_SECS:-300}"
LITELLM_SPEND_WAIT_SECS="${LITELLM_SPEND_WAIT_SECS:-180}"
LITELLM_SPEND_SETTLE_SECS="${LITELLM_SPEND_SETTLE_SECS:-60}"
LITELLM_SETTLE_SECS="${LITELLM_SETTLE_SECS:-5}"
LITELLM_RUST_PORT="${LITELLM_RUST_PORT:-4002}"
BENCH_MESSAGES="${BENCH_MESSAGES:-}"
# The /v1/messages model on every target: a Claude name LiteLLM's bundled cost
# map prices (its Rust spend writer refuses an unknown one); the mock answers
# any name.
MESSAGES_MODEL="claude-sonnet-4-5"
SSE50K_CONCURRENCY="${SSE50K_CONCURRENCY:-50000}"
SSE50K_RAMP_SECS="${SSE50K_RAMP_SECS:-120}"
SSE50K_HOLD_SECS="${SSE50K_HOLD_SECS:-600}"
SSE50K_STREAM_MS="${SSE50K_STREAM_MS:-$(((SSE50K_RAMP_SECS + SSE50K_HOLD_SECS) * 1000))}"
SSE50K_CHUNK_INTERVAL_MS="${SSE50K_CHUNK_INTERVAL_MS:-1000}"
SSE50K_TIMEOUT_SECS="${SSE50K_TIMEOUT_SECS:-$((SSE50K_STREAM_MS / 1000 + 120))}"
SSE50K_PROBE_RPS="${SSE50K_PROBE_RPS:-10}"
SSE50K_SOURCE_IPS="${SSE50K_SOURCE_IPS:-127.0.0.2 127.0.0.3 127.0.0.4 127.0.0.5}"
read -r -a SSE50K_SOURCE_IP_LIST <<< "${SSE50K_SOURCE_IPS//,/ }"
SSE50K_SOURCE_IPS="${SSE50K_SOURCE_IP_LIST[*]}"
MOCK_LISTENERS=1
if [[ "$PROFILE" == "sse50k" ]]; then
  MOCK_LISTENERS=4
fi
BENCH_P50_DURATION="${BENCH_P50_DURATION:-600}"
BENCH_SOAK_RATE="${BENCH_SOAK_RATE:-1000}"
BENCH_SOAK_DURATION="${BENCH_SOAK_DURATION:-3600}"
BENCH_SOAK_MAX_SLOPE_MB_H="${BENCH_SOAK_MAX_SLOPE_MB_H:-5}"
HEALTH_TIMEOUT_SECS="${HEALTH_TIMEOUT_SECS:-180}"
SETTLE_SECS="${SETTLE_SECS:-10}"
RESULTS_DIR="${RESULTS_DIR:-}"
BENCH_IN_DOCKER="${BENCH_IN_DOCKER:-0}"
case "$BENCH_IN_DOCKER" in
  0 | 1) ;;
  *) die "BENCH_IN_DOCKER must be 0 or 1 (got: $BENCH_IN_DOCKER)" ;;
esac
BENCH_SHARED_DIR="${BENCH_SHARED_DIR:-/var/tmp/lumewarp-bench}"
BENCH_HOST_MARKER="${BENCH_HOST_MARKER:-}"
BENCH_HOST_NPROC="${BENCH_HOST_NPROC:-}"
BENCH_HOST_CPU_SPEC="${BENCH_HOST_CPU_SPEC:-}"
BENCH_HOST_UID="${BENCH_HOST_UID:-}"
BENCH_HOST_GID="${BENCH_HOST_GID:-}"
BENCH_RUNTIME="${BENCH_RUNTIME:-host}"
if [[ "$BENCH_IN_DOCKER" == "1" ]]; then
  BENCH_RUNTIME="container"
  BUILD=0
  META_RUNTIME="docker"
  if [[ -z "$RESULTS_DIR" ]]; then
    RESULTS_DIR="$BENCH_SHARED_DIR/results"
  fi
else
  case "$BENCH_RUNTIME" in
    host | container) ;;
    *) die "BENCH_RUNTIME must be host or container (got: $BENCH_RUNTIME)" ;;
  esac
  META_RUNTIME="$BENCH_RUNTIME"
  if [[ -z "$RESULTS_DIR" ]]; then
    RESULTS_DIR="$BENCH_DIR/results"
  fi
fi
if [[ "$BENCH_IN_DOCKER" == "1" ]]; then
  [[ -n "$BENCH_SHARED_DIR" && "$BENCH_SHARED_DIR" == /* ]] ||
    die "in docker mode (BENCH_IN_DOCKER=1), BENCH_SHARED_DIR must be an absolute path (got: ${BENCH_SHARED_DIR:-<empty>})"
  RESOLVED_SHARED_DIR="$(python3 -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$BENCH_SHARED_DIR")"
  RESOLVED_RESULTS_DIR="$(python3 -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$RESULTS_DIR")"
  if [[ "$RESOLVED_RESULTS_DIR" != "$RESOLVED_SHARED_DIR" && "$RESOLVED_RESULTS_DIR" != "$RESOLVED_SHARED_DIR/"* ]]; then
    die "in docker mode (BENCH_IN_DOCKER=1), RESULTS_DIR ($RESULTS_DIR) must be inside BENCH_SHARED_DIR ($BENCH_SHARED_DIR) so sibling containers can bind-mount run files"
  fi
  [[ -d "$RESOLVED_SHARED_DIR" ]] ||
    die "in docker mode (BENCH_IN_DOCKER=1), BENCH_SHARED_DIR ($BENCH_SHARED_DIR) does not exist; bind-mount it at the identical path on host and container"
  HOST_MARKER_FILE="$RESOLVED_SHARED_DIR/.host-marker"
  if [[ ! -f "$HOST_MARKER_FILE" || -z "$BENCH_HOST_MARKER" ]]; then
    die "BENCH_SHARED_DIR ($BENCH_SHARED_DIR) is not verified as a host-shared mount (missing .host-marker or BENCH_HOST_MARKER; run via bench/scripts/docker-bench.sh run)"
  fi
  ACTUAL_HOST_MARKER="$(tr -d '\r\n' <"$HOST_MARKER_FILE")"
  if [[ "$ACTUAL_HOST_MARKER" != "$BENCH_HOST_MARKER" ]]; then
    die "BENCH_SHARED_DIR ($BENCH_SHARED_DIR) host marker mismatch (is $BENCH_SHARED_DIR bind-mounted from the host at the identical path?)"
  fi
fi
LUMEWARP_IMAGE_VERSION="${LUMEWARP_IMAGE_VERSION:-}"
LUMEWARP_GATEWAY_IMAGE="${LUMEWARP_GATEWAY_IMAGE:-}"
LUMEWARP_CP_IMAGE="${LUMEWARP_CP_IMAGE:-}"
if [[ -n "$LUMEWARP_IMAGE_VERSION" ]]; then
  LUMEWARP_GATEWAY_IMAGE="${LUMEWARP_GATEWAY_IMAGE:-ghcr.io/lumewarp/lumewarp-gateway:$LUMEWARP_IMAGE_VERSION}"
  LUMEWARP_CP_IMAGE="${LUMEWARP_CP_IMAGE:-ghcr.io/lumewarp/lumewarp-control-plane:$LUMEWARP_IMAGE_VERSION}"
fi
LUMEWARP_GATEWAY_IMAGE_DIGEST=""
LUMEWARP_CP_IMAGE_DIGEST=""
# Raised for every gateway container (Lumewarp and LiteLLM nodb); --sse50k needs
# two fds per held stream inside the gateway.
CONTAINER_NOFILE=1048576

MOCK_BIN="${MOCK_BIN:-$BENCH_DIR/mock-upstream/target/release/mock-upstream}"
SSE_BENCH_BIN="${SSE_BENCH_BIN:-$BENCH_DIR/mock-upstream/target/release/sse-bench}"
LUMEWARP_BIN="${LUMEWARP_BIN:-$REPO_ROOT/gateway/target/release/lumewarp}"

# --------------------------------------------------------------------------- #
# CPU layout
# --------------------------------------------------------------------------- #

# Every compared server, the control plane and the load generator get
# disjoint CPU sets, so a gateway never competes with the load generator. The
# default layout needs 10 available CPUs: 4 gateway + 2 upstream + 1 db + 1 cp
# + 2 load. The control plane has its own core; both gateway Postgres instances
# share the db core, and quickstart pauses one side while the other is
# measured. On smaller machines pinning is disabled (the CI runner has 4
# vCPUs), and an explicit set that does not fit fails instead. A later LiteLLM
# Docker startup reuses the exported sets with
# `docker run $(docker_cpuset_args gateway) ...`.

cpuset_expand() {
  local spec="$1" part lo hi i
  local -a parts=()
  IFS=',' read -r -a parts <<< "$spec"
  for part in "${parts[@]}"; do
    if [[ "$part" =~ ^([0-9]+)-([0-9]+)$ ]]; then
      lo="${BASH_REMATCH[1]}"
      hi="${BASH_REMATCH[2]}"
      (( lo <= hi )) || return 1
      for (( i = lo; i <= hi; i++ )); do printf '%s\n' "$i"; done
    elif [[ "$part" =~ ^[0-9]+$ ]]; then
      printf '%s\n' "$part"
    else
      return 1
    fi
  done
}

cpuset_count() {
  local count
  cpuset_expand "$1" >/dev/null 2>&1 || return 1
  count="$(cpuset_expand "$1" | wc -l)"
  (( count > 0 )) || return 1
  printf '%s' "$count"
}

_cpuset_range() {
  if (( $1 == $2 )); then printf '%s' "$1"; else printf '%s-%s' "$1" "$2"; fi
}

# A "start count" slice of the available CPUs, compacted to "a-b,c" form.
cpuset_slice() {
  local start="$1" count="$2" i idx begin=-1 prev=-1 out=""
  for (( i = start; i < start + count; i++ )); do
    idx="${AVAILABLE_CPUS[$i]}"
    if (( begin < 0 )); then
      begin=$idx
      prev=$idx
    elif (( idx == prev + 1 )); then
      prev=$idx
    else
      out+="${out:+,}$(_cpuset_range "$begin" "$prev")"
      begin=$idx
      prev=$idx
    fi
  done
  if (( begin >= 0 )); then
    out+="${out:+,}$(_cpuset_range "$begin" "$prev")"
  fi
  printf '%s' "$out"
}

AVAILABLE_CPUS=()
AVAILABLE_CPU_SPEC=""
RUNNER_CPUS=()
RUNNER_CPU_SPEC=""
read_available_cpus() {
  local runner_spec="" spec=""
  if command -v taskset >/dev/null 2>&1; then
    runner_spec="$(taskset -pc $$ 2>/dev/null | sed 's/^.*: //')" || runner_spec=""
  fi
  [[ -n "$runner_spec" ]] || runner_spec="0-$(( $(nproc) - 1 ))"
  RUNNER_CPU_SPEC="$runner_spec"
  mapfile -t RUNNER_CPUS < <(cpuset_expand "$runner_spec") ||
    die "cannot parse the CPU affinity list: $runner_spec"
  (( ${#RUNNER_CPUS[@]} > 0 )) || die "no usable CPUs in the affinity list: $runner_spec"

  if [[ "$BENCH_IN_DOCKER" == "1" ]]; then
    if [[ -n "$BENCH_HOST_CPU_SPEC" ]]; then
      spec="$BENCH_HOST_CPU_SPEC"
    elif [[ -n "$BENCH_HOST_NPROC" ]]; then
      [[ "$BENCH_HOST_NPROC" =~ ^[1-9][0-9]*$ ]] ||
        die "BENCH_HOST_NPROC must be a positive integer (got: $BENCH_HOST_NPROC)"
      spec="0-$((BENCH_HOST_NPROC - 1))"
    else
      spec="$runner_spec"
    fi
  else
    spec="$runner_spec"
  fi
  AVAILABLE_CPU_SPEC="$spec"
  mapfile -t AVAILABLE_CPUS < <(cpuset_expand "$spec") ||
    die "cannot parse the CPU affinity list: $spec"
  (( ${#AVAILABLE_CPUS[@]} > 0 )) || die "no usable CPUs in the affinity list: $spec"
}

declare -A CPUSET_OWNER=()
validate_cpuset() {
  local role="$1" spec="$2" cpu owner
  local -a cpus=()
  [[ -n "$spec" ]] || die "BENCH_CPUSET_$role is empty"
  cpuset_expand "$spec" >/dev/null 2>&1 ||
    die "BENCH_CPUSET_$role is not a CPU list like 0-3,6 (got: $spec)"
  mapfile -t cpus < <(cpuset_expand "$spec")
  for cpu in "${cpus[@]}"; do
    [[ " ${AVAILABLE_CPUS[*]} " == *" $cpu "* ]] ||
      die "BENCH_CPUSET_$role uses CPU $cpu, outside the available affinity list ($AVAILABLE_CPU_SPEC)"
    if [[ "$BENCH_IN_DOCKER" == "1" && ("$role" == "UPSTREAM" || "$role" == "LOAD") ]]; then
      [[ " ${RUNNER_CPUS[*]} " == *" $cpu "* ]] ||
        die "BENCH_CPUSET_$role uses CPU $cpu, outside the runner container's affinity ($RUNNER_CPU_SPEC)"
    fi
    owner="${CPUSET_OWNER[$cpu]:-}"
    if [[ -n "$owner" && "$owner" != "$role" ]]; then
      die "BENCH_CPUSET_$role ($spec) overlaps BENCH_CPUSET_$owner"
    fi
    CPUSET_OWNER[$cpu]="$role"
  done
}

# For a later Docker-based LiteLLM (and its Postgres): `docker run
# $(docker_cpuset_args gateway) ...` / `$(docker_cpuset_args db)`.
docker_cpuset_args() {
  local role="${1:-gateway}" set=""
  [[ "$CPUSET_MODE" == "on" ]] || return 0
  case "$role" in
    gateway) set="$BENCH_CPUSET_GATEWAY" ;;
    upstream) set="$BENCH_CPUSET_UPSTREAM" ;;
    load) set="$BENCH_CPUSET_LOAD" ;;
    db) set="$BENCH_CPUSET_DB" ;;
    *) die "docker_cpuset_args: unknown role $role" ;;
  esac
  printf '%s\n' "--cpuset-cpus=$set"
}

EXPLICIT_CPUSETS=0
for cpuset_role in GATEWAY UPSTREAM LOAD DB CP; do
  cpuset_var="BENCH_CPUSET_$cpuset_role"
  [[ -n "${!cpuset_var:-}" ]] && EXPLICIT_CPUSETS=1
done

read_available_cpus
NCPU_AVAILABLE=${#AVAILABLE_CPUS[@]}
CPUSET_MODE=disabled
if (( EXPLICIT_CPUSETS == 0 )); then
  if (( NCPU_AVAILABLE >= 10 )); then
    CPUSET_MODE="on"
    BENCH_CPUSET_GATEWAY="$(cpuset_slice 0 4)"
    BENCH_CPUSET_UPSTREAM="$(cpuset_slice 4 2)"
    BENCH_CPUSET_DB="$(cpuset_slice 6 1)"
    BENCH_CPUSET_CP="$(cpuset_slice 7 1)"
    BENCH_CPUSET_LOAD="$(cpuset_slice 8 $((NCPU_AVAILABLE - 8)))"
  else
    BENCH_CPUSET_GATEWAY=""
    BENCH_CPUSET_UPSTREAM=""
    BENCH_CPUSET_LOAD=""
    BENCH_CPUSET_DB=""
    BENCH_CPUSET_CP=""
    log "warning: ${NCPU_AVAILABLE} CPUs available; the default cpuset layout needs 10 (4 gateway + 2 upstream + 1 db + 1 cp + 2 load). CPU pinning is disabled and every process shares the machine."
  fi
else
  (( NCPU_AVAILABLE >= 10 )) ||
    die "explicit BENCH_CPUSET_* sets need at least 10 available CPUs (4 gateway + 2 upstream + 1 db + 1 cp + 2 load) for the unset roles; this machine has ${NCPU_AVAILABLE} (affinity ${AVAILABLE_CPU_SPEC})"
  CPUSET_MODE="on"
  [[ -n "${BENCH_CPUSET_GATEWAY:-}" ]] || BENCH_CPUSET_GATEWAY="$(cpuset_slice 0 4)"
  [[ -n "${BENCH_CPUSET_UPSTREAM:-}" ]] || BENCH_CPUSET_UPSTREAM="$(cpuset_slice 4 2)"
  [[ -n "${BENCH_CPUSET_DB:-}" ]] || BENCH_CPUSET_DB="$(cpuset_slice 6 1)"
  [[ -n "${BENCH_CPUSET_CP:-}" ]] || BENCH_CPUSET_CP="$(cpuset_slice 7 1)"
  [[ -n "${BENCH_CPUSET_LOAD:-}" ]] || BENCH_CPUSET_LOAD="$(cpuset_slice 8 $((NCPU_AVAILABLE - 8)))"
fi

if [[ "$CPUSET_MODE" == "on" ]]; then
  command -v taskset >/dev/null 2>&1 ||
    die "taskset is required for CPU pinning (util-linux); install it, or run on a machine with fewer than 10 CPUs where pinning defaults to off"
  validate_cpuset GATEWAY "$BENCH_CPUSET_GATEWAY"
  validate_cpuset UPSTREAM "$BENCH_CPUSET_UPSTREAM"
  validate_cpuset LOAD "$BENCH_CPUSET_LOAD"
  validate_cpuset DB "$BENCH_CPUSET_DB"
  validate_cpuset CP "$BENCH_CPUSET_CP"
  log "cpusets: gateway=$BENCH_CPUSET_GATEWAY upstream=$BENCH_CPUSET_UPSTREAM load=$BENCH_CPUSET_LOAD db=$BENCH_CPUSET_DB cp=$BENCH_CPUSET_CP"
else
  log "cpusets: disabled (every process shares ${AVAILABLE_CPU_SPEC})"
fi
export BENCH_CPUSET_GATEWAY BENCH_CPUSET_UPSTREAM BENCH_CPUSET_LOAD BENCH_CPUSET_DB BENCH_CPUSET_CP CPUSET_MODE

if [[ "$CPUSET_MODE" == "on" ]]; then
  LITELLM_WORKERS="${LITELLM_WORKERS:-$(cpuset_count "$BENCH_CPUSET_GATEWAY")}"
else
  LITELLM_WORKERS="${LITELLM_WORKERS:-${BENCH_HOST_NPROC:-$(nproc)}}"
fi

P50_RATE=100
case "$PROFILE" in
  quick)
    DEFAULT_RATES="1000"
    DEFAULT_DURATION=15
    DEFAULT_WARMUP=0
    DEFAULT_REPEAT=1
    DEFAULT_STREAM_CONCURRENCIES="100"
    ;;
  full)
    DEFAULT_RATES="300 1000 5000 10000"
    DEFAULT_DURATION=30
    DEFAULT_WARMUP=5
    DEFAULT_REPEAT=3
    DEFAULT_STREAM_CONCURRENCIES="100 1000"
    ;;
  p50)
    DEFAULT_RATES="$P50_RATE"
    DEFAULT_DURATION="$BENCH_P50_DURATION"
    DEFAULT_WARMUP=0
    DEFAULT_REPEAT=3
    DEFAULT_STREAM_CONCURRENCIES="100"
    ;;
  soak)
    DEFAULT_RATES="$BENCH_SOAK_RATE"
    DEFAULT_DURATION="$BENCH_SOAK_DURATION"
    DEFAULT_WARMUP=0
    DEFAULT_REPEAT=1
    DEFAULT_STREAM_CONCURRENCIES="100"
    ;;
  sse50k)
    # The profile does not run the non-stream/stream loops; these keep the
    # shared validation and meta/config writer happy.
    DEFAULT_RATES="1000"
    DEFAULT_DURATION=1
    DEFAULT_WARMUP=0
    DEFAULT_REPEAT=1
    DEFAULT_STREAM_CONCURRENCIES="100"
    ;;
esac
read -r -a RATE_LIST <<< "${RATES:-$DEFAULT_RATES}"
read -r -a STREAM_CONCURRENCY_LIST <<< "${STREAM_CONCURRENCIES:-$DEFAULT_STREAM_CONCURRENCIES}"
DURATION_SECS="${DURATION_SECS:-$DEFAULT_DURATION}"
WARMUP_SECS="${WARMUP_SECS:-$DEFAULT_WARMUP}"
REPEAT="${REPEAT:-$DEFAULT_REPEAT}"

(( ${#RATE_LIST[@]} > 0 )) || die "no non-stream rates configured"
(( ${#STREAM_CONCURRENCY_LIST[@]} > 0 )) || die "no stream concurrency levels configured"
for rate in "${RATE_LIST[@]}"; do
  [[ "$rate" =~ ^[1-9][0-9]*$ ]] || die "invalid non-stream rate: $rate (positive integer required)"
done
for concurrency in "${STREAM_CONCURRENCY_LIST[@]}"; do
  [[ "$concurrency" =~ ^[1-9][0-9]*$ ]] || die "invalid stream concurrency: $concurrency (positive integer required)"
done
read -r -a MESSAGES_RATE_LIST <<< "${MESSAGES_RATES:-${RATE_LIST[*]}}"
read -r -a MESSAGES_STREAM_CONCURRENCY_LIST <<< "${MESSAGES_STREAM_CONCURRENCIES:-${STREAM_CONCURRENCY_LIST[*]}}"
for rate in "${MESSAGES_RATE_LIST[@]}"; do
  [[ "$rate" =~ ^[1-9][0-9]*$ ]] || die "invalid MESSAGES_RATES entry: $rate (positive integer required)"
done
for concurrency in "${MESSAGES_STREAM_CONCURRENCY_LIST[@]}"; do
  [[ "$concurrency" =~ ^[1-9][0-9]*$ ]] || die "invalid MESSAGES_STREAM_CONCURRENCIES entry: $concurrency (positive integer required)"
done
(( DURATION_SECS > 0 )) || die "DURATION_SECS must be > 0"
(( MOCK_LATENCY_MS >= 0 )) || die "MOCK_LATENCY_MS must be >= 0"
P50_LATENCY_LIST=(0)
if (( MOCK_LATENCY_MS != 0 )); then
  P50_LATENCY_LIST+=("$MOCK_LATENCY_MS")
fi
[[ "$BENCH_P50_DURATION" =~ ^[1-9][0-9]*$ ]] || die "BENCH_P50_DURATION must be a positive integer"
[[ "$BENCH_SOAK_RATE" =~ ^[1-9][0-9]*$ ]] || die "BENCH_SOAK_RATE must be a positive integer"
[[ "$BENCH_SOAK_DURATION" =~ ^[1-9][0-9]*$ ]] || die "BENCH_SOAK_DURATION must be a positive integer"
[[ "$BENCH_SOAK_MAX_SLOPE_MB_H" =~ ^[0-9]+([.][0-9]+)?$ ]] ||
  die "BENCH_SOAK_MAX_SLOPE_MB_H must be a non-negative number"
[[ "$LITELLM_PG_PORT" =~ ^[1-9][0-9]*$ ]] || die "LITELLM_PG_PORT must be a port number"
for settle_pair in \
  "LITELLM_SPEND_WAIT_SECS:$LITELLM_SPEND_WAIT_SECS" \
  "LITELLM_SPEND_SETTLE_SECS:$LITELLM_SPEND_SETTLE_SECS" \
  "LITELLM_SETTLE_SECS:$LITELLM_SETTLE_SECS"; do
  settle_name="${settle_pair%%:*}"
  settle_value="${settle_pair#*:}"
  [[ "$settle_value" =~ ^[0-9]+$ ]] || die "$settle_name must be a non-negative integer (got: $settle_value)"
done
unset settle_pair settle_name settle_value
for sse50k_pair in \
  "SSE50K_CONCURRENCY:$SSE50K_CONCURRENCY" \
  "SSE50K_RAMP_SECS:$SSE50K_RAMP_SECS" \
  "SSE50K_HOLD_SECS:$SSE50K_HOLD_SECS" \
  "SSE50K_CHUNK_INTERVAL_MS:$SSE50K_CHUNK_INTERVAL_MS" \
  "SSE50K_TIMEOUT_SECS:$SSE50K_TIMEOUT_SECS" \
  "SSE50K_PROBE_RPS:$SSE50K_PROBE_RPS" \
  "SSE50K_STREAM_MS:$SSE50K_STREAM_MS"; do
  sse50k_name="${sse50k_pair%%:*}"
  sse50k_value="${sse50k_pair#*:}"
  [[ "$sse50k_value" =~ ^[0-9]+$ ]] || die "$sse50k_name must be a non-negative integer (got: $sse50k_value)"
done
unset sse50k_pair sse50k_name sse50k_value
(( ${#SSE50K_SOURCE_IP_LIST[@]} > 0 )) || die "SSE50K_SOURCE_IPS is empty"
(( SSE50K_CONCURRENCY > 0 )) || die "SSE50K_CONCURRENCY must be positive"
(( SSE50K_HOLD_SECS > 0 )) || die "SSE50K_HOLD_SECS must be positive"
(( SSE50K_TIMEOUT_SECS > 0 )) || die "SSE50K_TIMEOUT_SECS must be positive"
(( SSE50K_PROBE_RPS <= 100 )) || die "SSE50K_PROBE_RPS must be at most 100"
if [[ "$PROFILE" == "sse50k" ]]; then
  # Long streams with the default 10 ms chunk interval would emit millions of
  # events per second across 50k streams; pace them at one second unless the
  # operator set the profile-specific knob.
  MOCK_CHUNK_INTERVAL_MS="$SSE50K_CHUNK_INTERVAL_MS"
fi
if [[ "$PROFILE" == "p50" || "$PROFILE" == "soak" ]]; then
  if (( BENCH_REWRITE )); then
    log "warning: BENCH_REWRITE is ignored by --${PROFILE}"
  fi
  if (( BENCH_EMBED_BYTES > 0 )); then
    log "warning: BENCH_EMBED_BYTES is ignored by --${PROFILE}"
  fi
fi
[[ "$REPEAT" =~ ^[1-9][0-9]*$ ]] || die "REPEAT must be a positive integer"
[[ "$MOCK_HEADERS_FIRST" == "0" || "$MOCK_HEADERS_FIRST" == "1" ]] ||
  die "MOCK_HEADERS_FIRST must be 0 or 1"
case "$BENCH_AUTH" in
  0) AUTH=0 ;;
  1) AUTH=1 ;;
  *) die "BENCH_AUTH must be 0 or 1 (got: $BENCH_AUTH)" ;;
esac
case "$BENCH_OTEL" in
  0|1) ;;
  *) die "BENCH_OTEL must be 0 or 1 (got: $BENCH_OTEL)" ;;
esac
case "$BENCH_REWRITE" in
  0|1) ;;
  *) die "BENCH_REWRITE must be 0 or 1 (got: $BENCH_REWRITE)" ;;
esac
case "$BENCH_LITELLM" in
  0|1) ;;
  *) die "BENCH_LITELLM must be 0 or 1 (got: $BENCH_LITELLM)" ;;
esac
if [[ "$PROFILE" == "soak" ]] && (( BENCH_LITELLM )); then
  die "--soak measures Lumewarp only; unset BENCH_LITELLM or set it to 0"
fi
case "$BENCH_POLICY" in
  off | cheapest-first) ;;
  *) die "BENCH_POLICY must be off or cheapest-first (got: $BENCH_POLICY)" ;;
esac
[[ "$BENCH_EMBED_BYTES" =~ ^[0-9]+$ ]] || die "BENCH_EMBED_BYTES must be a byte count"
read -r -a EMBED_RATE_LIST <<< "$EMBED_RATES"
for rate in "${EMBED_RATE_LIST[@]}"; do
  [[ "$rate" =~ ^[1-9][0-9]*$ ]] || die "invalid embeddings rate: $rate (positive integer required)"
done

# LiteLLM mode: quickstart (realistic: Docker image, Postgres, virtual key,
# spend logs, and a control-plane Lumewarp) is the default only when LiteLLM
# actually runs. Without LiteLLM (BENCH_LITELLM=0, --p50, --soak, --sse50k) the
# target is standalone unless quickstart is set explicitly; the cheapest-first
# policy comparison also stays on nodb.
if [[ -z "$BENCH_LITELLM_MODE" ]]; then
  if [[ "$PROFILE" == "sse50k" || "$PROFILE" == "p50" || "$PROFILE" == "soak" ||
    "$BENCH_POLICY" == "cheapest-first" || "$BENCH_LITELLM" == 0 ]]; then
    BENCH_LITELLM_MODE=nodb
  else
    BENCH_LITELLM_MODE=quickstart
  fi
fi
case "$BENCH_LITELLM_MODE" in
  quickstart | nodb) ;;
  *) die "BENCH_LITELLM_MODE must be quickstart or nodb (got: $BENCH_LITELLM_MODE)" ;;
esac
if [[ "$PROFILE" == "sse50k" ]]; then
  BENCH_LITELLM=0
fi
if [[ "$BENCH_POLICY" == "cheapest-first" && "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
  die "BENCH_POLICY=cheapest-first is only supported in BENCH_LITELLM_MODE=nodb (it defines its own five-deployment configs)"
fi
if [[ "$BENCH_REWRITE" == 1 && "$BENCH_LITELLM_MODE" == "quickstart" &&
  ("$PROFILE" == "quick" || "$PROFILE" == "full") ]]; then
  die "BENCH_REWRITE=1 needs BENCH_LITELLM_MODE=nodb (lumewarp-rewrite lives in the standalone config)"
fi
if [[ "$BENCH_OTEL" == 1 && "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
  die "BENCH_OTEL=1 needs BENCH_LITELLM_MODE=nodb (the control-plane harness does not forward OTEL env)"
fi
if [[ "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
  LUMEWARP_MODE=control-plane
  if [[ "$BENCH_AUTH" == 1 ]]; then
    log "BENCH_AUTH is implied by quickstart mode (Lumewarp API key, LiteLLM virtual key); it is ignored"
  fi
else
  LUMEWARP_MODE=standalone
fi
if [[ "$BENCH_LITELLM_MODE" == "quickstart" && $BENCH_LITELLM == 0 ]]; then
  log "lumewarp still runs in control-plane mode (quickstart counterpart); LiteLLM is skipped"
fi
# /v1/messages with LiteLLM's Rust gateway: on by default where its counterpart
# exists (quickstart LiteLLM in --quick/--full); the scenarios are reported but
# never part of the A6 gate.
if [[ -z "$BENCH_MESSAGES" ]]; then
  if [[ ("$PROFILE" == "quick" || "$PROFILE" == "full") &&
    "$BENCH_LITELLM_MODE" == "quickstart" && "$BENCH_LITELLM" == 1 ]]; then
    BENCH_MESSAGES=1
  else
    BENCH_MESSAGES=0
  fi
fi
case "$BENCH_MESSAGES" in
  0) ;;
  1)
    [[ "$PROFILE" == "quick" || "$PROFILE" == "full" ]] ||
      die "BENCH_MESSAGES=1 runs only with --quick or --full"
    [[ "$BENCH_LITELLM_MODE" == "quickstart" && "$BENCH_LITELLM" == 1 ]] ||
      die "BENCH_MESSAGES=1 needs BENCH_LITELLM_MODE=quickstart with LiteLLM running (litellm-rust is the quickstart image)"
    ;;
  *) die "BENCH_MESSAGES must be 0 or 1 (got: $BENCH_MESSAGES)" ;;
esac
AUTH_MODE="off"
BENCH_API_KEY=""
BENCH_API_KEY_SHA256=""
LUMEWARP_API_KEY=""
LITELLM_API_KEY=""
if (( AUTH )) || [[ "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
  AUTH_MODE="on"
fi

RUN_ID="${RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
[[ "$RUN_ID" =~ ^[A-Za-z0-9._-]+$ ]] || die "invalid RUN_ID: $RUN_ID"

REQUEST_BODY='{"model":"mock","messages":[{"role":"user","content":"benchmark"}],"max_tokens":16,"temperature":0}'
EMBED_BODY='{"model":"mock-embedding","input":"benchmark"}'
MESSAGES_BODY="{\"model\":\"${MESSAGES_MODEL}\",\"max_tokens\":16,\"messages\":[{\"role\":\"user\",\"content\":\"benchmark\"}]}"
MODEL="mock"
# /v1/embeddings needs a model of type embedding (bench/lumewarp/config.yaml).
EMBED_MODEL="mock-embedding"
# `<model>-renamed` routes to the same pool as `<model>`; only the called name
# differs from upstream_model, so the response `model` is rewritten.

# --------------------------------------------------------------------------- #
# Process-tree helpers (LiteLLM forks workers, uvx wraps the real server)
# --------------------------------------------------------------------------- #

tree_pids() {
  local root="$1"
  local -a queue=("$root") out=()
  local -A seen=()
  local pid child ppid stat_file
  while (( ${#queue[@]} > 0 )); do
    pid="${queue[0]}"
    queue=("${queue[@]:1}")
    [[ -n "${seen[$pid]:-}" ]] && continue
    seen["$pid"]=1
    [[ -d "/proc/$pid" ]] && out+=("$pid")
    for stat_file in /proc/[0-9]*/stat; do
      child="${stat_file#/proc/}"
      child="${child%/stat}"
      ppid=""
      if [[ -r "$stat_file" ]]; then
        local raw
        raw="$(<"$stat_file")" || continue
        # Drop the pid and the parenthesised comm, then fields are
        # "state ppid ...". cut on the *last* ')' (comm may contain spaces).
        raw="${raw##*)}"
        # shellcheck disable=SC2086 # intentional word splitting of stat fields
        set -- $raw
        ppid="${2:-}"
      fi
      [[ -n "$ppid" && "$ppid" == "$pid" ]] && queue+=("$child")
    done
  done
  (( ${#out[@]} > 0 )) && printf '%s\n' "${out[@]}"
}

kill_tree() {
  local root="$1" sig="${2:-TERM}"
  local -a pids=()
  local i
  mapfile -t pids < <(tree_pids "$root")
  for (( i = ${#pids[@]} - 1; i >= 0; i-- )); do
    kill -s "$sig" "${pids[$i]}" 2>/dev/null || true
  done
}

# Run a command pinned to one of the CPU sets (a no-op when the machine is too
# small for the default layout and pinning is disabled). The load generator
# and every server go through this; samplers and health checks stay unpinned.
pinned() {
  local set="$1"
  shift
  if [[ "$CPUSET_MODE" == "on" ]]; then
    taskset -c "$set" "$@"
  else
    "$@"
  fi
}

# --------------------------------------------------------------------------- #
# Tooling and build
# --------------------------------------------------------------------------- #

REQUIRED_TOOLS=(oha curl python3 nproc)
if [[ "$BENCH_RUNTIME" == "host" ]]; then
  # nodb LiteLLM runs from uvx on the host; in the container runtime it is the image.
  REQUIRED_TOOLS+=(uvx)
else
  REQUIRED_TOOLS+=(docker)
fi
for tool in "${REQUIRED_TOOLS[@]}"; do
  command -v "$tool" >/dev/null 2>&1 || die "missing required tool: $tool"
done
if (( BUILD )); then
  command -v cargo >/dev/null 2>&1 || die "missing required tool: cargo (or pass --no-build)"
fi
if [[ "$BENCH_RUNTIME" == "container" ]]; then
  docker info >/dev/null 2>&1 || die "the docker daemon is not reachable (needed for BENCH_RUNTIME=container)"
fi

if (( BUILD )); then
  log "building mock-upstream + sse-bench (release)"
  (cd "$BENCH_DIR/mock-upstream" && cargo build --release)
  if [[ "$BENCH_RUNTIME" == "host" ]]; then
    log "building lumewarp (release)"
    (cd "$REPO_ROOT/gateway" && cargo build --release)
  fi
fi
if [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
  if (( BUILD )); then
    log "building the router plugin components"
    bash "$REPO_ROOT/gateway/plugins/build.sh"
  fi
  if [[ ! -f "$LUMEWARP_ROUTER_PLUGIN_DIR/cheapest-first.wasm" ]]; then
    if [[ "$BENCH_IN_DOCKER" == "1" ]]; then
      die "cheapest-first.wasm not found in $LUMEWARP_ROUTER_PLUGIN_DIR; rebuild the runner image with WITH_PLUGINS=1 (e.g. WITH_PLUGINS=1 bench/scripts/docker-bench.sh prepare) or mount/set LUMEWARP_ROUTER_PLUGIN_DIR"
    fi
    die "cheapest-first.wasm not found in $LUMEWARP_ROUTER_PLUGIN_DIR (build it with bash gateway/plugins/build.sh, or set LUMEWARP_ROUTER_PLUGIN_DIR)"
  fi
fi

[[ -x "$MOCK_BIN" ]] || die "mock-upstream binary not found: $MOCK_BIN"
[[ -x "$SSE_BENCH_BIN" ]] || die "sse-bench binary not found: $SSE_BENCH_BIN"
if [[ "$BENCH_RUNTIME" == "host" ]]; then
  [[ -x "$LUMEWARP_BIN" ]] || die "lumewarp binary not found: $LUMEWARP_BIN"
fi

# --------------------------------------------------------------------------- #
# Client auth (BENCH_AUTH=1)
# --------------------------------------------------------------------------- #

# nodb: one random key per run, never written to meta.json/logs. The gateway
# only gets its SHA-256 (server.api_keys); LiteLLM gets the raw key as
# master_key and the load generators send it as a bearer. quickstart: the
# control-plane harness creates Lumewarp's API key and LiteLLM gets a virtual
# key (both are read after the servers are up). The direct mock target is the
# unauthenticated baseline and never sends a key.
if [[ "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
  log "client auth: keys (Lumewarp control-plane API key, LiteLLM virtual key; direct target stays open)"
elif (( AUTH )); then
  read -r BENCH_API_KEY BENCH_API_KEY_SHA256 < <(
    python3 -I -c 'import hashlib, secrets; key = secrets.token_hex(32); print(key, hashlib.sha256(key.encode()).hexdigest())'
  )
  [[ "$BENCH_API_KEY" =~ ^[0-9a-f]{64}$ ]] || die "failed to generate a bench API key"
  [[ "$BENCH_API_KEY_SHA256" =~ ^[0-9a-f]{64}$ ]] || die "failed to hash the bench API key"
  LUMEWARP_API_KEY="$BENCH_API_KEY"
  LITELLM_API_KEY="$BENCH_API_KEY"
  log "client auth: on (per-run bearer key, sha256 ${BENCH_API_KEY_SHA256:0:12}…; direct target stays open)"
else
  log "client auth: off"
fi

fd_limit="$(ulimit -n)"
if (( fd_limit < 4096 )); then
  log "warning: open-file limit is ${fd_limit}; high-rate scenarios may be capped by connections"
fi

log "oha: $(oha --version 2>/dev/null | head -n1)"

# --------------------------------------------------------------------------- #
# Run directory
# --------------------------------------------------------------------------- #

mkdir -p "$RESULTS_DIR"
RESULTS_DIR="$(cd -- "$RESULTS_DIR" && pwd)"
RUN_DIR="$RESULTS_DIR/$RUN_ID"
suffix=1
while [[ -e "$RUN_DIR" ]]; do
  RUN_DIR="$RESULTS_DIR/${RUN_ID}-${suffix}"
  suffix=$((suffix + 1))
done
RUN_ID="$(basename "$RUN_DIR")"
mkdir -p "$RUN_DIR/logs" "$RUN_DIR/configs" "$RUN_DIR/nonstream" "$RUN_DIR/stream"
: > "$RUN_DIR/scenarios.jsonl"

log "run directory: $RUN_DIR"
log "profile: $PROFILE, runtime: $META_RUNTIME, auth: $AUTH_MODE, rewrite: $BENCH_REWRITE, embeddings bytes: $BENCH_EMBED_BYTES, messages: $BENCH_MESSAGES, litellm: $BENCH_LITELLM, lumewarp mode: $LUMEWARP_MODE, litellm mode: $BENCH_LITELLM_MODE, policy: $BENCH_POLICY, repetitions: $REPEAT"

# --------------------------------------------------------------------------- #
# Cleanup
# --------------------------------------------------------------------------- #

SERVER_PIDS=()
SAMPLER_PID=""
LOAD_PID=""
CP_HARNESS_STATE=""
LITELLM_CONTAINER=""
LITELLM_PG_CONTAINER=""
LITELLM_IS_CONTAINER=0
LITELLM_SAMPLER_WARNED=0
LITELLM_LOG_PID=""
LUMEWARP_CONTAINER=""
LUMEWARP_PID=""
LITELLM_IMAGE_DIGEST=""
LITELLM_SPEND_LOGS=""
LITELLM_RUST_CONTAINER=""
LITELLM_RUST_API_KEY=""
LITELLM_RUST_SPEND_LOGS=""
LITELLM_RUST_DB="litellm_rust"
LUMEWARP_USAGE_EVENTS=""
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ -n "$LOAD_PID" ]] && kill -0 "$LOAD_PID" 2>/dev/null; then
    kill_tree "$LOAD_PID" TERM
  fi
  if [[ -n "$SAMPLER_PID" ]] && kill -0 "$SAMPLER_PID" 2>/dev/null; then
    kill_tree "$SAMPLER_PID" TERM
    wait "$SAMPLER_PID" 2>/dev/null || true
  fi
  local pid round alive
  for pid in "${SERVER_PIDS[@]}"; do
    kill_tree "$pid" TERM
  done
  for round in 1 2 3 4 5; do
    alive=0
    for pid in "${SERVER_PIDS[@]}"; do
      kill -0 "$pid" 2>/dev/null && alive=1
    done
    (( alive == 0 )) && break
    sleep 0.2
  done
  if [[ -n "$LOAD_PID" ]] && kill -0 "$LOAD_PID" 2>/dev/null; then
    kill_tree "$LOAD_PID" KILL
  fi
  for pid in "${SERVER_PIDS[@]}"; do
    kill_tree "$pid" KILL
  done
  # The control-plane harness owns its gateway, control plane and Postgres
  # container; down is idempotent and must run even when the run failed.
  if [[ -n "$CP_HARNESS_STATE" ]] && [[ -f "$SCRIPT_DIR/cp_harness.py" ]]; then
    python3 -I "$SCRIPT_DIR/cp_harness.py" down --state-dir "$CP_HARNESS_STATE" \
      >/dev/null 2>&1 || true
  fi
  # Fallback if `down` could not stop the harness gateway (never touch an
  # unrelated process: this pid came from harness.json).
  if [[ -n "${LUMEWARP_PID:-}" ]] && kill -0 "$LUMEWARP_PID" 2>/dev/null; then
    kill_tree "$LUMEWARP_PID" TERM
  fi
  # The standalone Lumewarp container (BENCH_RUNTIME=container): a short
  # graceful stop, then remove. Both are idempotent.
  if [[ -n "$LUMEWARP_CONTAINER" ]]; then
    docker stop -t 5 "$LUMEWARP_CONTAINER" >/dev/null 2>&1 || true
    docker rm -f "$LUMEWARP_CONTAINER" >/dev/null 2>&1 || true
  fi
  # LiteLLM first, then its database. `docker rm -f` is idempotent.
  if [[ -n "$LITELLM_CONTAINER" ]]; then
    docker rm -f "$LITELLM_CONTAINER" >/dev/null 2>&1 || true
  fi
  if [[ -n "$LITELLM_RUST_CONTAINER" ]]; then
    docker rm -f "$LITELLM_RUST_CONTAINER" >/dev/null 2>&1 || true
  fi
  if [[ -n "$LITELLM_PG_CONTAINER" ]]; then
    docker rm -f "$LITELLM_PG_CONTAINER" >/dev/null 2>&1 || true
  fi
  # Safety sweep: anything this run labelled and named after its RUN_ID (never
  # another run's containers; the harness names its own and removes them above).
  if command -v docker >/dev/null 2>&1; then
    local leftover
    for leftover in $(docker ps -aq --filter label=lumewarp-bench=1 \
      --filter "name=-${RUN_ID}\$" 2>/dev/null); do
      docker rm -f "$leftover" >/dev/null 2>&1 || true
    done
  fi
  # When running as root inside the runner container, hand the run directory
  # back to the invoking host user so pack/cleanup work without root.
  if [[ "$BENCH_IN_DOCKER" == "1" && -n "$BENCH_HOST_UID" && -n "$BENCH_HOST_GID" && "$(id -u)" == "0" && -d "${RUN_DIR:-}" ]]; then
    chown -R "${BENCH_HOST_UID}:${BENCH_HOST_GID}" "$RUN_DIR" 2>/dev/null || true
  fi
  wait 2>/dev/null || true
  exit "$status"
}
trap cleanup EXIT INT TERM

# --------------------------------------------------------------------------- #
# Start servers
# --------------------------------------------------------------------------- #

# A previous run's server can still be exiting (a mock that held 50k streams
# takes seconds to close them), so wait a little before calling the port taken.
require_port_free() {
  local port="$1" deadline=$((SECONDS + 30))
  while (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; do
    if (( SECONDS >= deadline )); then
      die "port $port is already in use; free it (leftover bench containers: docker ps -a --filter label=lumewarp-bench=1) or override MOCK_PORT/LUMEWARP_PORT/LITELLM_PORT/LITELLM_RUST_PORT"
    fi
    sleep 1
  done
}

wait_for_http() {
  local name="$1" url="$2" timeout="$3" pid="$4" logfile="$5"
  shift 5
  local deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    if ! kill -0 "$pid" 2>/dev/null; then
      tail -n 40 "$logfile" >&2 2>/dev/null || true
      # A container that dies before `docker logs -f` attaches leaves an empty
      # file; its own log is still readable until cleanup removes it.
      if [[ -n "${LITELLM_CONTAINER:-}" ]] &&
        docker inspect "$LITELLM_CONTAINER" >/dev/null 2>&1; then
        docker logs "$LITELLM_CONTAINER" >&2 2>/dev/null | tail -n 80 || true
      fi
      die "$name exited before becoming healthy (see $logfile)"
    fi
    # Extra args are curl options (e.g. an Authorization header when
    # BENCH_AUTH=1 makes LiteLLM's /health require the master key).
    if curl -fsS -m 2 -o /dev/null "$@" "$url" 2>/dev/null; then
      log "$name healthy at $url"
      return 0
    fi
    sleep 1
  done
  tail -n 60 "$logfile" >&2 2>/dev/null || true
  die "$name not healthy after ${timeout}s at $url (see $logfile)"
}

require_docker() {
  command -v docker >/dev/null 2>&1 ||
    die "docker is required for $1 (or run BENCH_LITELLM_MODE=nodb)"
  docker info >/dev/null 2>&1 || die "the docker daemon is not reachable (needed for $1)"
}

# Pull the pinned image if needed and record what actually ran, not the tag.
resolve_litellm_image() {
  if ! docker image inspect "$LITELLM_IMAGE" >/dev/null 2>&1; then
    log "pulling $LITELLM_IMAGE (first quickstart run)"
    if ! docker pull "$LITELLM_IMAGE" >"$RUN_DIR/logs/docker-pull.log" 2>&1; then
      tail -n 40 "$RUN_DIR/logs/docker-pull.log" >&2 || true
      die "docker pull $LITELLM_IMAGE failed"
    fi
  fi
  LITELLM_IMAGE_DIGEST="$(docker image inspect \
    --format '{{if .RepoDigests}}{{index .RepoDigests 0}}{{else}}{{.Id}}{{end}}' \
    "$LITELLM_IMAGE")"
  [[ -n "$LITELLM_IMAGE_DIGEST" ]] || die "cannot resolve the digest of $LITELLM_IMAGE"
  log "litellm image: $LITELLM_IMAGE ($LITELLM_IMAGE_DIGEST)"
}

# Same identity expression as the LiteLLM image: the registry digest when the
# image came from a registry, else the local image id.
image_digest() {
  docker image inspect \
    --format '{{if .RepoDigests}}{{index .RepoDigests 0}}{{else}}{{.Id}}{{end}}' "$1"
}

# BENCH_RUNTIME=container: the gateway and control-plane images. A given image
# (LUMEWARP_*_IMAGE or LUMEWARP_IMAGE_VERSION) is pulled if missing; otherwise
# the tree is built into lumewarp-bench/<name>:<short sha>[-dirty-<hash>], or with
# --no-build that tag must already exist.
resolve_lumewarp_images() {
  local sha tag role var dockerfile name image digest
  if [[ "$BENCH_IN_DOCKER" == "1" ]]; then
    for role in gateway cp; do
      if [[ "$role" == "gateway" ]]; then
        var=LUMEWARP_GATEWAY_IMAGE name=gateway
      else
        var=LUMEWARP_CP_IMAGE name=control-plane
      fi
      image="${!var}"
      [[ -n "$image" ]] ||
        die "in docker mode (BENCH_IN_DOCKER=1), $var must be set (run 'bench/scripts/docker-bench.sh prepare' first)"
      docker image inspect "$image" >/dev/null 2>&1 ||
        die "in docker mode (BENCH_IN_DOCKER=1), image $image ($var) is not present locally (run 'bench/scripts/docker-bench.sh prepare' first)"
      digest="$(image_digest "$image")" || digest=""
      [[ -n "$digest" ]] || die "cannot resolve the digest of $image"
      if [[ "$role" == "gateway" ]]; then
        LUMEWARP_GATEWAY_IMAGE_DIGEST="$digest"
      else
        LUMEWARP_CP_IMAGE_DIGEST="$digest"
      fi
      log "lumewarp $name image: $image ($digest)"
    done
    return 0
  fi
  sha="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  tag="$sha"
  # A dirty tree (tracked changes or untracked, non-ignored files) gets a tag
  # derived from its content, so two different dirty trees never share a tag.
  if [[ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]]; then
    tag="${sha}-dirty-$(
      {
        git -C "$REPO_ROOT" diff --binary HEAD 2>/dev/null
        git -C "$REPO_ROOT" ls-files -o --exclude-standard -z 2>/dev/null |
          (cd "$REPO_ROOT" && xargs -0 -r sha256sum 2>/dev/null)
      } | sha256sum | cut -c1-8
    )"
  fi
  for role in gateway cp; do
    if [[ "$role" == "gateway" ]]; then
      var=LUMEWARP_GATEWAY_IMAGE dockerfile=gateway/Dockerfile name=gateway
    else
      var=LUMEWARP_CP_IMAGE dockerfile=control-plane/Dockerfile name=control-plane
    fi
    image="${!var}"
    if [[ -n "$image" ]]; then
      if ! docker image inspect "$image" >/dev/null 2>&1; then
        log "pulling $image"
        if ! docker pull "$image" >"$RUN_DIR/logs/docker-pull-$name.log" 2>&1; then
          tail -n 40 "$RUN_DIR/logs/docker-pull-$name.log" >&2 || true
          die "docker pull $image failed (set $var to a local image, or check LUMEWARP_IMAGE_VERSION)"
        fi
      fi
    else
      image="lumewarp-bench/$name:$tag"
      if (( BUILD )); then
        log "building $image from $dockerfile (log: logs/docker-build-$name.log)"
        if ! (cd "$REPO_ROOT" && docker build -f "$dockerfile" -t "$image" .) \
          >"$RUN_DIR/logs/docker-build-$name.log" 2>&1; then
          tail -n 60 "$RUN_DIR/logs/docker-build-$name.log" >&2 || true
          die "docker build of $image failed (see $RUN_DIR/logs/docker-build-$name.log)"
        fi
      elif ! docker image inspect "$image" >/dev/null 2>&1; then
        die "--no-build: image $image does not exist; build it (drop --no-build) or set $var / LUMEWARP_IMAGE_VERSION"
      fi
      printf -v "$var" '%s' "$image"
    fi
    digest="$(image_digest "$image")" || digest=""
    [[ -n "$digest" ]] || die "cannot resolve the digest of $image"
    if [[ "$role" == "gateway" ]]; then
      LUMEWARP_GATEWAY_IMAGE_DIGEST="$digest"
    else
      LUMEWARP_CP_IMAGE_DIGEST="$digest"
    fi
    log "lumewarp $name image: $image ($digest)"
  done
}

# Container processes belong to another UID on this host, so `kill -0` returns
# EPERM even while the container is healthy; ask Docker instead.
wait_for_container_http() {
  local name="$1" url="$2" timeout="$3" container="$4" logfile="$5"
  shift 5
  local deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    if [[ "$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null)" != "true" ]]; then
      tail -n 40 "$logfile" >&2 2>/dev/null || true
      docker logs "$container" >&2 2>/dev/null | tail -n 80 || true
      die "$name exited before becoming healthy (see $logfile)"
    fi
    if curl -fsS -m 2 -o /dev/null "$@" "$url" 2>/dev/null; then
      log "$name healthy at $url"
      return 0
    fi
    sleep 1
  done
  tail -n 60 "$logfile" >&2 2>/dev/null || true
  docker logs "$container" >&2 2>/dev/null | tail -n 80 || true
  die "$name not healthy after ${timeout}s at $url (see $logfile)"
}

wait_for_container_db() {
  local container="$1" user="$2" timeout="$3"
  local deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    if ! docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null | grep -q true; then
      docker logs "$container" >&2 2>/dev/null | tail -n 40 || true
      die "container $container exited before becoming ready"
    fi
    if docker exec "$container" pg_isready -U "$user" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  docker logs "$container" >&2 2>/dev/null | tail -n 40 || true
  die "container $container not ready after ${timeout}s"
}

start_litellm_postgres() {
  require_port_free "$LITELLM_PG_PORT"
  LITELLM_PG_CONTAINER="lumewarp-bench-litellm-pg-$RUN_ID"
  LITELLM_PG_PASSWORD="$(python3 -I -c 'import secrets; print(secrets.token_hex(24))')"
  docker rm -f "$LITELLM_PG_CONTAINER" >/dev/null 2>&1 || true
  log "starting the throwaway LiteLLM Postgres ($LITELLM_PG_IMAGE) on 127.0.0.1:$LITELLM_PG_PORT"
  # shellcheck disable=SC2046 # docker_cpuset_args is intentionally word-split
  docker run -d --name "$LITELLM_PG_CONTAINER" \
    --label lumewarp-bench=1 \
    $(docker_cpuset_args db) \
    -e POSTGRES_USER=litellm \
    -e POSTGRES_PASSWORD="$LITELLM_PG_PASSWORD" \
    -e POSTGRES_DB=litellm \
    -p "127.0.0.1:$LITELLM_PG_PORT:5432" \
    "$LITELLM_PG_IMAGE" >"$RUN_DIR/logs/docker-pg.log" 2>&1 ||
    die "docker run $LITELLM_PG_IMAGE failed (see $RUN_DIR/logs/docker-pg.log)"
  wait_for_container_db "$LITELLM_PG_CONTAINER" litellm "$HEALTH_TIMEOUT_SECS"
}

# Poll the Prisma spend table after the load. LiteLLM batches spend writes
# (queue flush + the update_spend job), so wait for the count to reach the
# number of successful requests the load actually made; on timeout return the
# last count (a nonzero count still proves the pipeline).
count_spend_logs() {
  local expected="${1:-0}" timeout="${2:-$LITELLM_SPEND_WAIT_SECS}" db="${3:-litellm}" count last=0
  local deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    count="$(docker exec "$LITELLM_PG_CONTAINER" psql -U litellm -d "$db" \
      -tAc 'select count(*) from "LiteLLM_SpendLogs"' 2>/dev/null)" || count=""
    if [[ "$count" =~ ^[0-9]+$ ]]; then
      last="$count"
      if (( count > 0 )); then
        if (( expected == 0 || count >= expected )); then
          printf '%s' "$count"
          return 0
        fi
      fi
    fi
    sleep 2
  done
  if (( last > 0 )); then
    printf '%s' "$last"
    return 0
  fi
  return 1
}

# The mock returns a fixed response id (`mock-001`) for every request, and
# LiteLLM uses that id as the primary key of "LiteLLM_SpendLogs". Without this
# bench-only trigger every row after the first would be a duplicate-key drop, so
# append a unique suffix on the throwaway database (never the gateway itself).
ensure_spend_log_unique_ids() {
  local db="${1:-litellm}"
  log "installing the bench-only spend-row unique-id trigger on $db (the mock reuses one response id)"
  if ! docker exec -i "$LITELLM_PG_CONTAINER" psql -U litellm -d "$db" \
    -v ON_ERROR_STOP=1 >/dev/null <<'SQL'
CREATE OR REPLACE FUNCTION litellm_bench_unique_spend_request_id() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.request_id := NEW.request_id || '-' || md5(
    random()::text || clock_timestamp()::text || NEW.request_id
  );
  RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS litellm_bench_unique_spend_request_id ON "LiteLLM_SpendLogs";
CREATE TRIGGER litellm_bench_unique_spend_request_id
BEFORE INSERT ON "LiteLLM_SpendLogs"
FOR EACH ROW EXECUTE FUNCTION litellm_bench_unique_spend_request_id();
SQL
  then
    die "could not install the spend-row unique-id trigger on $LITELLM_PG_CONTAINER"
  fi
}

# Quickstart fairness: LiteLLM's workers keep draining spend rows and running
# periodic jobs (DB model poll, spend update) after a scenario. Pause the
# container while another target is measured, unpause and settle before its
# own, and between its scenarios wait for the spend queue to catch up (the DB
# trigger still writes in the background, so this is a bounded, logged wait).
# The pausable LiteLLM containers: quickstart LiteLLM (Python) and, with
# BENCH_MESSAGES=1, litellm-rust. Empty when the target is not a container here.
pausable_container() {
  case "$1" in
    litellm)
      if (( BENCH_LITELLM )) && [[ "$LITELLM_IS_CONTAINER" == 1 && "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
        printf '%s' "$LITELLM_CONTAINER"
      fi
      ;;
    litellm-rust) printf '%s' "$LITELLM_RUST_CONTAINER" ;;
  esac
}

PAUSABLE_TARGETS=(litellm litellm-rust)
declare -A TARGET_PAUSED=()

pause_target() {
  local name="$1" container
  container="$(pausable_container "$name")"
  [[ -n "$container" ]] || return 0
  [[ "${TARGET_PAUSED[$name]:-0}" == 1 ]] && return 0
  if [[ "$(docker inspect -f '{{.State.Paused}}' "$container" 2>/dev/null)" != "true" ]]; then
    docker pause "$container" >/dev/null 2>&1 || true
  fi
  TARGET_PAUSED[$name]=1
  log "paused $name while another target is measured"
}

# Unpause and settle; the second argument 0 skips the settle (end of run).
unpause_target() {
  local name="$1" settle="${2:-1}" container
  container="$(pausable_container "$name")"
  [[ -n "$container" ]] || return 0
  [[ "${TARGET_PAUSED[$name]:-0}" == 1 ]] || return 0
  if [[ "$(docker inspect -f '{{.State.Paused}}' "$container" 2>/dev/null)" == "true" ]]; then
    docker unpause "$container" >/dev/null 2>&1 || true
  fi
  TARGET_PAUSED[$name]=0
  if (( settle )); then
    log "unpaused $name; settling ${LITELLM_SETTLE_SECS}s before its scenarios"
    sleep "$LITELLM_SETTLE_SECS"
  else
    log "unpaused $name"
  fi
}

# The spend database a LiteLLM target writes to.
spend_db_for() {
  case "$1" in
    litellm) printf 'litellm' ;;
    litellm-rust) printf '%s' "$LITELLM_RUST_DB" ;;
  esac
}

wait_litellm_spend_settle() {
  local name="$1" expected count start
  [[ -n "$(pausable_container "$name")" ]] || return 0
  expected="$(expected_spend_rows "$name")"
  start=$SECONDS
  count="$(count_spend_logs "$expected" "$LITELLM_SPEND_SETTLE_SECS" "$(spend_db_for "$name")" || true)"
  if [[ "$count" =~ ^[0-9]+$ ]] && (( count >= expected )); then
    log "$name spend drain after the scenario: ${count}/${expected} rows in $((SECONDS - start))s"
  else
    log "warning: $name spend rows after the scenario: ${count:-?}/${expected} in $((SECONDS - start))s (bounded ${LITELLM_SPEND_SETTLE_SECS}s)"
  fi
}

# Pause every LiteLLM container except the target's, then unpause the target's.
prepare_target() {
  local name
  for name in "${PAUSABLE_TARGETS[@]}"; do
    [[ "$name" == "$1" ]] || pause_target "$name"
  done
  for name in "${PAUSABLE_TARGETS[@]}"; do
    [[ "$name" == "$1" ]] && unpause_target "$name"
  done
  return 0
}

finish_target() {
  case "$1" in
    litellm | litellm-rust) wait_litellm_spend_settle "$1" ;;
  esac
}

# Successful requests of one LiteLLM target (default litellm) in this run's raw
# oha/sse-bench files: the spend writer should produce at least one row per one
# of them.
expected_spend_rows() {
  python3 -I - "$RUN_DIR" "${1:-litellm}" <<'PY'
import glob, json, os, sys
root, target = sys.argv[1], sys.argv[2]
patterns = [
    os.path.join(root, "nonstream", target, "*.json"),
    os.path.join(root, "stream", target, "*.json"),
    os.path.join(root, "embeddings", target, "*.json"),
    os.path.join(root, "p50", "lat-*", target, "*.json"),
    os.path.join(root, "messages-nonstream", target, "*.json"),
    os.path.join(root, "messages-stream", target, "*.json"),
]
total = 0
for pattern in patterns:
    for path in glob.glob(pattern):
        try:
            doc = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if "statusCodeDistribution" in doc:
            total += sum(
                int(value)
                for status, value in doc["statusCodeDistribution"].items()
                if str(status).startswith("2")
            )
        else:
            total += max(
                int(doc.get("requests") or 0) - int(doc.get("errors") or 0), 0
            )
print(total)
PY
}

# Poll the control-plane database for the gateway's reported usage rows.
count_usage_events() {
  local attempts=0 count user db
  read -r user db < <(python3 -I -c '
import sys
from urllib.parse import unquote, urlparse
u = urlparse(sys.argv[1])
print(u.username or "postgres", unquote((u.path or "/").lstrip("/")) or "postgres")
' "$LUMEWARP_USAGE_DB_URL")
  while (( attempts < 60 )); do
    count="$(docker exec "$LUMEWARP_USAGE_PG_CONTAINER" psql -U "$user" -d "$db" \
      -tAc 'select count(*) from usage_events' 2>/dev/null)" || count=""
    if [[ "$count" =~ ^[0-9]+$ ]] && (( count > 0 )); then
      printf '%s' "$count"
      return 0
    fi
    sleep 1
    attempts=$((attempts + 1))
  done
  return 1
}

# --sse50k preflight: every stream costs the gateway two fds (client + upstream)
# and one client fd; the mock needs one accepted fd. Fail on the hard fd limit
# and warn about the kernel knobs that make a 50k run practical.
sse50k_preflight() {
  local fd_limit required somaxconn port_min port_max ports tw_reuse ip
  fd_limit="$(ulimit -n)"
  if [[ "$BENCH_RUNTIME" == "container" ]]; then
    # The gateway container gets --ulimit nofile; this shell only runs the
    # load generator (one fd per stream).
    required=$((SSE50K_CONCURRENCY + 8192))
    if (( fd_limit < required )); then
      die "ulimit -n ${fd_limit} is below the ${required} needed for ${SSE50K_CONCURRENCY} streams (load generator: 1 fd/stream; the gateway container gets nofile=${CONTAINER_NOFILE}); run 'ulimit -n 1048576' first"
    fi
  else
    required=$((2 * SSE50K_CONCURRENCY + 8192))
    if (( fd_limit < required )); then
      die "ulimit -n ${fd_limit} is below the ${required} needed for ${SSE50K_CONCURRENCY} streams (gateway: 2 fds/stream); run 'ulimit -n 1048576' first"
    fi
  fi
  if (( fd_limit < 1048576 )); then
    log "warning: ulimit -n ${fd_limit}; 1048576 is recommended for ${SSE50K_CONCURRENCY} streams"
  fi
  somaxconn="$(cat /proc/sys/net/core/somaxconn 2>/dev/null || echo 1024)"
  if [[ "$somaxconn" =~ ^[0-9]+$ ]] && (( somaxconn < 4096 )); then
    log "warning: net.core.somaxconn=${somaxconn} < 4096; run 'sudo sysctl -w net.core.somaxconn=65535'"
  fi
  if read -r port_min port_max < /proc/sys/net/ipv4/ip_local_port_range 2>/dev/null; then
    ports=$((port_max - port_min + 1))
    local per_destination=$(((SSE50K_CONCURRENCY + 3) / 4 + 4096))
    if (( ports < per_destination )); then
      log "warning: ip_local_port_range has ${ports} ports; ${per_destination} per mock destination are recommended"
    fi
  fi
  tw_reuse="$(cat /proc/sys/net/ipv4/tcp_tw_reuse 2>/dev/null || echo 0)"
  if [[ "$tw_reuse" == "0" ]]; then
    log "warning: net.ipv4.tcp_tw_reuse=0; back-to-back --sse50k runs may hit TIME_WAIT (sudo sysctl -w net.ipv4.tcp_tw_reuse=1)"
  fi
  for ip in "${SSE50K_SOURCE_IP_LIST[@]}"; do
    python3 -I -c 'import ipaddress, sys; ipaddress.ip_address(sys.argv[1])' "$ip" 2>/dev/null ||
      die "SSE50K_SOURCE_IPS contains an invalid address: $ip"
  done
}

if [[ "$PROFILE" == "sse50k" ]]; then
  sse50k_preflight
fi
if [[ "$BENCH_RUNTIME" == "container" ]]; then
  resolve_lumewarp_images
fi

require_port_free "$MOCK_PORT"
for (( mock_index = 1; mock_index < MOCK_LISTENERS; mock_index++ )); do
  require_port_free "$((MOCK_PORT + mock_index))"
done
require_port_free "$LUMEWARP_PORT"
if (( BENCH_LITELLM )); then
  require_port_free "$LITELLM_PORT"
  if [[ "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
    require_port_free "$LITELLM_PG_PORT"
  fi
  if (( BENCH_MESSAGES )); then
    require_port_free "$LITELLM_RUST_PORT"
  fi
fi

# Mock upstream. --p50 restarts it between latency settings; the gateways keep
# pointing at the same port.
start_mock() {
  local latency="$1"
  local mock_index port
  for (( mock_index = 0; mock_index < MOCK_LISTENERS; mock_index++ )); do
    require_port_free "$((MOCK_PORT + mock_index))"
  done
  log "starting mock upstream on ${MOCK_LISTENER_TEXT} (latency ${latency}ms, ${MOCK_STREAM_CHUNKS} chunks x ${MOCK_CHUNK_INTERVAL_MS}ms${MOCK_MODE})"
  pinned "$BENCH_CPUSET_UPSTREAM" \
    "$MOCK_BIN" \
    "${MOCK_LISTEN_ARGS[@]}" \
    --latency-ms "$latency" \
    --stream-chunks "$MOCK_STREAM_CHUNKS" \
    --chunk-interval-ms "$MOCK_CHUNK_INTERVAL_MS" \
    ${MOCK_EXTRA_ARGS[@]+"${MOCK_EXTRA_ARGS[@]}"} \
    >"$RUN_DIR/logs/mock.log" 2>&1 &
  MOCK_PID=$!
  SERVER_PIDS+=("$MOCK_PID")
  for (( mock_index = 0; mock_index < MOCK_LISTENERS; mock_index++ )); do
    port=$((MOCK_PORT + mock_index))
    wait_for_http "mock upstream :$port" "http://127.0.0.1:$port/health" "$HEALTH_TIMEOUT_SECS" "$MOCK_PID" "$RUN_DIR/logs/mock.log"
  done
  CURRENT_MOCK_LATENCY="$latency"
}

stop_mock() {
  [[ -n "${MOCK_PID:-}" ]] || return 0
  kill_tree "$MOCK_PID" TERM
  wait "$MOCK_PID" 2>/dev/null || true
  MOCK_PID=""
}

MOCK_EXTRA_ARGS=()
MOCK_MODE=""
MOCK_LISTEN_ARGS=()
MOCK_LISTENER_TEXT=""
for (( mock_index = 0; mock_index < MOCK_LISTENERS; mock_index++ )); do
  MOCK_LISTEN_ARGS+=(--listen "127.0.0.1:$((MOCK_PORT + mock_index))")
  MOCK_LISTENER_TEXT+="${MOCK_LISTENER_TEXT:+, }127.0.0.1:$((MOCK_PORT + mock_index))"
done
if [[ "$MOCK_HEADERS_FIRST" == "1" ]]; then
  MOCK_EXTRA_ARGS+=(--headers-first)
  MOCK_MODE=", headers-first"
fi
if (( BENCH_EMBED_BYTES > 0 )); then
  MOCK_EXTRA_ARGS+=(--large-embedding-bytes "$BENCH_EMBED_BYTES")
  MOCK_MODE+=", embeddings ${BENCH_EMBED_BYTES} bytes"
fi
if [[ "$PROFILE" == "sse50k" && "$SSE50K_STREAM_MS" -gt 0 ]]; then
  MOCK_EXTRA_ARGS+=(--stream-duration-ms "$SSE50K_STREAM_MS")
  MOCK_MODE+=", streams of ${SSE50K_STREAM_MS}ms"
fi
MOCK_LATENCY_START="$MOCK_LATENCY_MS"
if [[ "$PROFILE" == "p50" ]]; then
  MOCK_LATENCY_START="${P50_LATENCY_LIST[0]}"
fi
start_mock "$MOCK_LATENCY_START"

# BENCH_RUNTIME=container, standalone YAML: the gateway image on the host
# network (every URL stays 127.0.0.1), as this user so the mounted config is
# readable, with the gateway cpuset and a raised nofile limit. Values reach the
# container as `-e NAME` from the docker CLI's environment, never on its argv.
LUMEWARP_CP_GATEWAY_CONTAINER=""
start_lumewarp_container() {
  local -a docker_env=() docker_args=() env_assign=()
  local assignment gateway_uid gateway_gid plugin_mount
  LUMEWARP_CONTAINER="lw-bench-gw-$RUN_ID"
  docker rm -f "$LUMEWARP_CONTAINER" >/dev/null 2>&1 || true
  for assignment in ${LUMEWARP_OTEL_ENV[@]+"${LUMEWARP_OTEL_ENV[@]}"}; do
    env_assign+=("$assignment")
    docker_env+=(-e "${assignment%%=*}")
  done
  if [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
    # The router names the WASM strategy; the gateway refuses the config (and
    # exits) when the plugin is not loaded, so a successful startup proves it.
    if [[ "$BENCH_IN_DOCKER" == "1" ]]; then
      plugin_mount="$RUN_DIR/plugins/router"
      mkdir -p "$plugin_mount"
      cp -R "$LUMEWARP_ROUTER_PLUGIN_DIR/." "$plugin_mount/"
      chmod -R a+rX "$plugin_mount"
    else
      plugin_mount="$LUMEWARP_ROUTER_PLUGIN_DIR"
    fi
    docker_args+=(-v "$plugin_mount:/plugins/router:ro")
    env_assign+=("LUMEWARP_ROUTER_PLUGIN_DIR=/plugins/router")
    docker_env+=(-e LUMEWARP_ROUTER_PLUGIN_DIR)
  fi
  gateway_uid="${BENCH_HOST_UID:-$(id -u)}"
  gateway_gid="${BENCH_HOST_GID:-$(id -g)}"
  log "starting lumewarp (standalone container $LUMEWARP_GATEWAY_IMAGE) on 127.0.0.1:$LUMEWARP_PORT"
  # shellcheck disable=SC2046 # docker_cpuset_args is intentionally word-split
  env ${env_assign[@]+"${env_assign[@]}"} docker run -d --name "$LUMEWARP_CONTAINER" \
    --network host \
    --label lumewarp-bench=1 \
    --user "${gateway_uid}:${gateway_gid}" \
    --ulimit "nofile=$CONTAINER_NOFILE:$CONTAINER_NOFILE" \
    $(docker_cpuset_args gateway) \
    -v "$LUMEWARP_CONFIG:/etc/lumewarp/config.yaml:ro" \
    ${docker_args[@]+"${docker_args[@]}"} \
    ${docker_env[@]+"${docker_env[@]}"} \
    "$LUMEWARP_GATEWAY_IMAGE" \
    --config /etc/lumewarp/config.yaml \
    >"$RUN_DIR/logs/docker-lumewarp.log" 2>&1 ||
    die "docker run $LUMEWARP_GATEWAY_IMAGE failed (see $RUN_DIR/logs/docker-lumewarp.log)"
  docker logs -f "$LUMEWARP_CONTAINER" >"$RUN_DIR/logs/lumewarp.log" 2>&1 &
  SERVER_PIDS+=("$!")
  wait_for_container_http "lumewarp" "http://127.0.0.1:$LUMEWARP_PORT/healthz" \
    "$HEALTH_TIMEOUT_SECS" "$LUMEWARP_CONTAINER" "$RUN_DIR/logs/lumewarp.log"
}

# Lumewarp. quickstart: the control-plane harness starts a keyed gateway that
# reports usage to Postgres (the realistic counterpart of LiteLLM quickstart).
# nodb and --sse50k: the standalone YAML gateway.
LUMEWARP_OTEL_ENV=()
if [[ "$LUMEWARP_MODE" == "control-plane" ]]; then
  [[ -f "$SCRIPT_DIR/cp_harness.py" ]] ||
    die "quickstart mode needs bench/scripts/cp_harness.py (the control-plane harness); use BENCH_LITELLM_MODE=nodb until it exists"
  require_docker "control-plane Lumewarp"
  require_port_free "$LUMEWARP_PORT"
  CP_HARNESS_STATE="$RUN_DIR/cp"
  mkdir -p "$CP_HARNESS_STATE"
  CP_HARNESS_ARGS=(
    up
    --state-dir "$CP_HARNESS_STATE"
    --gateway-port "$LUMEWARP_PORT"
    --mock-url "http://127.0.0.1:$MOCK_PORT/v1"
    --keys 0
  )
  if [[ "$CPUSET_MODE" == "on" ]]; then
    CP_HARNESS_ARGS+=(
      --cpuset-gateway "$BENCH_CPUSET_GATEWAY"
      --cpuset-db "$BENCH_CPUSET_DB"
      --cpuset-cp "$BENCH_CPUSET_CP"
    )
  fi
  if (( BENCH_EMBED_BYTES > 0 )); then
    CP_HARNESS_ARGS+=(--embedding)
  fi
  if (( BENCH_MESSAGES )); then
    CP_HARNESS_ARGS+=(--messages-model "$MESSAGES_MODEL")
  fi
  if [[ "$BENCH_RUNTIME" == "container" ]]; then
    CP_HARNESS_ARGS+=(
      --runtime container
      --gateway-image "$LUMEWARP_GATEWAY_IMAGE"
      --cp-image "$LUMEWARP_CP_IMAGE"
    )
  else
    CP_HARNESS_ARGS+=(--runtime host)
  fi
  log "starting the control-plane harness (Lumewarp on 127.0.0.1:$LUMEWARP_PORT with a real API key and usage reporting)"
  if ! python3 -I "$SCRIPT_DIR/cp_harness.py" "${CP_HARNESS_ARGS[@]}" \
    >"$RUN_DIR/logs/cp-harness.log" 2>&1; then
    tail -n 80 "$RUN_DIR/logs/cp-harness.log" >&2 || true
    die "cp_harness.py up failed (see $RUN_DIR/logs/cp-harness.log)"
  fi
  if [[ "$BENCH_RUNTIME" == "container" ]]; then
    # The harness owns (and removes) this container; it is only sampled here.
    LUMEWARP_CP_GATEWAY_CONTAINER="$(python3 -I -c '
import json, sys
print((json.load(open(sys.argv[1])).get("containers") or {}).get("gateway") or "")
' "$CP_HARNESS_STATE/harness.json")" ||
      die "cp_harness.py did not write containers.gateway to harness.json"
    [[ -n "$LUMEWARP_CP_GATEWAY_CONTAINER" ]] || die "cp_harness.py returned no gateway container"
  else
    LUMEWARP_PID="$(python3 -I -c '
import json, sys
print(json.load(open(sys.argv[1]))["pids"]["gateway"])
' "$CP_HARNESS_STATE/harness.json")" ||
      die "cp_harness.py did not write pids.gateway to harness.json"
    [[ -n "$LUMEWARP_PID" ]] || die "cp_harness.py returned an empty gateway pid"
  fi
  LUMEWARP_API_KEY="$(python3 -I -c '
import json, sys
print(json.load(open(sys.argv[1]))["api_keys"][0])
' "$CP_HARNESS_STATE/harness.json")" ||
    die "cp_harness.py did not write api_keys to harness.json"
  LUMEWARP_USAGE_PG_CONTAINER="$(python3 -I -c '
import json, sys
print(json.load(open(sys.argv[1])).get("pg_container") or "")
' "$CP_HARNESS_STATE/harness.json")"
  LUMEWARP_USAGE_DB_URL="$(python3 -I -c '
import json, sys
print(json.load(open(sys.argv[1])).get("db_url") or "")
' "$CP_HARNESS_STATE/harness.json")"
  LUMEWARP_ZONE="$(python3 -I -c '
import json, sys
print(json.load(open(sys.argv[1])).get("zone") or "")
' "$CP_HARNESS_STATE/harness.json")"
  CP_URL="$(python3 -I -c '
import json, sys
print(json.load(open(sys.argv[1])).get("cp_url") or "")
' "$CP_HARNESS_STATE/harness.json")"
  [[ -n "$LUMEWARP_API_KEY" ]] || die "cp_harness.py returned no API key"
  if [[ "$BENCH_RUNTIME" == "container" ]]; then
    log "lumewarp control plane up: gateway container $LUMEWARP_CP_GATEWAY_CONTAINER, zone ${LUMEWARP_ZONE:-?}"
  else
    log "lumewarp control plane up: gateway pid $LUMEWARP_PID, zone ${LUMEWARP_ZONE:-?}"
  fi
else
  # Standalone YAML (configs are templated so ports can be overridden).
  LUMEWARP_CONFIG="$RUN_DIR/configs/lumewarp.yaml"
  LUMEWARP_CONFIG_SRC="$BENCH_DIR/lumewarp/config.yaml"
  if [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
    LUMEWARP_CONFIG_SRC="$BENCH_DIR/lumewarp/config-cheapest-first.yaml"
  fi
  if [[ "$PROFILE" == "sse50k" ]]; then
    LUMEWARP_CONFIG_SRC="$BENCH_DIR/lumewarp/config-sse50k.yaml"
    LUMEWARP_SED=(
      -e "s|127\.0\.0\.1:9000|127.0.0.1:${MOCK_PORT}|g"
      -e "s|127\.0\.0\.1:9001|127.0.0.1:$((MOCK_PORT + 1))|g"
      -e "s|127\.0\.0\.1:9002|127.0.0.1:$((MOCK_PORT + 2))|g"
      -e "s|127\.0\.0\.1:9003|127.0.0.1:$((MOCK_PORT + 3))|g"
      -e "s|127\.0\.0\.1:4000|127.0.0.1:${LUMEWARP_PORT}|g"
      -e "/^  listen:/a\\  admin_listen: 127.0.0.1:0"
    )
  else
    LUMEWARP_SED=(
      -e "s|127\.0\.0\.1:9000|127.0.0.1:${MOCK_PORT}|g"
      -e "s|127\.0\.0\.1:4000|127.0.0.1:${LUMEWARP_PORT}|g"
      -e "/^  listen:/a\\  admin_listen: 127.0.0.1:0"
    )
  fi
  if (( AUTH )); then
    LUMEWARP_SED+=(
      -e "s|api_keys: \[\] # __BENCH_API_KEYS__|api_keys: [\"${BENCH_API_KEY_SHA256}\"] # __BENCH_API_KEYS__|"
    )
  fi
  sed "${LUMEWARP_SED[@]}" "$LUMEWARP_CONFIG_SRC" >"$LUMEWARP_CONFIG"
  if [[ "$PROFILE" == "sse50k" ]]; then
    for offset in 0 1 2 3; do
      grep -q "127.0.0.1:$((MOCK_PORT + offset))/v1" "$LUMEWARP_CONFIG" ||
        die "failed to template mock port $((MOCK_PORT + offset)) into $LUMEWARP_CONFIG"
    done
  else
    grep -q "127.0.0.1:${MOCK_PORT}/v1" "$LUMEWARP_CONFIG" ||
      die "failed to template mock port into $LUMEWARP_CONFIG"
  fi
  grep -q "listen: 127.0.0.1:${LUMEWARP_PORT}" "$LUMEWARP_CONFIG" ||
    die "failed to template lumewarp port into $LUMEWARP_CONFIG"
  if (( AUTH )); then
    grep -q "api_keys: \[\"${BENCH_API_KEY_SHA256}\"\]" "$LUMEWARP_CONFIG" ||
      die "failed to template server.api_keys into $LUMEWARP_CONFIG"
  else
    grep -q "^  api_keys: \[\]" "$LUMEWARP_CONFIG" ||
      die "server.api_keys should stay empty without BENCH_AUTH=1 in $LUMEWARP_CONFIG"
  fi

  if [[ "$BENCH_OTEL" == 1 ]]; then
    require_port_free "$OTLP_SINK_PORT"
    log "starting OTLP sink on 127.0.0.1:$OTLP_SINK_PORT"
    # Replies 200 to any POST and keeps a running count, so a run shows spans arrived.
    python3 -I -c '
import http.server, pathlib, sys
stats = pathlib.Path(sys.argv[2])
requests = size = 0
class Sink(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_POST(self):
        global requests, size
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        requests += 1
        size += len(body)
        stats.write_text(f"export_requests={requests} bytes={size}\n")
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Sink).serve_forever()
' "$OTLP_SINK_PORT" "$RUN_DIR/otlp-sink.txt" >"$RUN_DIR/logs/otlp-sink.log" 2>&1 &
    SERVER_PIDS+=("$!")
    LUMEWARP_OTEL_ENV=(
      "OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:$OTLP_SINK_PORT"
      "OTEL_BSP_MAX_QUEUE_SIZE=65536"
      "OTEL_BSP_SCHEDULE_DELAY=200"
      "OTEL_BSP_MAX_EXPORT_BATCH_SIZE=2048"
    )
    printf '%s\n' "${LUMEWARP_OTEL_ENV[@]}" >"$RUN_DIR/otel-env.txt"
  fi

  if [[ "$BENCH_RUNTIME" == "container" ]]; then
    start_lumewarp_container
  else
    log "starting lumewarp (standalone) on 127.0.0.1:$LUMEWARP_PORT"
    LUMEWARP_PLUGIN_ENV=()
    if [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
      # The router names the WASM strategy; the gateway refuses the config (and
      # exits) when the plugin is not loaded, so a successful startup proves it.
      LUMEWARP_PLUGIN_ENV=("LUMEWARP_ROUTER_PLUGIN_DIR=$LUMEWARP_ROUTER_PLUGIN_DIR")
    fi
    pinned "$BENCH_CPUSET_GATEWAY" \
      env ${LUMEWARP_OTEL_ENV[@]+"${LUMEWARP_OTEL_ENV[@]}"} \
      ${LUMEWARP_PLUGIN_ENV[@]+"${LUMEWARP_PLUGIN_ENV[@]}"} \
      "$LUMEWARP_BIN" --config "$LUMEWARP_CONFIG" >"$RUN_DIR/logs/lumewarp.log" 2>&1 &
    LUMEWARP_PID=$!
    SERVER_PIDS+=("$LUMEWARP_PID")
    wait_for_http "lumewarp" "http://127.0.0.1:$LUMEWARP_PORT/healthz" "$HEALTH_TIMEOUT_SECS" "$LUMEWARP_PID" "$RUN_DIR/logs/lumewarp.log"
  fi
fi

# The response header LiteLLM's Rust-first server sets on /v1/messages:
# `rust`, or `python; reason=<setting>` when it forwarded to Python.
litellm_rust_gateway_header() {
  curl -fsS -m 60 -o /dev/null -D - \
    -H "Authorization: Bearer ${LITELLM_RUST_API_KEY}" \
    -H 'content-type: application/json' -d "$MESSAGES_BODY" \
    "http://127.0.0.1:$LITELLM_RUST_PORT/v1/messages" |
    tr -d '\r' | sed -n 's/^[Xx]-[Ll]ite[Ll][Ll][Mm]-[Gg]ateway: *//p' | head -n1
}

# Refuse to measure (or to report) litellm-rust unless the Rust gateway itself
# answered: a Python fallback would be reported under the wrong name.
verify_litellm_rust() {
  local when="$1" header
  header="$(litellm_rust_gateway_header)" ||
    die "litellm-rust rejected a /v1/messages request with its virtual key ($when)"
  [[ "$header" == "rust" ]] ||
    die "litellm-rust answered /v1/messages from '${header:-no x-litellm-gateway header}' ($when), not the Rust gateway; see bench/litellm/config-rust.yaml for the settings that force Python"
  log "verified x-litellm-gateway: rust on litellm-rust ($when)"
}

# litellm-rust: the quickstart image again, with LITELLM_RUST_FIRST=true, its
# own database in the same throwaway Postgres, its own virtual key and the
# Rust-compatible config. Same cpuset and worker count as litellm; it is paused
# while another target is measured.
start_litellm_rust() {
  local src="$BENCH_DIR/litellm/config-rust.yaml" cfg="$RUN_DIR/configs/litellm-rust.yaml" response
  sed "${LITELLM_SED[@]}" "$src" >"$cfg"
  grep -q "api_base: http://127.0.0.1:${MOCK_PORT}\$" "$cfg" ||
    die "failed to template the mock port into $cfg"
  docker exec "$LITELLM_PG_CONTAINER" createdb -U litellm "$LITELLM_RUST_DB" \
    >"$RUN_DIR/logs/docker-pg-rust.log" 2>&1 ||
    die "could not create database $LITELLM_RUST_DB (see $RUN_DIR/logs/docker-pg-rust.log)"
  LITELLM_RUST_CONTAINER="lumewarp-bench-litellm-rust-$RUN_ID"
  docker rm -f "$LITELLM_RUST_CONTAINER" >/dev/null 2>&1 || true
  log "starting LiteLLM ${LITELLM_VERSION} Rust-first (LITELLM_RUST_FIRST=true) on 127.0.0.1:$LITELLM_RUST_PORT with ${LITELLM_WORKERS} workers"
  # shellcheck disable=SC2046 # docker_cpuset_args is intentionally word-split
  docker run -d --name "$LITELLM_RUST_CONTAINER" \
    --label lumewarp-bench=1 \
    $(docker_cpuset_args gateway) \
    --network host \
    --ulimit "nofile=$CONTAINER_NOFILE:$CONTAINER_NOFILE" \
    -e LITELLM_MASTER_KEY="$LITELLM_MASTER_KEY" \
    -e LITELLM_SALT_KEY="$LITELLM_SALT_KEY" \
    -e "DATABASE_URL=postgresql://litellm:${LITELLM_PG_PASSWORD}@127.0.0.1:${LITELLM_PG_PORT}/${LITELLM_RUST_DB}" \
    -e STORE_MODEL_IN_DB=True \
    -e LITELLM_LOG=ERROR \
    -e LITELLM_LOCAL_MODEL_COST_MAP=True \
    -e LITELLM_RUST_FIRST=true \
    -v "$cfg:/app/config.yaml:ro" \
    "$LITELLM_IMAGE" \
    --config /app/config.yaml --port "$LITELLM_RUST_PORT" --num_workers "$LITELLM_WORKERS" \
    >"$RUN_DIR/logs/docker-litellm-rust.log" 2>&1 ||
    die "docker run $LITELLM_IMAGE (Rust-first) failed (see $RUN_DIR/logs/docker-litellm-rust.log)"
  docker logs -f "$LITELLM_RUST_CONTAINER" >"$RUN_DIR/logs/litellm-rust.log" 2>&1 &
  SERVER_PIDS+=("$!")
  wait_for_container_http "litellm-rust" "http://127.0.0.1:$LITELLM_RUST_PORT/health" \
    "$LITELLM_HEALTH_TIMEOUT_SECS" "$LITELLM_RUST_CONTAINER" "$RUN_DIR/logs/litellm-rust.log" \
    -H "Authorization: Bearer ${LITELLM_MASTER_KEY}"
  ensure_spend_log_unique_ids "$LITELLM_RUST_DB"
  response="$(curl -fsS -m 60 -X POST \
    "http://127.0.0.1:$LITELLM_RUST_PORT/key/generate" \
    -H "Authorization: Bearer ${LITELLM_MASTER_KEY}" \
    -H 'content-type: application/json' \
    -d "{\"key_alias\":\"bench-rust-${RUN_ID}\",\"models\":[\"${MESSAGES_MODEL}\"]}")" ||
    die "litellm-rust /key/generate failed"
  LITELLM_RUST_API_KEY="$(python3 -I -c 'import json, sys; print(json.load(sys.stdin)["key"])' <<<"$response")" ||
    die "litellm-rust /key/generate returned no key: $response"
  [[ -n "$LITELLM_RUST_API_KEY" ]] || die "litellm-rust /key/generate returned an empty key"
  verify_litellm_rust "startup"
}

# LiteLLM: quickstart (Docker image + Postgres + virtual key + spend logs) or
# nodb (uvx, no database, the old quiet comparison).
LITELLM_PID=""
if (( BENCH_LITELLM )); then
  LITELLM_CONFIG="$RUN_DIR/configs/litellm.yaml"
  LITELLM_CONFIG_SRC="$BENCH_DIR/litellm/config.yaml"
  if [[ "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
    LITELLM_CONFIG_SRC="$BENCH_DIR/litellm/config-quickstart.yaml"
  elif [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
    LITELLM_CONFIG_SRC="$BENCH_DIR/litellm/config-cheapest-first.yaml"
  fi
  LITELLM_SED=(
    -e "s|127\.0\.0\.1:9000/v1|127.0.0.1:${MOCK_PORT}/v1|g"
    -e "s|http://127\.0\.0\.1:9000\$|http://127.0.0.1:${MOCK_PORT}|"
  )
  if [[ "$BENCH_LITELLM_MODE" == "nodb" ]] && (( AUTH )); then
    LITELLM_SED+=(
      -e "s|^  # master_key: __BENCH_MASTER_KEY__$|  master_key: \"${BENCH_API_KEY}\"|"
      -e "s|^  dangerously_permit_weak_or_unset_master_key: true$|  # BENCH_AUTH=1: master_key is set, so the weak-key escape hatch is removed.|"
    )
  fi
  sed "${LITELLM_SED[@]}" "$LITELLM_CONFIG_SRC" >"$LITELLM_CONFIG"
  grep -q "127.0.0.1:${MOCK_PORT}/v1" "$LITELLM_CONFIG" ||
    die "failed to template mock port into $LITELLM_CONFIG"
  if [[ "$BENCH_LITELLM_MODE" == "nodb" ]]; then
    if (( AUTH )); then
      grep -qx "  master_key: \"${BENCH_API_KEY}\"" "$LITELLM_CONFIG" ||
        die "failed to template general_settings.master_key into $LITELLM_CONFIG"
      if grep -q "^  dangerously_permit_weak_or_unset_master_key:" "$LITELLM_CONFIG"; then
        die "BENCH_AUTH=1 must remove dangerously_permit_weak_or_unset_master_key from $LITELLM_CONFIG"
      fi
    else
      if grep -q "^  master_key:" "$LITELLM_CONFIG"; then
        die "general_settings.master_key must stay unset without BENCH_AUTH=1 in $LITELLM_CONFIG"
      fi
    fi
  else
    # The quickstart point is a real database with spend rows; refuse a config
    # that would silently turn that off.
    if grep -qE '^[[:space:]]*disable_spend_logs:[[:space:]]*true' "$LITELLM_CONFIG"; then
      die "the quickstart LiteLLM config must keep spend logs enabled in $LITELLM_CONFIG"
    fi
    if grep -q '^[[:space:]]*dangerously_permit_weak_or_unset_master_key:' "$LITELLM_CONFIG"; then
      die "the quickstart LiteLLM config must not use the weak-key escape hatch"
    fi
  fi

  if [[ "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
    require_docker "LiteLLM quickstart"
    resolve_litellm_image
    LITELLM_MASTER_KEY="$(python3 -I -c 'import secrets; print("sk-" + secrets.token_hex(32))')"
    LITELLM_SALT_KEY="$(python3 -I -c 'import secrets; print("sk-" + secrets.token_hex(32))')"
    start_litellm_postgres
    LITELLM_CONTAINER="lumewarp-bench-litellm-$RUN_ID"
    docker rm -f "$LITELLM_CONTAINER" >/dev/null 2>&1 || true
    log "starting LiteLLM ${LITELLM_VERSION} (quickstart container) on 127.0.0.1:$LITELLM_PORT with ${LITELLM_WORKERS} workers"
    # shellcheck disable=SC2046 # docker_cpuset_args is intentionally word-split
    docker run -d --name "$LITELLM_CONTAINER" \
      --label lumewarp-bench=1 \
      $(docker_cpuset_args gateway) \
      --network host \
      --ulimit "nofile=$CONTAINER_NOFILE:$CONTAINER_NOFILE" \
      -e LITELLM_MASTER_KEY="$LITELLM_MASTER_KEY" \
      -e LITELLM_SALT_KEY="$LITELLM_SALT_KEY" \
      -e "DATABASE_URL=postgresql://litellm:${LITELLM_PG_PASSWORD}@127.0.0.1:${LITELLM_PG_PORT}/litellm" \
      -e STORE_MODEL_IN_DB=True \
      -e LITELLM_LOG=ERROR \
      -e LITELLM_LOCAL_MODEL_COST_MAP=True \
      -v "$LITELLM_CONFIG:/app/config.yaml:ro" \
      "$LITELLM_IMAGE" \
      --config /app/config.yaml --port "$LITELLM_PORT" --num_workers "$LITELLM_WORKERS" \
      >"$RUN_DIR/logs/docker-litellm.log" 2>&1 ||
      die "docker run $LITELLM_IMAGE failed (see $RUN_DIR/logs/docker-litellm.log)"
    docker logs -f "$LITELLM_CONTAINER" >"$RUN_DIR/logs/litellm.log" 2>&1 &
    LITELLM_LOG_PID=$!
    SERVER_PIDS+=("$LITELLM_LOG_PID")
    LITELLM_IS_CONTAINER=1
    # No host pid: the container runs under another UID, so /proc sampling and
    # `kill -0` are unavailable to this user. Docker answers both questions.
    LITELLM_PID=""
    wait_for_container_http "litellm (quickstart)" "http://127.0.0.1:$LITELLM_PORT/health" \
      "$LITELLM_HEALTH_TIMEOUT_SECS" "$LITELLM_CONTAINER" "$RUN_DIR/logs/litellm.log" \
      -H "Authorization: Bearer ${LITELLM_MASTER_KEY}"
    ensure_spend_log_unique_ids litellm
    LITELLM_KEY_RESPONSE="$(curl -fsS -m 60 -X POST \
      "http://127.0.0.1:$LITELLM_PORT/key/generate" \
      -H "Authorization: Bearer ${LITELLM_MASTER_KEY}" \
      -H 'content-type: application/json' \
      -d "{\"key_alias\":\"bench-${RUN_ID}\",\"models\":[\"mock\",\"mock-embedding\",\"${MESSAGES_MODEL}\"]}")" ||
      die "LiteLLM /key/generate failed"
    LITELLM_API_KEY="$(python3 -I -c '
import json, sys
print(json.load(sys.stdin)["key"])
' <<<"$LITELLM_KEY_RESPONSE")" ||
      die "LiteLLM /key/generate returned no key: $LITELLM_KEY_RESPONSE"
    [[ -n "$LITELLM_API_KEY" ]] || die "LiteLLM /key/generate returned an empty key"
    curl -fsS -m 60 -o /dev/null -H "Authorization: Bearer ${LITELLM_API_KEY}" \
      -H 'content-type: application/json' -d "$REQUEST_BODY" \
      "http://127.0.0.1:$LITELLM_PORT/v1/chat/completions" ||
      die "LiteLLM rejected a chat request with the virtual key"
    log "created the LiteLLM virtual key and verified a chat request"
    if (( BENCH_MESSAGES )); then
      start_litellm_rust
    fi
  else
    LITELLM_POLICY_ENV=()
    if [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
      # LiteLLM's config schema only accepts its built-in strategy names, so the
      # proxy is given the custom strategy through a worker startup hook:
      # install() wraps Router.routing_strategy_init, and the strategy appends to
      # the marker file the first time it runs (checked below).
      LITELLM_POLICY_MARKER="$RUN_DIR/logs/litellm-policy-used.txt"
      LITELLM_POLICY_ENV=(
        "LITELLM_WORKER_STARTUP_HOOKS=cheapest_first_strategy:install"
        "PYTHONPATH=$BENCH_DIR/litellm"
        "LW_BENCH_POLICY_MARKER=$LITELLM_POLICY_MARKER"
      )
    fi
    LITELLM_HEALTH_ARGS=()
    if (( AUTH )); then
      # /health is behind user_api_key_auth once a master key is configured.
      LITELLM_HEALTH_ARGS+=(-H "Authorization: Bearer ${BENCH_API_KEY}")
    fi
  fi
  if [[ "$BENCH_LITELLM_MODE" == "nodb" && "$BENCH_RUNTIME" == "container" ]]; then
    # The pinned image without DATABASE_URL, the container counterpart of uvx:
    # host network, gateway cpuset, the same raised nofile as Lumewarp.
    require_docker "LiteLLM in BENCH_RUNTIME=container"
    resolve_litellm_image
    LITELLM_CONTAINER="lumewarp-bench-litellm-$RUN_ID"
    docker rm -f "$LITELLM_CONTAINER" >/dev/null 2>&1 || true
    LITELLM_CONTAINER_ARGS=()
    LITELLM_CONTAINER_ENV=(
      LITELLM_LOG=ERROR
      LITELLM_DONT_SHOW_FEEDBACK_BOX=True
      LITELLM_LOCAL_MODEL_COST_MAP=True
      DISABLE_SCHEMA_UPDATE=True
    )
    if [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
      # Same worker startup hook as the uvx path; the marker goes to a
      # directory the container (root) can write and this user can clean up.
      LITELLM_POLICY_DIR="$RUN_DIR/litellm-policy"
      mkdir -p "$LITELLM_POLICY_DIR"
      chmod 0777 "$LITELLM_POLICY_DIR"
      LITELLM_POLICY_MARKER="$LITELLM_POLICY_DIR/litellm-policy-used.txt"
      if [[ "$BENCH_IN_DOCKER" == "1" ]]; then
        LITELLM_STRATEGY_MOUNT="$RUN_DIR/litellm-strategy"
        mkdir -p "$LITELLM_STRATEGY_MOUNT"
        cp -R "$BENCH_DIR/litellm/." "$LITELLM_STRATEGY_MOUNT/"
        chmod -R a+rX "$LITELLM_STRATEGY_MOUNT"
      else
        LITELLM_STRATEGY_MOUNT="$BENCH_DIR/litellm"
      fi
      LITELLM_CONTAINER_ARGS+=(
        -v "$LITELLM_STRATEGY_MOUNT:/bench-litellm:ro"
        -v "$LITELLM_POLICY_DIR:/bench-policy"
      )
      LITELLM_CONTAINER_ENV+=(
        "LITELLM_WORKER_STARTUP_HOOKS=cheapest_first_strategy:install"
        "PYTHONPATH=/bench-litellm"
        "LW_BENCH_POLICY_MARKER=/bench-policy/litellm-policy-used.txt"
      )
    fi
    LITELLM_DOCKER_ENV=()
    for assignment in "${LITELLM_CONTAINER_ENV[@]}"; do
      LITELLM_DOCKER_ENV+=(-e "${assignment%%=*}")
    done
    log "starting LiteLLM ${LITELLM_VERSION} (nodb container) on 127.0.0.1:$LITELLM_PORT with ${LITELLM_WORKERS} workers"
    # shellcheck disable=SC2046 # docker_cpuset_args is intentionally word-split
    env "${LITELLM_CONTAINER_ENV[@]}" docker run -d --name "$LITELLM_CONTAINER" \
      --label lumewarp-bench=1 \
      $(docker_cpuset_args gateway) \
      --network host \
      --ulimit "nofile=$CONTAINER_NOFILE:$CONTAINER_NOFILE" \
      "${LITELLM_DOCKER_ENV[@]}" \
      ${LITELLM_CONTAINER_ARGS[@]+"${LITELLM_CONTAINER_ARGS[@]}"} \
      -v "$LITELLM_CONFIG:/app/config.yaml:ro" \
      "$LITELLM_IMAGE" \
      --config /app/config.yaml --host 127.0.0.1 --port "$LITELLM_PORT" \
      --num_workers "$LITELLM_WORKERS" \
      >"$RUN_DIR/logs/docker-litellm.log" 2>&1 ||
      die "docker run $LITELLM_IMAGE failed (see $RUN_DIR/logs/docker-litellm.log)"
    docker logs -f "$LITELLM_CONTAINER" >"$RUN_DIR/logs/litellm.log" 2>&1 &
    LITELLM_LOG_PID=$!
    SERVER_PIDS+=("$LITELLM_LOG_PID")
    LITELLM_IS_CONTAINER=1
    LITELLM_PID=""
    wait_for_container_http "litellm (nodb container)" "http://127.0.0.1:$LITELLM_PORT/health" \
      "$HEALTH_TIMEOUT_SECS" "$LITELLM_CONTAINER" "$RUN_DIR/logs/litellm.log" \
      ${LITELLM_HEALTH_ARGS[@]+"${LITELLM_HEALTH_ARGS[@]}"}
  elif [[ "$BENCH_LITELLM_MODE" == "nodb" ]]; then
    log "starting LiteLLM ${LITELLM_VERSION} (nodb) on 127.0.0.1:$LITELLM_PORT with ${LITELLM_WORKERS} workers (first run downloads packages)"
    pinned "$BENCH_CPUSET_GATEWAY" \
      env \
      ${LITELLM_POLICY_ENV[@]+"${LITELLM_POLICY_ENV[@]}"} \
      LITELLM_LOG=ERROR \
      LITELLM_DONT_SHOW_FEEDBACK_BOX=True \
      LITELLM_LOCAL_MODEL_COST_MAP=True \
      DISABLE_SCHEMA_UPDATE=True \
      uvx --from "litellm[proxy]==${LITELLM_VERSION}" litellm \
      --config "$LITELLM_CONFIG" \
      --host 127.0.0.1 \
      --port "$LITELLM_PORT" \
      --num_workers "$LITELLM_WORKERS" \
      >"$RUN_DIR/logs/litellm.log" 2>&1 &
    LITELLM_PID=$!
    SERVER_PIDS+=("$LITELLM_PID")
    wait_for_http "litellm" "http://127.0.0.1:$LITELLM_PORT/health" "$HEALTH_TIMEOUT_SECS" "$LITELLM_PID" "$RUN_DIR/logs/litellm.log" "${LITELLM_HEALTH_ARGS[@]}"
  fi
fi

# Let LiteLLM's workers finish booting (health is served before every worker is
# ready) and let the whole machine settle before the direct baseline.
log "settling for ${SETTLE_SECS}s"
sleep "$SETTLE_SECS"

# With a policy, prove it is in effect before measuring anything: Lumewarp
# would not have started without the plugin, and LiteLLM's strategy writes a
# marker on its first routing decision.
if [[ "$BENCH_POLICY" == "cheapest-first" ]]; then
  LUMEWARP_POLICY_ARGS=()
  if [[ -n "$LUMEWARP_API_KEY" ]]; then
    LUMEWARP_POLICY_ARGS+=(-H "Authorization: Bearer ${LUMEWARP_API_KEY}")
  fi
  curl -fsS -m 30 -o /dev/null -H 'content-type: application/json' \
    ${LUMEWARP_POLICY_ARGS[@]+"${LUMEWARP_POLICY_ARGS[@]}"} \
    -d "$REQUEST_BODY" "http://127.0.0.1:$LUMEWARP_PORT/v1/chat/completions" ||
    die "lumewarp did not answer with the cheapest-first router"
  if (( BENCH_LITELLM )); then
    LITELLM_POLICY_ARGS=()
    if [[ -n "$LITELLM_API_KEY" ]]; then
      LITELLM_POLICY_ARGS+=(-H "Authorization: Bearer ${LITELLM_API_KEY}")
    fi
    curl -fsS -m 30 -o /dev/null -H 'content-type: application/json' \
      ${LITELLM_POLICY_ARGS[@]+"${LITELLM_POLICY_ARGS[@]}"} \
      -d "$REQUEST_BODY" "http://127.0.0.1:$LITELLM_PORT/v1/chat/completions" ||
      die "litellm did not answer with the cheapest-first router"
    [[ -s "$LITELLM_POLICY_MARKER" ]] ||
      die "litellm answered without running the cheapest-first strategy (no $LITELLM_POLICY_MARKER): the worker startup hook did not install"
    # The strategy records what it chose; m0 is the cheapest of the five.
    grep -q "deployment=m0" "$LITELLM_POLICY_MARKER" ||
      die "litellm's cheapest-first strategy did not pick m0: $(tr '\n' ' ' <"$LITELLM_POLICY_MARKER")"
    log "verified the cheapest-first policy on both gateways (litellm picked m0)"
  fi
fi

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

base_url() {
  case "$1" in
    direct) printf 'http://127.0.0.1:%s' "$MOCK_PORT" ;;
    lumewarp | lumewarp-rewrite) printf 'http://127.0.0.1:%s' "$LUMEWARP_PORT" ;;
    litellm) printf 'http://127.0.0.1:%s' "$LITELLM_PORT" ;;
    litellm-rust) printf 'http://127.0.0.1:%s' "$LITELLM_RUST_PORT" ;;
    *) die "unknown target: $1" ;;
  esac
}

# The bearer each target requires. direct is the open baseline; in quickstart
# mode Lumewarp has a control-plane key and LiteLLM a virtual key.
target_key() {
  case "$1" in
    direct) printf '' ;;
    lumewarp | lumewarp-rewrite) printf '%s' "$LUMEWARP_API_KEY" ;;
    litellm) printf '%s' "$LITELLM_API_KEY" ;;
    litellm-rust) printf '%s' "$LITELLM_RUST_API_KEY" ;;
    *) die "unknown target: $1" ;;
  esac
}

server_pid() {
  case "$1" in
    direct) printf '%s' "$MOCK_PID" ;;
    lumewarp | lumewarp-rewrite) printf '%s' "$LUMEWARP_PID" ;;
    litellm) printf '%s' "$LITELLM_PID" ;;
    litellm-rust) printf '' ;;
    *) die "unknown target: $1" ;;
  esac
}

# The container a target runs in, or empty for a host process: LiteLLM in
# quickstart (both runtimes) and nodb (container runtime), Lumewarp in the
# container runtime (standalone, or the harness's gateway).
server_container() {
  case "$1" in
    lumewarp | lumewarp-rewrite)
      if [[ -n "$LUMEWARP_CONTAINER" ]]; then
        printf '%s' "$LUMEWARP_CONTAINER"
      else
        printf '%s' "$LUMEWARP_CP_GATEWAY_CONTAINER"
      fi
      ;;
    litellm)
      if [[ "$LITELLM_IS_CONTAINER" == 1 ]]; then
        printf '%s' "$LITELLM_CONTAINER"
      fi
      ;;
    litellm-rust) printf '%s' "$LITELLM_RUST_CONTAINER" ;;
    *) printf '' ;;
  esac
}

logfile_for() {
  case "$1" in
    direct) printf '%s' "$RUN_DIR/logs/mock.log" ;;
    lumewarp | lumewarp-rewrite)
      if [[ -n "$CP_HARNESS_STATE" ]]; then
        # The harness writes cp.log, gateway.log, migrate.log and docker.log;
        # a find|head picks whichever the directory order yields.
        printf '%s' "$CP_HARNESS_STATE/logs/gateway.log"
        return
      fi
      printf '%s' "$RUN_DIR/logs/lumewarp.log"
      ;;
    *) printf '%s' "$RUN_DIR/logs/$1.log" ;;
  esac
}

ensure_alive() {
  local target="$1" pid logfile container
  container="$(server_container "$target")"
  if [[ -n "$container" ]]; then
    if [[ "$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null)" != "true" ]]; then
      tail -n 40 "$(logfile_for "$target")" >&2 2>/dev/null || true
      docker logs "$container" >&2 2>/dev/null | tail -n 80 || true
      die "target $target exited during the run (container $container)"
    fi
    return
  fi
  pid="$(server_pid "$target")"
  logfile="$(logfile_for "$target")"
  if ! kill -0 "$pid" 2>/dev/null; then
    tail -n 40 "$logfile" >&2 2>/dev/null || true
    die "target $target exited during the run (see $logfile)"
  fi
}

connections_for_rate() {
  local rate="$1" conns fd_limit fd_cap
  # Half a second of requests in flight, so the connection count is not the
  # bottleneck (the mock adds ~50 ms, gateways more when saturated).
  conns=$(((rate + 1) / 2))
  (( conns < 64 )) && conns=64
  fd_limit="$(ulimit -n)"
  fd_cap=$((fd_limit - 1024))
  (( fd_cap < 64 )) && fd_cap=$((fd_limit / 2))
  (( fd_cap < 64 )) && fd_cap=64
  (( conns > fd_cap )) && conns=$fd_cap
  printf '%s' "$conns"
}

# Container targets are sampled from their cgroup v2 files (CPU from
# usage_usec, memory = anon, no fd count; see cgroup_sampler.py). The sampler
# fails loudly instead of writing zeros: in container runtime a failure ends
# the run; in host runtime (only LiteLLM quickstart is a container there) it is
# logged and that target's CPU/memory cells stay empty, as before.
start_container_sampler() {
  local container="$1" out="$2"
  pinned "$BENCH_CPUSET_LOAD" python3 -I "$SCRIPT_DIR/cgroup_sampler.py" \
    --container "$container" --interval 1 --out "$out" \
    >"$RUN_DIR/logs/sampler.log" 2>&1 &
  SAMPLER_PID=$!
  sleep 0.3
  if ! kill -0 "$SAMPLER_PID" 2>/dev/null; then
    cat "$RUN_DIR/logs/sampler.log" >&2 2>/dev/null || true
    SAMPLER_PID=""
    if [[ "$BENCH_RUNTIME" == "container" ]]; then
      die "cgroup sampler failed for container $container (see $RUN_DIR/logs/sampler.log)"
    fi
    log "warning: cgroup sampler failed for container $container; its CPU/memory cells stay empty"
  fi
}

start_sampler() {
  local pid="$1" out="$2"
  SAMPLER_PID=""
  if [[ -z "$pid" ]]; then
    if [[ "$LITELLM_SAMPLER_WARNED" == 0 ]]; then
      log "note: CPU/PSS sampling is unavailable for this target; its cells stay empty"
      LITELLM_SAMPLER_WARNED=1
    fi
    return 0
  fi
  pinned "$BENCH_CPUSET_LOAD" python3 -I "$SCRIPT_DIR/proc_sampler.py" \
    --pid "$pid" --interval 1 --out "$out" \
    >"$RUN_DIR/logs/sampler.log" 2>&1 &
  SAMPLER_PID=$!
  sleep 0.3
  if ! kill -0 "$SAMPLER_PID" 2>/dev/null; then
    log "warning: /proc sampler failed for pid $pid; CPU/PSS for this scenario will be missing"
    SAMPLER_PID=""
  fi
}

# Sample a target for one scenario: its container's cgroup, or its host
# process tree from /proc.
start_target_sampler() {
  local target="$1" out="$2" container
  container="$(server_container "$target")"
  if [[ -n "$container" ]]; then
    SAMPLER_PID=""
    start_container_sampler "$container" "$out"
  else
    start_sampler "$(server_pid "$target")" "$out"
  fi
}

stop_sampler() {
  if [[ -n "$SAMPLER_PID" ]] && kill -0 "$SAMPLER_PID" 2>/dev/null; then
    # With pinning, SAMPLER_PID is the `pinned` subshell and the sampler is its
    # taskset child: TERM the whole tree, or the sampler outlives the scenario
    # and keeps appending rows to its CSV.
    kill_tree "$SAMPLER_PID" TERM
    wait "$SAMPLER_PID" 2>/dev/null || true
  fi
  SAMPLER_PID=""
}

run_load() {
  # Run a load generator in the background but wait for it, so the signal trap
  # can fire immediately (and kill the load generator) instead of waiting for
  # the current oha/sse-bench run to finish.
  local status=0
  pinned "$BENCH_CPUSET_LOAD" "$@" &
  LOAD_PID=$!
  wait "$LOAD_PID" || status=$?
  LOAD_PID=""
  return "$status"
}

# The model a target is called with; the upstream always sees `mock`.
# The model a target is called with, for a body that names `base` (default MODEL).
target_model() {
  local base="${2:-$MODEL}"
  if [[ "$1" == "lumewarp-rewrite" ]]; then
    printf '%s' "$base-renamed"
  else
    printf '%s' "$base"
  fi
}

# The bench model `body` names: EMBED_MODEL or MODEL.
body_model() {
  if [[ "$1" == *"\"model\":\"$EMBED_MODEL\""* ]]; then
    printf '%s' "$EMBED_MODEL"
  else
    printf '%s' "$MODEL"
  fi
}

# `body` with the model a target is called with.
body_for() {
  local target="$1" body="$2" base old new
  base="$(body_model "$body")"
  old="\"model\":\"$base\""
  new="\"model\":\"$(target_model "$target" "$base")\""
  printf '%s' "${body/"$old"/"$new"}"
}

run_oha() {
  local target="$1" rate="$2" duration="$3" out="$4" path="${5:-/v1/chat/completions}" body="${6:-$REQUEST_BODY}"
  local conns key
  local -a auth_args=()
  conns="$(connections_for_rate "$rate")"
  key="$(target_key "$target")"
  if [[ -n "$key" ]]; then
    auth_args+=(-H "Authorization: Bearer ${key}")
  fi
  run_load oha \
    --no-tui \
    --output-format json \
    -o "$out" \
    -q "$rate" \
    --latency-correction \
    -z "${duration}s" \
    -c "$conns" \
    -m POST \
    -T application/json \
    -d "$(body_for "$target" "$body")" \
    -t 600s \
    ${auth_args[@]+"${auth_args[@]}"} \
    "$(base_url "$target")$path"
}

run_sse() {
  local target="$1" concurrency="$2" duration="$3" out="$4" endpoint="${5:-chat}" model="${6:-$MODEL}" key
  local -a auth_args=()
  key="$(target_key "$target")"
  if [[ -n "$key" ]]; then
    auth_args+=(--api-key "$key")
  fi
  run_load "$SSE_BENCH_BIN" \
    --url "$(base_url "$target")" \
    --endpoint "$endpoint" \
    --model "$(target_model "$target" "$model")" \
    ${auth_args[@]+"${auth_args[@]}"} \
    --concurrency "$concurrency" \
    --duration-secs "$duration" \
    --out "$out"
}

append_manifest() {
  printf '%s\n' "$1" >>"$RUN_DIR/scenarios.jsonl"
}

# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #

run_nonstream() {
  local target="$1" rate="$2" rep="$3"
  local out_dir="$RUN_DIR/nonstream/$target"
  local raw="$out_dir/rate-${rate}.rep${rep}.json"
  local cpu="$out_dir/rate-${rate}.rep${rep}.cpu.csv"
  local warmup="$out_dir/warmup-rate-${rate}.rep${rep}.json"
  local conns
  conns="$(connections_for_rate "$rate")"
  mkdir -p "$out_dir"

  ensure_alive "$target"
  if (( WARMUP_SECS > 0 )); then
    log "  warmup ${WARMUP_SECS}s: nonstream $target @ ${rate} rps (rep ${rep}/${REPEAT})"
    if ! run_oha "$target" "$rate" "$WARMUP_SECS" "$warmup"; then
      die "warmup oha failed: nonstream $target @ ${rate} rps"
    fi
    sleep 1
  fi

  ensure_alive "$target"
  log "  measure ${DURATION_SECS}s: nonstream $target @ ${rate} rps (${conns} connections, rep ${rep}/${REPEAT})"
  start_target_sampler "$target" "$cpu"
  if ! run_oha "$target" "$rate" "$DURATION_SECS" "$raw"; then
    stop_sampler
    die "oha failed: nonstream $target @ ${rate} rps"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "oha produced no JSON: nonstream $target @ ${rate} rps"
  ensure_alive "$target"

  append_manifest "{\"kind\":\"nonstream\",\"target\":\"${target}\",\"rate\":${rate},\"repetition\":${rep},\"connections\":${conns},\"duration_secs\":${DURATION_SECS},\"raw\":\"nonstream/${target}/rate-${rate}.rep${rep}.json\",\"cpu\":\"nonstream/${target}/rate-${rate}.rep${rep}.cpu.csv\"}"
}

# Large non-stream response. No warmup: one scenario, and few requests per second.
run_embeddings() {
  local target="$1" rate="$2" rep="$3"
  local out_dir="$RUN_DIR/embeddings/$target"
  local raw="$out_dir/rate-${rate}.rep${rep}.json"
  local cpu="$out_dir/rate-${rate}.rep${rep}.cpu.csv"
  local conns
  conns="$(connections_for_rate "$rate")"
  mkdir -p "$out_dir"

  ensure_alive "$target"
  log "  measure ${DURATION_SECS}s: embeddings $target @ ${rate} rps (rep ${rep}/${REPEAT})"
  start_target_sampler "$target" "$cpu"
  if ! run_oha "$target" "$rate" "$DURATION_SECS" "$raw" /v1/embeddings "$EMBED_BODY"; then
    stop_sampler
    die "oha failed: embeddings $target @ ${rate} rps"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "oha produced no JSON: embeddings $target @ ${rate} rps"
  ensure_alive "$target"

  append_manifest "{\"kind\":\"embeddings\",\"target\":\"${target}\",\"rate\":${rate},\"repetition\":${rep},\"connections\":${conns},\"duration_secs\":${DURATION_SECS},\"raw\":\"embeddings/${target}/rate-${rate}.rep${rep}.json\",\"cpu\":\"embeddings/${target}/rate-${rate}.rep${rep}.cpu.csv\"}"
}

run_stream() {
  local target="$1" concurrency="$2" rep="$3"
  local out_dir="$RUN_DIR/stream/$target"
  local raw="$out_dir/c${concurrency}.rep${rep}.json"
  local cpu="$out_dir/c${concurrency}.rep${rep}.cpu.csv"
  mkdir -p "$out_dir"

  ensure_alive "$target"
  log "  measure ${DURATION_SECS}s: stream $target @ concurrency ${concurrency} (rep ${rep}/${REPEAT})"
  start_target_sampler "$target" "$cpu"
  if ! run_sse "$target" "$concurrency" "$DURATION_SECS" "$raw"; then
    stop_sampler
    die "sse-bench failed: stream $target @ concurrency ${concurrency}"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "sse-bench produced no JSON: stream $target @ concurrency ${concurrency}"
  ensure_alive "$target"

  append_manifest "{\"kind\":\"stream\",\"target\":\"${target}\",\"concurrency\":${concurrency},\"repetition\":${rep},\"duration_secs\":${DURATION_SECS},\"raw\":\"stream/${target}/c${concurrency}.rep${rep}.json\",\"cpu\":\"stream/${target}/c${concurrency}.rep${rep}.cpu.csv\"}"
}

# POST /v1/messages, non-stream (BENCH_MESSAGES=1): the same shape as
# run_nonstream, with the Anthropic body and its own directory.
run_messages_nonstream() {
  local target="$1" rate="$2" rep="$3"
  local out_dir="$RUN_DIR/messages-nonstream/$target"
  local raw="$out_dir/rate-${rate}.rep${rep}.json"
  local cpu="$out_dir/rate-${rate}.rep${rep}.cpu.csv"
  local warmup="$out_dir/warmup-rate-${rate}.rep${rep}.json"
  local conns
  conns="$(connections_for_rate "$rate")"
  mkdir -p "$out_dir"

  ensure_alive "$target"
  if (( WARMUP_SECS > 0 )); then
    log "  warmup ${WARMUP_SECS}s: messages nonstream $target @ ${rate} rps (rep ${rep}/${REPEAT})"
    if ! run_oha "$target" "$rate" "$WARMUP_SECS" "$warmup" /v1/messages "$MESSAGES_BODY"; then
      die "warmup oha failed: messages nonstream $target @ ${rate} rps"
    fi
    sleep 1
  fi

  ensure_alive "$target"
  log "  measure ${DURATION_SECS}s: messages nonstream $target @ ${rate} rps (${conns} connections, rep ${rep}/${REPEAT})"
  start_target_sampler "$target" "$cpu"
  if ! run_oha "$target" "$rate" "$DURATION_SECS" "$raw" /v1/messages "$MESSAGES_BODY"; then
    stop_sampler
    die "oha failed: messages nonstream $target @ ${rate} rps"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "oha produced no JSON: messages nonstream $target @ ${rate} rps"
  ensure_alive "$target"

  append_manifest "{\"kind\":\"messages_nonstream\",\"target\":\"${target}\",\"rate\":${rate},\"repetition\":${rep},\"connections\":${conns},\"duration_secs\":${DURATION_SECS},\"raw\":\"messages-nonstream/${target}/rate-${rate}.rep${rep}.json\",\"cpu\":\"messages-nonstream/${target}/rate-${rate}.rep${rep}.cpu.csv\"}"
}

# POST /v1/messages, SSE (BENCH_MESSAGES=1): TTFT is the first non-empty
# content_block_delta, the end is message_stop.
run_messages_stream() {
  local target="$1" concurrency="$2" rep="$3"
  local out_dir="$RUN_DIR/messages-stream/$target"
  local raw="$out_dir/c${concurrency}.rep${rep}.json"
  local cpu="$out_dir/c${concurrency}.rep${rep}.cpu.csv"
  mkdir -p "$out_dir"

  ensure_alive "$target"
  log "  measure ${DURATION_SECS}s: messages stream $target @ concurrency ${concurrency} (rep ${rep}/${REPEAT})"
  start_target_sampler "$target" "$cpu"
  if ! run_sse "$target" "$concurrency" "$DURATION_SECS" "$raw" messages "$MESSAGES_MODEL"; then
    stop_sampler
    die "sse-bench failed: messages stream $target @ concurrency ${concurrency}"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "sse-bench produced no JSON: messages stream $target @ concurrency ${concurrency}"
  ensure_alive "$target"

  append_manifest "{\"kind\":\"messages_stream\",\"target\":\"${target}\",\"concurrency\":${concurrency},\"repetition\":${rep},\"duration_secs\":${DURATION_SECS},\"raw\":\"messages-stream/${target}/c${concurrency}.rep${rep}.json\",\"cpu\":\"messages-stream/${target}/c${concurrency}.rep${rep}.cpu.csv\"}"
}

# Low load, non-stream: the p50-overhead gate. The mock latency is a dimension
# (0 and MOCK_LATENCY_MS), so each setting gets its own directory and manifest
# field; the aggregator groups on mock_latency_ms.
run_p50() {
  local target="$1" rate="$2" rep="$3" latency="$4"
  local out_dir="$RUN_DIR/p50/lat-${latency}/$target"
  local raw="$out_dir/rate-${rate}.rep${rep}.json"
  local cpu="$out_dir/rate-${rate}.rep${rep}.cpu.csv"
  local conns
  conns="$(connections_for_rate "$rate")"
  mkdir -p "$out_dir"

  ensure_alive "$target"
  log "  measure ${DURATION_SECS}s: p50 $target @ ${rate} rps, mock latency ${latency}ms (${conns} connections, rep ${rep}/${REPEAT})"
  start_target_sampler "$target" "$cpu"
  if ! run_oha "$target" "$rate" "$DURATION_SECS" "$raw"; then
    stop_sampler
    die "oha failed: p50 $target @ ${rate} rps, mock latency ${latency}ms"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "oha produced no JSON: p50 $target @ ${rate} rps, mock latency ${latency}ms"
  ensure_alive "$target"

  append_manifest "{\"kind\":\"p50\",\"target\":\"${target}\",\"rate\":${rate},\"repetition\":${rep},\"connections\":${conns},\"duration_secs\":${DURATION_SECS},\"mock_latency_ms\":${latency},\"raw\":\"p50/lat-${latency}/${target}/rate-${rate}.rep${rep}.json\",\"cpu\":\"p50/lat-${latency}/${target}/rate-${rate}.rep${rep}.cpu.csv\"}"
}

# --sse50k: one long run of held streams through the standalone gateway. The
# mock has four listeners (one upstream each in config-sse50k.yaml) and
# sse-bench spreads client connections over SSE50K_SOURCE_IPS, so neither side
# exhausts the ~28k loopback ephemeral ports of a single 4-tuple.
run_sse50k() {
  local out_dir="$RUN_DIR/sse50k"
  local raw="$out_dir/lumewarp.json"
  local cpu="$out_dir/lumewarp.cpu.csv"
  local ip source_ips_json
  local -a source_args=() auth_args=()
  mkdir -p "$out_dir"
  for ip in "${SSE50K_SOURCE_IP_LIST[@]}"; do
    source_args+=(--source-ip "$ip")
  done
  if [[ -n "$LUMEWARP_API_KEY" ]]; then
    auth_args+=(--api-key "$LUMEWARP_API_KEY")
  fi

  ensure_alive lumewarp
  log "  measure sse50k: ${SSE50K_CONCURRENCY} streams, ramp ${SSE50K_RAMP_SECS}s, hold ${SSE50K_HOLD_SECS}s, streams ${SSE50K_STREAM_MS}ms, probe ${SSE50K_PROBE_RPS}/s, ${#SSE50K_SOURCE_IP_LIST[@]} source IPs"
  start_target_sampler lumewarp "$cpu"
  if ! run_load "$SSE_BENCH_BIN" \
    --url "$(base_url lumewarp)" \
    --model "$MODEL" \
    ${auth_args[@]+"${auth_args[@]}"} \
    "${source_args[@]}" \
    --concurrency "$SSE50K_CONCURRENCY" \
    --ramp-secs "$SSE50K_RAMP_SECS" \
    --hold-secs "$SSE50K_HOLD_SECS" \
    --probe-rps "$SSE50K_PROBE_RPS" \
    --timeout-secs "$SSE50K_TIMEOUT_SECS" \
    --out "$raw"; then
    stop_sampler
    die "sse-bench failed: --sse50k"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "sse-bench produced no JSON: --sse50k"
  ensure_alive lumewarp
  python3 -I -c '
import json, sys
doc = json.load(open(sys.argv[1]))
peak, conc = doc.get("peak_open_streams", 0), int(sys.argv[2])
in_flight = doc.get("peak_in_flight", 0)
errors = doc.get("errors", 0)
retries = doc.get("retries", 0)
steady_ttft = (doc.get("steady_ttft") or {}).get("ttft_ms") or {}
ttft = steady_ttft.get("p99")
phases = doc.get("phases") or {}
drain = phases.get("drain") or {}
drain_secs = drain.get("duration_secs")
print(f"  sse50k result: peak established {peak}/{conc} (in-flight {in_flight}), "
      f"errors {errors}, retries {retries}, steady ttft p99 {ttft} ms, "
      f"drain {drain_secs}s")
if errors or peak < conc:
    print("  warning: the run did not hold the requested concurrency cleanly", file=sys.stderr)
' "$raw" "$SSE50K_CONCURRENCY" || true
  source_ips_json="$(python3 -I -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "${SSE50K_SOURCE_IP_LIST[@]}")"
  append_manifest "{\"kind\":\"sse50k\",\"target\":\"lumewarp\",\"concurrency\":${SSE50K_CONCURRENCY},\"ramp_secs\":${SSE50K_RAMP_SECS},\"hold_secs\":${SSE50K_HOLD_SECS},\"stream_ms\":${SSE50K_STREAM_MS},\"probe_rps\":${SSE50K_PROBE_RPS},\"source_ips\":${source_ips_json},\"raw\":\"sse50k/lumewarp.json\",\"cpu\":\"sse50k/lumewarp.cpu.csv\"}"
}

# Fixed-rate soak of Lumewarp alone: one long oha run while proc_sampler.py
# records PSS/RSS and the tree's fd count at 1 Hz (cgroup_sampler.py: anon, no
# fds, in the container runtime). The aggregator fits the
# memory slope over the whole run and over the last 75%.
run_soak() {
  local raw="$RUN_DIR/soak/lumewarp.json"
  local cpu="$RUN_DIR/soak/lumewarp.cpu.csv"
  mkdir -p "$RUN_DIR/soak"

  ensure_alive lumewarp
  log "  measure ${DURATION_SECS}s: soak lumewarp @ ${BENCH_SOAK_RATE} rps, sampling memory and fds at 1 Hz"
  start_target_sampler lumewarp "$cpu"
  if ! run_oha lumewarp "$BENCH_SOAK_RATE" "$DURATION_SECS" "$raw"; then
    stop_sampler
    die "oha failed: soak lumewarp @ ${BENCH_SOAK_RATE} rps"
  fi
  stop_sampler
  [[ -s "$raw" ]] || die "oha produced no JSON: soak lumewarp"
  ensure_alive lumewarp

  append_manifest "{\"kind\":\"soak\",\"target\":\"lumewarp\",\"rate\":${BENCH_SOAK_RATE},\"repetition\":1,\"duration_secs\":${DURATION_SECS},\"mock_latency_ms\":${MOCK_LATENCY_MS},\"raw\":\"soak/lumewarp.json\",\"cpu\":\"soak/lumewarp.cpu.csv\"}"
}

# Refuses to measure anything if the two gateway targets are not the two paths
# they claim to be: the fast path keeps the upstream's name and its length, the
# rewrite path carries the called name and is chunked.
verify_rewrite_paths() {
  local path="$1" body="$2" min_bytes="$3" target headers out size expected key
  local -a auth_args=()
  headers="$RUN_DIR/logs/verify.headers"
  out="$RUN_DIR/logs/verify.body"
  for target in lumewarp lumewarp-rewrite; do
    auth_args=()
    key="$(target_key "$target")"
    if [[ -n "$key" ]]; then
      auth_args+=(-H "Authorization: Bearer ${key}")
    fi
    expected="$(target_model "$target" "$(body_model "$body")")"
    curl -fsS -m 30 -D "$headers" -o "$out" -H 'content-type: application/json' \
      ${auth_args[@]+"${auth_args[@]}"} \
      -d "$(body_for "$target" "$body")" \
      "$(base_url "$target")$path" || die "$target: request to $path failed"
    size="$(wc -c <"$out")"
    (( size >= min_bytes )) || die "$target: $path answered $size bytes, expected at least $min_bytes"
    python3 -I -c 'import json, sys; sys.exit(json.load(open(sys.argv[1]))["model"] != sys.argv[2])' \
      "$out" "$expected" || die "$target: $path did not answer with model $expected"
    if [[ "$target" == "lumewarp" ]]; then
      grep -qi '^content-length:' "$headers" || die "fast path lost Content-Length on $path"
    else
      grep -qi '^transfer-encoding: chunked' "$headers" || die "rewrite path is not chunked on $path"
    fi
  done
  log "verified fast path and rewrite path on $path"
}

TARGETS=(direct lumewarp)
if [[ "$PROFILE" == "quick" || "$PROFILE" == "full" ]]; then
  if (( BENCH_REWRITE )); then
    TARGETS+=(lumewarp-rewrite)
    verify_rewrite_paths /v1/chat/completions "$REQUEST_BODY" 1
    if (( BENCH_EMBED_BYTES > 0 )); then
      verify_rewrite_paths /v1/embeddings "$EMBED_BODY" "$BENCH_EMBED_BYTES"
    fi
  fi
fi
if (( BENCH_LITELLM )); then
  TARGETS+=(litellm)
fi
MESSAGES_TARGETS=()
if (( BENCH_MESSAGES )); then
  MESSAGES_TARGETS=(direct lumewarp litellm litellm-rust)
  # Every target must answer the Anthropic body before anything is measured.
  for target in "${MESSAGES_TARGETS[@]}"; do
    prepare_target "$target"
    messages_key="$(target_key "$target")"
    messages_auth=()
    [[ -n "$messages_key" ]] && messages_auth=(-H "Authorization: Bearer ${messages_key}")
    curl -fsS -m 60 -o /dev/null -H 'content-type: application/json' \
      ${messages_auth[@]+"${messages_auth[@]}"} -d "$MESSAGES_BODY" \
      "$(base_url "$target")/v1/messages" ||
      die "$target did not answer POST /v1/messages for $MESSAGES_MODEL"
  done
  unset messages_key messages_auth
  log "verified POST /v1/messages on ${MESSAGES_TARGETS[*]}"
fi

# Warn once if the fd limit forced fewer connections than "half a second of
# requests in flight".
for rate in "${RATE_LIST[@]}"; do
  wanted=$(((rate + 1) / 2))
  (( wanted < 64 )) && wanted=64
  got="$(connections_for_rate "$rate")"
  if (( got < wanted )); then
    log "warning: connections for ${rate} rps capped at ${got} by open-file limit ${fd_limit}"
  fi
done

# Rotate the target order per repetition so machine drift does not always
# favour the first (direct) or last (litellm) measurement. Takes the target list
# so --p50 and the main profiles can rotate their own sets.
rotated_targets() {
  local offset="$1" i
  shift
  local -a targets=("$@")
  for (( i = 0; i < ${#targets[@]}; i++ )); do
    printf '%s\n' "${targets[$(((offset + i) % ${#targets[@]}))]}"
  done
}

if [[ "$PROFILE" == "p50" ]]; then
  P50_TARGETS=(direct lumewarp)
  if (( BENCH_LITELLM )); then
    P50_TARGETS+=(litellm)
  fi
  for latency in "${P50_LATENCY_LIST[@]}"; do
    if [[ "$latency" != "$CURRENT_MOCK_LATENCY" ]]; then
      log "restarting the mock upstream with latency ${latency}ms"
      stop_mock
      start_mock "$latency"
      sleep 2
    fi
    for (( rep = 1; rep <= REPEAT; rep++ )); do
      mapfile -t target_order < <(rotated_targets $((rep - 1)) "${P50_TARGETS[@]}")
      log "p50: mock latency ${latency}ms, repetition ${rep}/${REPEAT} (target order: ${target_order[*]})"
      for target in "${target_order[@]}"; do
        prepare_target "$target"
        run_p50 "$target" "$P50_RATE" "$rep" "$latency"
        finish_target "$target"
      done
    done
  done
elif [[ "$PROFILE" == "soak" ]]; then
  run_soak
elif [[ "$PROFILE" == "sse50k" ]]; then
  run_sse50k
else
  for (( rep = 1; rep <= REPEAT; rep++ )); do
    mapfile -t target_order < <(rotated_targets $((rep - 1)) "${TARGETS[@]}")
    log "repetition ${rep}/${REPEAT} (target order: ${target_order[*]})"
    log "non-stream: rates [${RATE_LIST[*]}] for ${DURATION_SECS}s each"
    for rate in "${RATE_LIST[@]}"; do
      for target in "${target_order[@]}"; do
        prepare_target "$target"
        run_nonstream "$target" "$rate" "$rep"
        finish_target "$target"
      done
    done
    log "stream: concurrency [${STREAM_CONCURRENCY_LIST[*]}] for ${DURATION_SECS}s each"
    for concurrency in "${STREAM_CONCURRENCY_LIST[@]}"; do
      for target in "${target_order[@]}"; do
        prepare_target "$target"
        run_stream "$target" "$concurrency" "$rep"
        finish_target "$target"
      done
    done
    if (( BENCH_EMBED_BYTES > 0 )); then
      log "embeddings: ${BENCH_EMBED_BYTES} bytes, rates [${EMBED_RATE_LIST[*]}] for ${DURATION_SECS}s each"
      for rate in "${EMBED_RATE_LIST[@]}"; do
        for target in "${target_order[@]}"; do
          # LiteLLM parses every response; this scenario is about the gateway's scanner.
          [[ "$target" == "litellm" ]] && continue
          prepare_target "$target"
          run_embeddings "$target" "$rate" "$rep"
          finish_target "$target"
        done
      done
    fi
    if (( BENCH_MESSAGES )); then
      mapfile -t messages_order < <(rotated_targets $((rep - 1)) "${MESSAGES_TARGETS[@]}")
      log "messages non-stream: rates [${MESSAGES_RATE_LIST[*]}] for ${DURATION_SECS}s each (target order: ${messages_order[*]})"
      for rate in "${MESSAGES_RATE_LIST[@]}"; do
        for target in "${messages_order[@]}"; do
          prepare_target "$target"
          run_messages_nonstream "$target" "$rate" "$rep"
          finish_target "$target"
        done
      done
      log "messages stream: concurrency [${MESSAGES_STREAM_CONCURRENCY_LIST[*]}] for ${DURATION_SECS}s each"
      for concurrency in "${MESSAGES_STREAM_CONCURRENCY_LIST[@]}"; do
        for target in "${messages_order[@]}"; do
          prepare_target "$target"
          run_messages_stream "$target" "$concurrency" "$rep"
          finish_target "$target"
        done
      done
    fi
  done
fi

# --------------------------------------------------------------------------- #
# Metadata and aggregation
# --------------------------------------------------------------------------- #

CONNECTIONS_ARG=""
for rate in "${RATE_LIST[@]}"; do
  CONNECTIONS_ARG+="${rate}:$(connections_for_rate "$rate"),"
done
CONNECTIONS_ARG="${CONNECTIONS_ARG%,}"

# Verify the realistic paths recorded data before tearing anything down: spend
# rows for LiteLLM quickstart and usage rows for the CP-mode Lumewarp.
if (( BENCH_LITELLM )) && [[ "$BENCH_LITELLM_MODE" == "quickstart" ]]; then
  for name in "${PAUSABLE_TARGETS[@]}"; do
    unpause_target "$name" 0
  done
  if (( BENCH_MESSAGES )); then
    # Still the Rust gateway after the load (a fallback would have been
    # measured as litellm-rust).
    verify_litellm_rust "after the last scenario"
    LITELLM_RUST_EXPECTED_SPEND="$(expected_spend_rows litellm-rust)"
    log "waiting for litellm-rust spend rows (~${LITELLM_RUST_EXPECTED_SPEND} successful requests, up to ${LITELLM_SPEND_WAIT_SECS}s)"
    if ! LITELLM_RUST_SPEND_LOGS="$(count_spend_logs "$LITELLM_RUST_EXPECTED_SPEND" "$LITELLM_SPEND_WAIT_SECS" "$LITELLM_RUST_DB")"; then
      die "litellm-rust wrote no LiteLLM_SpendLogs rows (see $RUN_DIR/logs/litellm-rust.log)"
    fi
    if (( LITELLM_RUST_SPEND_LOGS < LITELLM_RUST_EXPECTED_SPEND )); then
      log "warning: ${LITELLM_RUST_SPEND_LOGS} litellm-rust spend rows for ~${LITELLM_RUST_EXPECTED_SPEND} successful requests after ${LITELLM_SPEND_WAIT_SECS}s"
    fi
    log "litellm-rust spend rows: $LITELLM_RUST_SPEND_LOGS"
  fi
  LITELLM_EXPECTED_SPEND="$(expected_spend_rows litellm)"
  log "waiting for LiteLLM spend rows (~${LITELLM_EXPECTED_SPEND} successful requests, up to ${LITELLM_SPEND_WAIT_SECS}s)"
  if ! LITELLM_SPEND_LOGS="$(count_spend_logs "$LITELLM_EXPECTED_SPEND")"; then
    die "LiteLLM quickstart wrote no LiteLLM_SpendLogs rows (see $RUN_DIR/logs/litellm.log)"
  fi
  if (( LITELLM_SPEND_LOGS < LITELLM_EXPECTED_SPEND )); then
    log "warning: ${LITELLM_SPEND_LOGS} spend rows for ~${LITELLM_EXPECTED_SPEND} successful requests after ${LITELLM_SPEND_WAIT_SECS}s; LiteLLM's writer is still draining"
  fi
  log "litellm spend rows: $LITELLM_SPEND_LOGS"
fi
if [[ "$LUMEWARP_MODE" == "control-plane" ]]; then
  log "waiting for reported Lumewarp usage rows"
  if ! LUMEWARP_USAGE_EVENTS="$(count_usage_events)"; then
    die "the control plane recorded no usage_events rows for this run"
  fi
  log "lumewarp usage rows: $LUMEWARP_USAGE_EVENTS"
fi

# Engine sidecars: aggregate.py copies them into results.json and renders the
# mode, digest and row counts in summary.md.
LITELLM_IMAGE_FOR_META=""
if [[ "$BENCH_LITELLM_MODE" == "quickstart" || "$LITELLM_IS_CONTAINER" == 1 ]]; then
  LITELLM_IMAGE_FOR_META="$LITELLM_IMAGE"
fi
LUMEWARP_KEY_COUNT=0
[[ -n "$LUMEWARP_API_KEY" ]] && LUMEWARP_KEY_COUNT=1
python3 -I -c '
import json, sys
path, mode, image, digest, spend, cpuset, workers, ran, runtime = sys.argv[1:10]
doc = {
    "mode": mode,
    "runtime": runtime,
    "ran": ran == "1",
    "image": image or None,
    "image_digest": digest or None,
    "spend_logs": int(spend) if spend else None,
    "cpuset": cpuset or None,
    "workers": int(workers),
}
with open(path, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
' "$RUN_DIR/litellm-run.json" "$BENCH_LITELLM_MODE" "$LITELLM_IMAGE_FOR_META" \
  "$LITELLM_IMAGE_DIGEST" "$LITELLM_SPEND_LOGS" "$BENCH_CPUSET_GATEWAY" "$LITELLM_WORKERS" \
  "$BENCH_LITELLM" "$META_RUNTIME"
python3 -I -c '
import json, sys
path, mode, cp_url, zone, keys, usage, cpuset, runtime = sys.argv[1:9]
gw_image, gw_digest, cp_image, cp_digest = sys.argv[9:13]
doc = {
    "mode": mode,
    "runtime": runtime,
    "gateway_image": gw_image or None,
    "gateway_image_digest": gw_digest or None,
    "cp_image": cp_image or None,
    "cp_image_digest": cp_digest or None,
    "cp_url": cp_url or None,
    "zone": zone or None,
    "api_keys": int(keys),
    "usage_events": int(usage) if usage else None,
    "cpuset": cpuset or None,
}
with open(path, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
' "$RUN_DIR/lumewarp-run.json" "$LUMEWARP_MODE" "${CP_URL:-}" "${LUMEWARP_ZONE:-}" \
  "$LUMEWARP_KEY_COUNT" "$LUMEWARP_USAGE_EVENTS" "$BENCH_CPUSET_GATEWAY" "$META_RUNTIME" \
  "$LUMEWARP_GATEWAY_IMAGE" "$LUMEWARP_GATEWAY_IMAGE_DIGEST" "$LUMEWARP_CP_IMAGE" \
  "$LUMEWARP_CP_IMAGE_DIGEST"

python3 -I -c '
import json, sys
path, ran, model, rates, concurrencies, port, spend, image, digest, cpuset, workers = sys.argv[1:12]
doc = {
    "ran": ran == "1",
    "model": model,
    "rates": [int(v) for v in rates.split()],
    "stream_concurrencies": [int(v) for v in concurrencies.split()],
    "litellm_rust": {
        "env": "LITELLM_RUST_FIRST=true",
        "config": "bench/litellm/config-rust.yaml",
        "port": int(port),
        "image": image or None,
        "image_digest": digest or None,
        "spend_logs": int(spend) if spend else None,
        "cpuset": cpuset or None,
        "workers": int(workers),
        "gateway_header": "rust",
    } if ran == "1" else None,
}
with open(path, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
' "$RUN_DIR/messages-run.json" "$BENCH_MESSAGES" "$MESSAGES_MODEL" "${MESSAGES_RATE_LIST[*]}" \
  "${MESSAGES_STREAM_CONCURRENCY_LIST[*]}" "$LITELLM_RUST_PORT" "$LITELLM_RUST_SPEND_LOGS" \
  "$LITELLM_IMAGE_FOR_META" "$LITELLM_IMAGE_DIGEST" "$BENCH_CPUSET_GATEWAY" "$LITELLM_WORKERS"

# Container/docker runtime: the images (and digests) that ran instead of a binary.
WRITE_META_RUNTIME_ARGS=(--runtime "$META_RUNTIME")
if [[ "$BENCH_RUNTIME" == "container" ]]; then
  WRITE_META_RUNTIME_ARGS+=(
    --lumewarp-gateway-image "$LUMEWARP_GATEWAY_IMAGE"
    --lumewarp-gateway-image-digest "$LUMEWARP_GATEWAY_IMAGE_DIGEST"
    --lumewarp-cp-image "$LUMEWARP_CP_IMAGE"
    --lumewarp-cp-image-digest "$LUMEWARP_CP_IMAGE_DIGEST"
  )
else
  WRITE_META_RUNTIME_ARGS+=(--lumewarp-bin "$LUMEWARP_BIN")
fi
log "writing metadata"
python3 -I "$SCRIPT_DIR/write_meta.py" \
  "${WRITE_META_RUNTIME_ARGS[@]}" \
  --run-dir "$RUN_DIR" \
  --run-id "$RUN_ID" \
  --profile "$PROFILE" \
  --litellm-mode "$BENCH_LITELLM_MODE" \
  --litellm-image "$LITELLM_IMAGE_FOR_META" \
  --litellm-image-digest "$LITELLM_IMAGE_DIGEST" \
  --litellm-cpuset "$BENCH_CPUSET_GATEWAY" \
  --lumewarp-mode "$LUMEWARP_MODE" \
  --lumewarp-cpuset "$BENCH_CPUSET_GATEWAY" \
  --cpuset-mode "$CPUSET_MODE" \
  --cpuset-gateway "$BENCH_CPUSET_GATEWAY" \
  --cpuset-upstream "$BENCH_CPUSET_UPSTREAM" \
  --cpuset-load "$BENCH_CPUSET_LOAD" \
  --cpuset-db "$BENCH_CPUSET_DB" \
  --cpuset-cp "$BENCH_CPUSET_CP" \
  --auth "$AUTH_MODE" \
  --started-at "$STARTED_AT" \
  --repo-root "$REPO_ROOT" \
  --mock-port "$MOCK_PORT" \
  --lumewarp-port "$LUMEWARP_PORT" \
  --litellm-port "$LITELLM_PORT" \
  --mock-latency-ms "$MOCK_LATENCY_MS" \
  --mock-stream-chunks "$MOCK_STREAM_CHUNKS" \
  --mock-chunk-interval-ms "$MOCK_CHUNK_INTERVAL_MS" \
  --litellm-version "$LITELLM_VERSION" \
  --litellm-workers "$LITELLM_WORKERS" \
  --duration-secs "$DURATION_SECS" \
  --warmup-secs "$WARMUP_SECS" \
  --repeat "$REPEAT" \
  --rates "${RATE_LIST[*]}" \
  --stream-concurrencies "${STREAM_CONCURRENCY_LIST[*]}" \
  --connections "$CONNECTIONS_ARG" \
  --rewrite "$BENCH_REWRITE" \
  --policy "$BENCH_POLICY" \
  --embed-bytes "$BENCH_EMBED_BYTES" \
  --embed-rates "${EMBED_RATE_LIST[*]}" \
  --p50-rate "$P50_RATE" \
  --p50-duration-secs "$BENCH_P50_DURATION" \
  --p50-latencies "${P50_LATENCY_LIST[*]}" \
  --p50-repetitions "$REPEAT" \
  --soak-rate "$BENCH_SOAK_RATE" \
  --soak-duration-secs "$BENCH_SOAK_DURATION" \
  --soak-max-slope-mb-h "$BENCH_SOAK_MAX_SLOPE_MB_H" \
  --sse50k-concurrency "$SSE50K_CONCURRENCY" \
  --sse50k-ramp-secs "$SSE50K_RAMP_SECS" \
  --sse50k-hold-secs "$SSE50K_HOLD_SECS" \
  --sse50k-stream-ms "$SSE50K_STREAM_MS" \
  --sse50k-probe-rps "$SSE50K_PROBE_RPS" \
  --sse50k-source-ips "$SSE50K_SOURCE_IPS" \
  --request-body "$REQUEST_BODY" \
  --mock-bin "$MOCK_BIN" \
  --sse-bench-bin "$SSE_BENCH_BIN"

log "aggregating"
python3 -I "$SCRIPT_DIR/aggregate.py" --run-dir "$RUN_DIR"

log "done: $RUN_DIR/summary.md"
