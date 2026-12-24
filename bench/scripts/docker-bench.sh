#!/usr/bin/env bash
#
# Host-side wrapper for running the Lumewarp benchmark suite fully in Docker.
# Requires only bash, git, and Docker Engine on Linux (cgroup v2).
#
# Usage:
#   bench/scripts/docker-bench.sh prepare [--check] [--with-plugins]
#   bench/scripts/docker-bench.sh run [run.sh args...]
#   bench/scripts/docker-bench.sh pack [RUN_ID]
#   bench/scripts/docker-bench.sh shell
#
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BENCH_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd -- "$BENCH_DIR/.." && pwd)"

BENCH_SHARED_DIR="${BENCH_SHARED_DIR:-/var/tmp/lumewarp-bench}"
BENCH_CGROUP_ROOT="${BENCH_CGROUP_ROOT:-/sys/fs/cgroup}"
BENCH_PROC_ROOT="${BENCH_PROC_ROOT:-/proc}"
BENCH_PROBE_IMAGE="${BENCH_PROBE_IMAGE:-busybox:1.37.0-musl}"
LITELLM_VERSION="${LITELLM_VERSION:-1.115.0}"
LITELLM_IMAGE="${LITELLM_IMAGE:-docker.litellm.ai/berriai/litellm:v${LITELLM_VERSION}}"
LITELLM_PG_IMAGE="${LITELLM_PG_IMAGE:-postgres:16}"
WITH_PLUGINS="${WITH_PLUGINS:-0}"
CONTAINER_NOFILE=1048576

log() { printf '[docker-bench] %s\n' "$*" >&2; }
die() {
  printf '[docker-bench] ERROR: %s\n' "$*" >&2
  exit 2
}

usage() {
  cat <<'EOF'
Run the Lumewarp benchmark suite fully inside Docker (Linux Docker Engine, cgroup v2).

Usage:
  bench/scripts/docker-bench.sh prepare [--check] [--with-plugins]
      Preflight check, build gateway / control-plane / runner images from this
      tree, and pull the pinned LiteLLM and postgres:16 images.
      --check         run preflight checks only (no builds or pulls)
      --with-plugins  build the cheapest-first router WASM plugin into the runner
                      image (same as WITH_PLUGINS=1)

  bench/scripts/docker-bench.sh run [run.sh args...]
      Run bench/scripts/run.sh inside the runner container (e.g. --quick, --full).
      Forwards BENCH_*, LITELLM_*, LUMEWARP_*, MOCK_*, SSE50K_*, MESSAGES_*, REPEAT, RUN_ID,
      RATES, DURATION_SECS, etc. from the environment.

  bench/scripts/docker-bench.sh pack [RUN_ID]
      Create lumewarp-bench-<RUN_ID>.tar.gz in the current directory from
      ${RESULTS_DIR:-$BENCH_SHARED_DIR/results}/<RUN_ID> (default: latest run).

  bench/scripts/docker-bench.sh shell
      Start an interactive bash shell inside the runner container for debugging.
EOF
}

sha256_stdin() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | cut -c1-8
  else
    shasum -a 256 | cut -c1-8
  fi
}

compute_image_tag() {
  local sha tag dirty_hash
  sha="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  tag="$sha"
  if [[ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]]; then
    if command -v sha256sum >/dev/null 2>&1; then
      dirty_hash="$({
        git -C "$REPO_ROOT" diff --binary HEAD 2>/dev/null
        git -C "$REPO_ROOT" ls-files -o --exclude-standard -z 2>/dev/null |
          (cd "$REPO_ROOT" && xargs -0 -r sha256sum 2>/dev/null)
      } | sha256_stdin)"
    else
      dirty_hash="$({
        git -C "$REPO_ROOT" diff --binary HEAD 2>/dev/null
        git -C "$REPO_ROOT" ls-files -o --exclude-standard -z 2>/dev/null |
          (cd "$REPO_ROOT" && xargs -0 shasum -a 256 2>/dev/null || true)
      } | sha256_stdin)"
    fi
    tag="${sha}-dirty-${dirty_hash}"
  fi
  printf '%s' "$tag"
}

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

