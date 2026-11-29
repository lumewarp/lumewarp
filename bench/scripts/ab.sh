#!/usr/bin/env bash
#
# A/B two git refs on the same bench checkout.
#
#   bench/scripts/ab.sh <ref-a> <ref-b> [run.sh args...]
#   AB_REPEAT=1 bench/scripts/ab.sh main . --quick
#
# Each ref is built into its own `git worktree` under a scratch directory and the
# two release binaries are run alternately (A, B, A, B, ... AB_REPEAT times) by
# this checkout's bench/scripts/run.sh --no-build with the same ports and CPU
# sets. `run.sh` args after the refs are forwarded (e.g. --quick, --full).
#
# `.`/`WORKTREE` (or the current checkout's path) uses the current working tree,
# including uncommitted changes; other refs are detached worktrees.
#
# Defaults: BENCH_LITELLM=0, BENCH_LITELLM_MODE=nodb (the acceptance A/B is the
# standalone gateway), MOCK_PORT=9100, LUMEWARP_PORT=4100, LITELLM_PORT=4101.
# Port 4000 (the user's dev gateway) is never used. Run directories are
# `ab-<label>-<n>` under RESULTS_DIR; `ab-build.json` in each records the ref,
# commit and binary sha. Worktrees and processes are removed on exit.
#
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
RUN_SH="$SCRIPT_DIR/run.sh"
COMPARE="$SCRIPT_DIR/compare.py"

log() { printf '[ab] %s\n' "$*" >&2; }
die() {
  printf '[ab] ERROR: %s\n' "$*" >&2
  exit 2
}