_cpuset_range() {
  if (( $1 == $2 )); then printf '%s' "$1"; else printf '%s-%s' "$1" "$2"; fi
}

AVAILABLE_CPUS=()
AVAILABLE_CPU_SPEC=""

read_host_cpus() {
  local spec="" cpu ncpu
  if command -v taskset >/dev/null 2>&1; then
    spec="$(taskset -pc $$ 2>/dev/null | sed 's/^.*: //')" || spec=""
  fi
  if [[ -z "$spec" ]]; then
    if command -v nproc >/dev/null 2>&1; then
      ncpu="$(nproc)"
    elif command -v getconf >/dev/null 2>&1; then
      ncpu="$(getconf _NPROCESSORS_ONLN)"
    else
      ncpu=1
    fi
    spec="0-$((ncpu - 1))"
  fi
  AVAILABLE_CPU_SPEC="$spec"
  AVAILABLE_CPUS=()
  while IFS= read -r cpu; do
    [[ -n "$cpu" ]] && AVAILABLE_CPUS+=("$cpu")
  done < <(cpuset_expand "$spec")
  (( ${#AVAILABLE_CPUS[@]} > 0 )) || die "no usable CPUs in host affinity list: $spec"
}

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

generate_nonce() {
  if [[ -r /proc/sys/kernel/random/uuid ]]; then
    tr -d '-' </proc/sys/kernel/random/uuid
  elif command -v od >/dev/null 2>&1 && [[ -r /dev/urandom ]]; then
    od -An -tx1 -N16 /dev/urandom | tr -d ' \n'
  else
    printf '%s-%s-%s' "$(date -u +%Y%m%dT%H%M%SZ)" "$$" "$RANDOM"
  fi
}

check_host_cgroup_visibility() {
  local probe_name probe_cid cid pid rel found=0 line
  probe_name="lw-bench-probe-$$-$RANDOM"
  # Remove the probe even when the user interrupts the check.
  trap 'docker rm -f "$probe_name" >/dev/null 2>&1 || true' EXIT INT TERM
  if ! probe_cid="$(docker run -d --name "$probe_name" --label lumewarp-bench=1 \
    "$BENCH_PROBE_IMAGE" sleep 30 2>/dev/null)"; then
    die "failed to start probe container ($BENCH_PROBE_IMAGE) to verify host cgroup visibility"
  fi
  # Always remove the probe container before returning.
  local inspect_out=""
  inspect_out="$(docker inspect -f '{{.Id}} {{.State.Pid}}' "$probe_cid" 2>/dev/null || true)"
  read -r cid pid <<< "$inspect_out"

  if [[ -n "$cid" ]]; then
    if [[ -f "${BENCH_CGROUP_ROOT}/system.slice/docker-${cid}.scope/cpu.stat" ]]; then
      found=1
    elif [[ -n "$pid" && "$pid" =~ ^[1-9][0-9]*$ && -r "${BENCH_PROC_ROOT}/${pid}/cgroup" ]]; then
      while IFS= read -r line; do
        if [[ "$line" == 0::* ]]; then
          rel="${line#0::}"
          rel="${rel#/}"
          if [[ "$rel" == *"$cid"* && -f "${BENCH_CGROUP_ROOT}/${rel}/cpu.stat" ]]; then
            found=1
            break
          fi
        fi
      done < "${BENCH_PROC_ROOT}/${pid}/cgroup"
    fi
  fi

  docker rm -f "$probe_cid" >/dev/null 2>&1 || true
  trap - EXIT INT TERM

  if (( found == 0 )); then
    die "Docker Engine's container cgroup is not visible under ${BENCH_CGROUP_ROOT} on this host (needs native Docker Engine on Linux with cgroup v2, not Docker Desktop/OrbStack or a remote daemon)"
  fi
}

preflight() {
  local tool os cg_fs docker_os ncpu nofile_hard
  os="$(uname -s)"
  if [[ "$os" != "Linux" ]]; then
    die "docker-bench.sh needs Docker Engine on Linux (detected OS: $os). macOS/Windows run Docker inside a VM where --network host and cgroup v2 sampling do not work."
  fi

  for tool in git docker stat; do
    command -v "$tool" >/dev/null 2>&1 || die "missing required tool: $tool"
  done

  cg_fs="$(stat -fc %T "$BENCH_CGROUP_ROOT" 2>/dev/null || echo unknown)"
  if [[ "$cg_fs" != "cgroup2fs" ]]; then
    die "docker-bench.sh needs Docker Engine on Linux with cgroup v2 (${BENCH_CGROUP_ROOT} is '${cg_fs}', expected 'cgroup2fs')"
  fi

  if ! docker_os="$(docker info --format '{{.OperatingSystem}}' 2>/dev/null)"; then
    die "the docker daemon is not reachable (is Docker Engine running and do you have permission to access /var/run/docker.sock?)"
  fi
  case "$docker_os" in
    *"Docker Desktop"* | *"OrbStack"* | *"Rancher Desktop"* | *"Colima"*)
      die "docker-bench.sh needs native Docker Engine on Linux, not '${docker_os}' (cgroup v2 and --network host require the host kernel)"
      ;;
  esac

  check_host_cgroup_visibility

  read_host_cpus
  ncpu=${#AVAILABLE_CPUS[@]}
  if (( ncpu < 10 )); then
    log "warning: ${ncpu} CPUs available (< 10); CPU pinning will be disabled and all processes will share the machine"
  else
    log "CPUs: ${ncpu} available (pinning enabled: 4 gateway + 2 upstream + 1 db + 1 cp + $((ncpu - 8)) load)"
  fi

  nofile_hard="$(ulimit -Hn 2>/dev/null || echo unknown)"
  if [[ "$nofile_hard" =~ ^[0-9]+$ ]] && (( nofile_hard < 65536 )); then
    log "warning: ulimit -Hn is ${nofile_hard}; raising the hard nofile limit (e.g. 1048576) is recommended"
  else
    log "open-file hard limit: ${nofile_hard}"
  fi
}

cmd_prepare() {
  local check_only=0
  while (($# > 0)); do
    case "$1" in
      --check) check_only=1 ;;
      --with-plugins) WITH_PLUGINS=1 ;;
      -h | --help) usage; exit 0 ;;
      *) die "prepare: unknown option: $1" ;;
    esac
    shift
  done

  preflight
  if (( check_only )); then
    log "preflight OK"
    return 0
  fi

  local tag git_sha git_describe git_dirty gw_image cp_image runner_image
  tag="$(compute_image_tag)"
  git_sha="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  git_describe="$(git -C "$REPO_ROOT" describe --always --dirty 2>/dev/null || echo unknown)"
  if [[ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]]; then
    git_dirty=1
  else
    git_dirty=0
  fi

  gw_image="lumewarp-bench/gateway:${tag}"
  cp_image="lumewarp-bench/control-plane:${tag}"
  runner_image="lumewarp-bench/runner:${tag}"

  log "building ${gw_image} from gateway/Dockerfile"
  (cd "$REPO_ROOT" && docker build -f gateway/Dockerfile -t "$gw_image" .)

  log "building ${cp_image} from control-plane/Dockerfile"
  (cd "$REPO_ROOT" && docker build -f control-plane/Dockerfile -t "$cp_image" .)

  log "building ${runner_image} from bench/Dockerfile (WITH_PLUGINS=${WITH_PLUGINS})"
  (
    cd "$REPO_ROOT" && docker build -f bench/Dockerfile \
      --build-arg "GIT_SHA=${git_sha}" \
      --build-arg "GIT_DESCRIBE=${git_describe}" \
      --build-arg "GIT_DIRTY=${git_dirty}" \
      --build-arg "WITH_PLUGINS=${WITH_PLUGINS}" \
      -t "$runner_image" .
  )

  log "pulling ${LITELLM_IMAGE}"
  docker pull "$LITELLM_IMAGE"

  log "pulling ${LITELLM_PG_IMAGE}"
  docker pull "$LITELLM_PG_IMAGE"

  log "prepared images:"
  log "  gateway:       ${gw_image}"
  log "  control-plane: ${cp_image}"
  log "  runner:        ${runner_image}"
  log "  litellm:       ${LITELLM_IMAGE}"
  log "  postgres:      ${LITELLM_PG_IMAGE}"
}

resolve_run_images() {
  local tag
  tag="$(compute_image_tag)"
  RUNNER_IMAGE="${BENCH_RUNNER_IMAGE:-lumewarp-bench/runner:${tag}}"
  if [[ -n "${LUMEWARP_IMAGE_VERSION:-}" ]]; then
    LUMEWARP_GATEWAY_IMAGE="${LUMEWARP_GATEWAY_IMAGE:-ghcr.io/lumewarp/lumewarp-gateway:${LUMEWARP_IMAGE_VERSION}}"
    LUMEWARP_CP_IMAGE="${LUMEWARP_CP_IMAGE:-ghcr.io/lumewarp/lumewarp-control-plane:${LUMEWARP_IMAGE_VERSION}}"
  else
    LUMEWARP_GATEWAY_IMAGE="${LUMEWARP_GATEWAY_IMAGE:-lumewarp-bench/gateway:${tag}}"
    LUMEWARP_CP_IMAGE="${LUMEWARP_CP_IMAGE:-lumewarp-bench/control-plane:${tag}}"
  fi
  local img
  for img in "$RUNNER_IMAGE" "$LUMEWARP_GATEWAY_IMAGE" "$LUMEWARP_CP_IMAGE"; do
    docker image inspect "$img" >/dev/null 2>&1 && continue
    case "$img" in
      lumewarp-bench/*)
        die "image ${img} is not present locally; run 'bench/scripts/docker-bench.sh prepare' first"
        ;;
      *)
        # A registry image (LUMEWARP_IMAGE_VERSION or an explicit *_IMAGE).
        log "pulling ${img}"
        docker pull "$img" >/dev/null || die "cannot pull ${img}"
        ;;
    esac
  done
}

# Collect env variable names to forward with bare `-e NAME` (never values on argv).
collect_forwarded_env() {
  local name
  while IFS= read -r name; do
    case "$name" in
      BENCH_* | LITELLM_* | LUMEWARP_* | MOCK_* | SSE50K_* | \
      OTLP_SINK_PORT | EMBED_RATES | RATES | STREAM_CONCURRENCIES | \
      MESSAGES_RATES | MESSAGES_STREAM_CONCURRENCIES | \
      DURATION_SECS | WARMUP_SECS | REPEAT | SETTLE_SECS | \
      HEALTH_TIMEOUT_SECS | RESULTS_DIR | RUN_ID)
        printf '%s\n' "$name"
        ;;
    esac
  done < <(compgen -e)
}

prepare_shared_dir_and_cpus() {
  mkdir -p "$BENCH_SHARED_DIR"
  BENCH_SHARED_DIR="$(cd -- "$BENCH_SHARED_DIR" && pwd -P)"
  BENCH_HOST_MARKER="$(generate_nonce)"
  printf '%s\n' "$BENCH_HOST_MARKER" >"${BENCH_SHARED_DIR}/.host-marker"
  chmod 0644 "${BENCH_SHARED_DIR}/.host-marker"

  # Create the results tree as the invoking user, not as root inside the runner.
  if [[ -z "${RESULTS_DIR:-}" ]]; then
    mkdir -p "${BENCH_SHARED_DIR}/results"
  fi

  BENCH_HOST_UID="$(id -u)"
  BENCH_HOST_GID="$(id -g)"

  read_host_cpus
  BENCH_HOST_NPROC="${#AVAILABLE_CPUS[@]}"
  BENCH_HOST_CPU_SPEC="$AVAILABLE_CPU_SPEC"

  local explicit=0 role var
  for role in GATEWAY UPSTREAM LOAD DB CP; do
    var="BENCH_CPUSET_${role}"
    [[ -n "${!var:-}" ]] && explicit=1
  done

  RUNNER_CPUSET=""
  if (( explicit == 0 )); then
    if (( BENCH_HOST_NPROC >= 10 )); then
      BENCH_CPUSET_GATEWAY="$(cpuset_slice 0 4)"
      BENCH_CPUSET_UPSTREAM="$(cpuset_slice 4 2)"
      BENCH_CPUSET_DB="$(cpuset_slice 6 1)"
      BENCH_CPUSET_CP="$(cpuset_slice 7 1)"
      BENCH_CPUSET_LOAD="$(cpuset_slice 8 $((BENCH_HOST_NPROC - 8)))"
      RUNNER_CPUSET="${BENCH_CPUSET_UPSTREAM},${BENCH_CPUSET_LOAD}"
    else
      BENCH_CPUSET_GATEWAY=""
      BENCH_CPUSET_UPSTREAM=""
      BENCH_CPUSET_DB=""
      BENCH_CPUSET_CP=""
      BENCH_CPUSET_LOAD=""
    fi
  else
    if (( BENCH_HOST_NPROC >= 10 )); then
      [[ -n "${BENCH_CPUSET_GATEWAY:-}" ]] || BENCH_CPUSET_GATEWAY="$(cpuset_slice 0 4)"
      [[ -n "${BENCH_CPUSET_UPSTREAM:-}" ]] || BENCH_CPUSET_UPSTREAM="$(cpuset_slice 4 2)"
      [[ -n "${BENCH_CPUSET_DB:-}" ]] || BENCH_CPUSET_DB="$(cpuset_slice 6 1)"
      [[ -n "${BENCH_CPUSET_CP:-}" ]] || BENCH_CPUSET_CP="$(cpuset_slice 7 1)"
      [[ -n "${BENCH_CPUSET_LOAD:-}" ]] || BENCH_CPUSET_LOAD="$(cpuset_slice 8 $((BENCH_HOST_NPROC - 8)))"
    fi
    if [[ -n "${BENCH_CPUSET_UPSTREAM:-}" && -n "${BENCH_CPUSET_LOAD:-}" ]]; then
      RUNNER_CPUSET="${BENCH_CPUSET_UPSTREAM},${BENCH_CPUSET_LOAD}"
    fi
  fi

  export BENCH_IN_DOCKER=1
  export BENCH_SHARED_DIR BENCH_HOST_MARKER BENCH_HOST_UID BENCH_HOST_GID
  export BENCH_HOST_NPROC BENCH_HOST_CPU_SPEC
  export LUMEWARP_GATEWAY_IMAGE LUMEWARP_CP_IMAGE
  if [[ -n "${BENCH_CPUSET_GATEWAY:-}" ]]; then export BENCH_CPUSET_GATEWAY; fi
  if [[ -n "${BENCH_CPUSET_UPSTREAM:-}" ]]; then export BENCH_CPUSET_UPSTREAM; fi
  if [[ -n "${BENCH_CPUSET_DB:-}" ]]; then export BENCH_CPUSET_DB; fi
  if [[ -n "${BENCH_CPUSET_CP:-}" ]]; then export BENCH_CPUSET_CP; fi
  if [[ -n "${BENCH_CPUSET_LOAD:-}" ]]; then export BENCH_CPUSET_LOAD; fi
}

cmd_run() {
  local os
  os="$(uname -s)"
  if [[ "$os" != "Linux" ]]; then
    die "docker-bench.sh needs Docker Engine on Linux (detected OS: $os)"
  fi
  docker info >/dev/null 2>&1 || die "the docker daemon is not reachable"

  # A runner killed without cleanup (SIGKILL, OOM, reboot) leaves its sibling
  # containers holding the bench ports; refuse to start on top of them.
  local leftovers
  leftovers="$(docker ps -a --filter label=lumewarp-bench=1 --format '{{.Names}}' 2>/dev/null | tr '\n' ' ')"
  if [[ -n "${leftovers// /}" ]]; then
    die "bench containers from an earlier run still exist: ${leftovers}; remove them with: docker rm -f \$(docker ps -aq --filter label=lumewarp-bench=1)"
  fi

  resolve_run_images
  prepare_shared_dir_and_cpus

  local -a docker_args=(
    run --rm
    --network host
    --pid host
    --cgroupns host
    --ulimit "nofile=${CONTAINER_NOFILE}:${CONTAINER_NOFILE}"
    --label lumewarp-bench=1
    -v /var/run/docker.sock:/var/run/docker.sock
    -v "${BENCH_CGROUP_ROOT}:/sys/fs/cgroup:ro"
    -v "${BENCH_SHARED_DIR}:${BENCH_SHARED_DIR}"
  )
  if [[ -n "$RUNNER_CPUSET" ]]; then
    docker_args+=(--cpuset-cpus "$RUNNER_CPUSET")
  fi

  local name
  while IFS= read -r name; do
    [[ -n "$name" ]] && docker_args+=(-e "$name")
  done < <(collect_forwarded_env | sort -u)

  log "running ${RUNNER_IMAGE} (shared dir: ${BENCH_SHARED_DIR})"
  docker "${docker_args[@]}" "$RUNNER_IMAGE" "$@"
}

cmd_pack() {
  local results_dir run_id target_dir archive size
  results_dir="${RESULTS_DIR:-${BENCH_SHARED_DIR}/results}"
  [[ -d "$results_dir" ]] || die "results directory not found: ${results_dir}"

  if (($# > 0)); then
    run_id="$1"
  else
    # Pick the newest run directory by modification time.
    local latest=""
    latest="$(ls -1dt "${results_dir}"/*/ 2>/dev/null | head -n1 || true)"
    [[ -n "$latest" ]] || die "no run directories found under ${results_dir}"
    run_id="$(basename "${latest%/}")"
  fi

  target_dir="${results_dir}/${run_id}"
  [[ -d "$target_dir" ]] || die "run directory not found: ${target_dir}"

  archive="${PWD}/lumewarp-bench-${run_id}.tar.gz"
  tar -czf "$archive" -C "$results_dir" "$run_id"
  size="$(du -h "$archive" | awk '{print $1}')"
  printf '%s (%s)\n' "$archive" "$size"
}