usage() {
  cat <<'EOF'
A/B two git refs on the same bench checkout.

Usage: bench/scripts/ab.sh <ref-a> <ref-b> [run.sh args...]

  <ref>          a git ref (branch, tag, sha), or . / WORKTREE for this checkout
  run.sh args    forwarded to bench/scripts/run.sh (default: its own default)

Environment:
  AB_REPEAT=3           A,B pairs (one run per side per pair)
  AB_DIR=<path>         scratch dir (default ${TMPDIR:-/tmp}/lw-ab-<hash>)
  RESULTS_DIR=bench/results
  MOCK_PORT=9100        LUMEWARP_PORT=4100 (4000 is refused: the user's dev gateway)
  LITELLM_PORT=4101     unused with BENCH_LITELLM=0
  BENCH_LITELLM=0       set to 1 to start LiteLLM too (still nodb by default)
  BENCH_LITELLM_MODE=nodb
  BENCH_RUNTIME=host    the only supported runtime: ab.sh compares host
                        binaries; container A/B (two image pairs) is deferred

The gateway binaries are built with `cargo build --release` from each ref; the
bench configs, mock and run.sh come from this checkout. The comparison uses
bench/scripts/compare.py and refuses mismatched machine fingerprints, CPU sets
or profiles.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi
# Comparing two refs as images would need two gateway/control-plane image
# pairs per run; only the host runtime is supported.
if [[ "${BENCH_RUNTIME:-host}" != "host" ]]; then
  die "BENCH_RUNTIME=${BENCH_RUNTIME} is not supported by ab.sh (it A/Bs host binaries built from each ref); unset BENCH_RUNTIME or set it to host"
fi
if (($# < 2)); then
  usage >&2
  exit 2
fi
A_REF="$1"
B_REF="$2"
shift 2
RUN_ARGS=("$@")

# --------------------------------------------------------------------------- #
# Knobs and validation
# --------------------------------------------------------------------------- #

AB_REPEAT="${AB_REPEAT:-3}"
[[ "$AB_REPEAT" =~ ^[1-9][0-9]*$ ]] || die "AB_REPEAT must be a positive integer (got: $AB_REPEAT)"

MOCK_PORT="${MOCK_PORT:-9100}"
LUMEWARP_PORT="${LUMEWARP_PORT:-4100}"
LITELLM_PORT="${LITELLM_PORT:-4101}"
[[ "$LUMEWARP_PORT" != "4000" ]] ||
  die "LUMEWARP_PORT=4000 is the user's dev gateway; use the default 4100"
[[ "$MOCK_PORT" =~ ^[1-9][0-9]*$ ]] || die "MOCK_PORT must be a port number"
[[ "$LUMEWARP_PORT" =~ ^[1-9][0-9]*$ ]] || die "LUMEWARP_PORT must be a port number"
[[ "$LITELLM_PORT" =~ ^[1-9][0-9]*$ ]] || die "LITELLM_PORT must be a port number"

export MOCK_PORT LUMEWARP_PORT LITELLM_PORT
export BENCH_LITELLM="${BENCH_LITELLM:-0}"
export BENCH_LITELLM_MODE="${BENCH_LITELLM_MODE:-nodb}"
export RESULTS_DIR="${RESULTS_DIR:-$REPO_ROOT/bench/results}"
mkdir -p "$RESULTS_DIR"
RESULTS_DIR="$(cd -- "$RESULTS_DIR" && pwd)"
export RESULTS_DIR

for tool in git cargo python3 sha256sum; do
  command -v "$tool" >/dev/null 2>&1 || die "missing required tool: $tool"
done
[[ -x "$RUN_SH" ]] || die "run.sh not executable: $RUN_SH"
[[ -f "$COMPARE" ]] || die "compare.py not found: $COMPARE"

# --------------------------------------------------------------------------- #
# Labels and scratch directory
# --------------------------------------------------------------------------- #

is_worktree_ref() {
  local ref="$1"
  [[ "$ref" == "WORKTREE" || "$ref" == "." || "$ref" == "$REPO_ROOT" ]] && return 0
  [[ -d "$ref" ]] && [[ "$(cd -- "$ref" 2>/dev/null && pwd)" == "$REPO_ROOT" ]]
}

sanitize_label() {
  local label="$1"
  label="$(printf '%s' "$label" | tr -c 'A-Za-z0-9._-' '-')"
  label="${label:0:24}"
  [[ -n "$label" ]] || label="ref"
  printf '%s' "$label"
}

if is_worktree_ref "$A_REF"; then
  A_LABEL="worktree"
else
  A_LABEL="$(sanitize_label "$A_REF")"
fi
if is_worktree_ref "$B_REF"; then
  B_LABEL="worktree"
else
  B_LABEL="$(sanitize_label "$B_REF")"
fi
if [[ "$A_LABEL" == "$B_LABEL" ]]; then
  A_LABEL="${A_LABEL}-a"
  B_LABEL="${B_LABEL}-b"
fi

AB_DIR="${AB_DIR:-${TMPDIR:-/tmp}/lw-ab-$(printf '%s\n%s\n' "$A_REF" "$B_REF" | sha256sum | cut -c1-8)-$$}"
if [[ -e "$AB_DIR" ]]; then
  die "$AB_DIR already exists; remove it or set AB_DIR"
fi
mkdir -p "$AB_DIR"

WORKTREES=()
CURRENT_PID=""
LAST_RUN_DIR=""

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ -n "$CURRENT_PID" ]] && kill -0 "$CURRENT_PID" 2>/dev/null; then
    kill -TERM "$CURRENT_PID" 2>/dev/null || true
    wait "$CURRENT_PID" 2>/dev/null || true
  fi
  local wt
  for wt in "${WORKTREES[@]}"; do
    git -C "$REPO_ROOT" worktree remove --force "$wt" 2>/dev/null || true
  done
  git -C "$REPO_ROOT" worktree prune 2>/dev/null || true
  rm -rf "$AB_DIR"
  exit "$status"
}
trap cleanup EXIT INT TERM

# --------------------------------------------------------------------------- #
# Build each side
# --------------------------------------------------------------------------- #

BUILT_BIN=""
BUILT_COMMIT=""
BUILT_DIRTY=""
BUILT_LABEL=""

build_ref() {
  local side="$1" ref="$2" label="$3"
  local dir commit dirty=0
  if is_worktree_ref "$ref"; then
    dir="$REPO_ROOT"
    commit="$(git -C "$REPO_ROOT" rev-parse HEAD)"
    [[ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]] && dirty=1
    BUILT_LABEL="worktree"
  else
    commit="$(git -C "$REPO_ROOT" rev-parse --verify "$ref^{commit}")" ||
      die "unknown git ref: $ref"
    dir="$AB_DIR/worktree-$side"
    log "worktree $ref -> $dir (${commit:0:8})"
    git -C "$REPO_ROOT" worktree add --detach "$dir" "$ref" >/dev/null ||
      die "git worktree add failed for $ref"
    WORKTREES+=("$dir")
    BUILT_LABEL="$label"
  fi
  local log_file="$AB_DIR/build-$side.log"
  log "building $side: $ref @ ${commit:0:8}$([[ $dirty == 1 ]] && printf ' (dirty)')"
  if ! (
    cd "$dir/gateway" &&
      CARGO_TARGET_DIR="$dir/gateway/target" cargo build --release
  ) >"$log_file" 2>&1; then
    tail -n 40 "$log_file" >&2 || true
    die "gateway build failed for $ref (log: $log_file)"
  fi
  local bin="$dir/gateway/target/release/lumewarp"
  [[ -x "$bin" ]] || die "missing built gateway: $bin"
  BUILT_BIN="$bin"
  BUILT_COMMIT="$commit"
  BUILT_DIRTY="$dirty"
}

write_build_json() {
  local dir="$1" side="$2" requested="$3" label="$4" commit="$5" dirty="$6" bin="$7" sha="$8"
  python3 -I - "$dir/ab-build.json" "$side" "$requested" "$label" "$commit" "$dirty" "$bin" "$sha" <<'PY'
import json
import sys

path, side, requested, label, commit, dirty, binary, sha = sys.argv[1:]
with open(path, "w", encoding="utf-8") as fh:
    json.dump(
        {
            "side": side,
            "requested_ref": requested,
            "ref": label,
            "commit": commit,
            "dirty": dirty == "1",
            "binary": binary,
            "sha256": sha,
        },
        fh,
        indent=2,
    )
    fh.write("\n")
PY
}

# --------------------------------------------------------------------------- #
# Run one side
# --------------------------------------------------------------------------- #

run_side() {
  local side="$1" ref="$2" bin="$3" label="$4" rep="$5"
  local run_id="ab-${label}-${rep}"
  local dir="$RESULTS_DIR/$run_id"
  rm -rf "$dir"
  log "run $side $rep/$AB_REPEAT: $run_id ($(basename "$bin"))"
  CURRENT_PID=""
  RUN_ID="$run_id" LUMEWARP_BIN="$bin" "$RUN_SH" --no-build ${RUN_ARGS[@]+"${RUN_ARGS[@]}"} &
  CURRENT_PID=$!
  local status=0
  wait "$CURRENT_PID" || status=$?
  CURRENT_PID=""
  if ((status != 0)); then
    log "run $side $rep failed (exit $status); stopping"
    return "$status"
  fi
  [[ -f "$dir/results.json" ]] || die "run $side did not write $dir/results.json"
  LAST_RUN_DIR="$dir"
}

log "A: $A_REF ($A_LABEL), B: $B_REF ($B_LABEL), repeat=$AB_REPEAT"
log "ports: mock=$MOCK_PORT lumewarp=$LUMEWARP_PORT litellm=$LITELLM_PORT; results=$RESULTS_DIR"

build_ref a "$A_REF" "$A_LABEL"
A_BIN="$BUILT_BIN"
A_COMMIT="$BUILT_COMMIT"
A_DIRTY="$BUILT_DIRTY"
A_BUILD_LABEL="$BUILT_LABEL"

build_ref b "$B_REF" "$B_LABEL"
B_BIN="$BUILT_BIN"
B_COMMIT="$BUILT_COMMIT"
B_DIRTY="$BUILT_DIRTY"
B_BUILD_LABEL="$BUILT_LABEL"

# --------------------------------------------------------------------------- #
# Alternate the runs
# --------------------------------------------------------------------------- #

A_DIRS=()
B_DIRS=()
for ((rep = 1; rep <= AB_REPEAT; rep++)); do
  run_side a "$A_REF" "$A_BIN" "$A_LABEL" "$rep" || exit $?
  A_DIRS+=("$LAST_RUN_DIR")
  write_build_json "$LAST_RUN_DIR" a "$A_REF" "$A_BUILD_LABEL" "$A_COMMIT" "$A_DIRTY" \
    "$A_BIN" "$(sha256sum "$A_BIN" | cut -d' ' -f1)"
  run_side b "$B_REF" "$B_BIN" "$B_LABEL" "$rep" || exit $?
  B_DIRS+=("$LAST_RUN_DIR")
  write_build_json "$LAST_RUN_DIR" b "$B_REF" "$B_BUILD_LABEL" "$B_COMMIT" "$B_DIRTY" \
    "$B_BIN" "$(sha256sum "$B_BIN" | cut -d' ' -f1)"
done

log "comparing ${#A_DIRS[@]} A run(s) against ${#B_DIRS[@]} B run(s)"
python3 -I "$COMPARE" "${A_DIRS[@]}" --vs "${B_DIRS[@]}"