cmd_shell() {
  docker info >/dev/null 2>&1 || die "the docker daemon is not reachable"
  # A runner killed without cleanup (SIGKILL, OOM, reboot) leaves its sibling
  # containers holding the bench ports; refuse to start on top of them.
  local leftovers
  leftovers="$(docker ps -a --filter label=lumewarp-bench=1 --format '{{.Names}}' 2>/dev/null | tr '\n' ' ')"
  if [[ -n "${leftovers// /}" ]]; then
    die "bench containers from an earlier run still exist: ${leftovers}; remove them with: docker rm -f \$(docker ps -aq --filter label=lumewarp-bench=1)"
  fi

  resolve_run_images
  prepare_shared_dir_and_cpus

  local -a docker_args=(
    run --rm -it
    --entrypoint /bin/bash
    --network host
    --pid host
    --cgroupns host
    --ulimit "nofile=${CONTAINER_NOFILE}:${CONTAINER_NOFILE}"
    --label lumewarp-bench=1
    -v /var/run/docker.sock:/var/run/docker.sock
    -v "${BENCH_CGROUP_ROOT}:/sys/fs/cgroup:ro"
    -v "${BENCH_SHARED_DIR}:${BENCH_SHARED_DIR}"
  )
  local name
  while IFS= read -r name; do
    [[ -n "$name" ]] && docker_args+=(-e "$name")
  done < <(collect_forwarded_env | sort -u)

  exec docker "${docker_args[@]}" "$RUNNER_IMAGE" "$@"
}

if (($# == 0)); then
  usage
  exit 2
fi

subcmd="$1"
shift
case "$subcmd" in
  prepare) cmd_prepare "$@" ;;
  run) cmd_run "$@" ;;
  pack) cmd_pack "$@" ;;
  shell) cmd_shell "$@" ;;
  -h | --help) usage ;;
  *) die "unknown subcommand: $subcmd (try --help)" ;;
esac
