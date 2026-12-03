# Router strategies

A strategy decides which member of a router serves a request. Four are native code inside the gateway: `weighted`, `least_in_flight`, `lowest_latency` and `vllm_load`. Any other strategy is a WebAssembly component in the directory named by `LUMEWARP_ROUTER_PLUGIN_DIR`, loaded when the gateway starts. Installing or replacing one is a file write and a restart, not a gateway build: the proto, the control plane and the UI stay untouched, and the strategy's form appears from the manifest the component exports.

A strategy defines only its own settings. Names, the member list, weights, retries, fallbacks, traffic splits and stickiness belong to the gateway, so the guarantees around them (retry only before the first response byte, the retry budget) are not re-implemented per strategy.

[Gateway plugins](plugins.md) is the reference for the WIT world, the manifest, the schema subset, the sandbox and how the four plugin directories are loaded. This page is the router-strategy part: the contract, validation on write, building and installing a component, and the bench.

## The contract

A strategy crate depends on `gateway/crates/lumewarp-plugin-sdk`, implements the `lumewarp:plugin/router@1.0.0` world from `gateway/wit/plugin.wit`, and declares itself with one `register!`. [Gateway plugins](plugins.md#writing-a-plugin) carries the complete `PriorityFailover` example, the `Configure<Params, MemberParams>` and `Strategy` traits, and the `register!` field reference. `gateway/plugins/router/priority-failover` is the smallest complete crate; `gateway/plugins/router/cheapest-first` is a full example with a Python-derived pick table.

**`configure`** runs once per router when a snapshot is applied, and in standalone mode when the YAML is loaded, for built-ins too. An error refuses the whole version (a NACK with `INVALID_CONFIG`). Its text is dropped because params may be private, so report only what you could log. Precompute tables here. `configure` receives every member of the router through all its traffic splits, in declaration order.

**`pick`** runs on the request path, once per attempt: no I/O, deterministic given the candidates, the request and the RNG draws the gateway supplies for that call, and no allocation in the common case. Candidates are the eligible models only. Return `Candidate.index`, or `None` when none is acceptable; the gateway then takes its fall-through paths. The call is bounded by `Router.plugin_timeout_ms` (0 = 60 s); a timeout is treated like a trap. Built-in strategies ignore the field.

**`member_index()`, not `index`, for member tables.** `Candidate.index` is the position in the current pool, which differs per traffic split. `Candidate::member_index()` is the position in `RouterInfo::members` and in `configure`'s `members` slice. It counts through all splits in order, so a model listed in two splits is two members with their own settings.

There is deliberately no prompt or body interface.

## Validation, schemas and headers

Router strategies share the platform's manifest, schema, validation and compatibility rules with the other WASM plugin kinds; see [Gateway plugins](plugins.md) for the canonical reference:

- **Schema subset and runtime checks**: `register!` derives JSON Schema with `schemars`, but schema annotations create no runtime checks — `configure` must enforce every bound (test it with boundary payloads through both control-plane and standalone YAML paths). See [Schema subset](plugins.md#schema-subset).
- **Control-plane validation and rollouts**: three layers (UI schema, control-plane `jsonschema` validation on every router write and rollback, and `configure` on the gateway), `force: true` (`router.force_save`), rolling-upgrade schemas, `config_invalid`, and the 128-per-kind `Hello` cap. See [Control-plane validation](plugins.md#control-plane-validation).
- **Compatible changes**: under one strategy name, only add optional fields; any other change requires a new name. See [Compatible changes](plugins.md#compatible-changes).
- **No secrets in params**: params go into snapshots, the API, audit logs and gateway disks; unlike `upstream-auth`, router strategies have no `secret()` or `http-fetch`.
- **Reserved `params.headers` and `x-lumewarp-widget`**: opt-in request headers are stripped before `configure`, and credential headers (`authorization`, `proxy-authorization`, `cookie`, `set-cookie`, `x-api-key`, `x-lumewarp-key`) are always refused. See [Router strategies in Gateway plugins](plugins.md#router-strategies).

## Writing a strategy

1. Start from `gateway/plugins/router/priority-failover` (the `gateway/plugins` submodule from `lumewarp/lumewarp-plugins`; run `git submodule update --init` in a fresh clone): copy its `Cargo.toml`, `src/` and `testdata/` (not `target/`) to `gateway/plugins/router/<name>/`. The example is its own Cargo workspace (`[workspace]` in `Cargo.toml`), so it is not a member of `gateway/Cargo.toml` and needs no edit there.

   ```toml
   [package]
   name = "lumewarp-plugin-<name>"
   version = "0.1.0"
   edition = "2021"
   license = "Apache-2.0"
   publish = false

   [lib]
   crate-type = ["cdylib", "rlib"]

   [workspace]

   [dependencies]
   lumewarp-plugin-sdk = { path = "../../../crates/lumewarp-plugin-sdk" }
   schemars = { version = "1", features = ["derive"] }
   serde = { version = "1", features = ["derive"] }

   [profile.release]
   lto = true
   panic = "abort"
   opt-level = "z"
   codegen-units = 1
   ```

2. From `gateway/`, run `cargo test --manifest-path plugins/router/<name>/Cargo.toml`. This runs the generated schema-subset test and your unit tests, which call `pick` and `configure` natively through the SDK's re-exported `lookup`/`descriptors` helpers. Compare `pick` against a table generated from your reference implementation, and test `configure` with the same boundary payloads the control plane and standalone YAML will send.

3. Build the component (once per machine, add the target):

   ```sh
   rustup target add wasm32-wasip2
   cd gateway
   cargo build --release --target wasm32-wasip2 \
     --manifest-path plugins/router/<name>/Cargo.toml
   ```

   Because the crate is its own workspace, the file is
   `plugins/router/<name>/target/wasm32-wasip2/release/lumewarp_plugin_<name_with_underscores>.wasm`.

4. Copy it into the directory the gateway reads at startup and restart the gateway. The file name is yours; the plugin name comes from the manifest.

   ```sh
   cp plugins/router/<name>/target/wasm32-wasip2/release/lumewarp_plugin_<name_with_underscores>.wasm \
      /etc/lumewarp/plugins/router/<name>.wasm
   LUMEWARP_ROUTER_PLUGIN_DIR=/etc/lumewarp/plugins/router ./target/debug/lumewarp plugins
   ```

   `plugins` lists the built-ins and every loaded component; `--json` prints the descriptor array the gateway reports in `Hello`. The gateway never reloads a directory: a replaced file needs a process restart. A file that does not implement the router world, declares another kind, reuses a name or has an invalid manifest refuses startup.

5. Deploy the component to every gateway before a router names it. A gateway without it NACKs every version that references it and skips those versions; the control plane refuses a write that names it unless the write is forced.

6. `bash gateway/plugins/build.sh` builds the committed examples (`priority-failover`, `cheapest-first`) into `gateway/target/plugins/router/` (in a fresh clone, run `git submodule update --init` first); `LUMEWARP_ROUTER_PLUGIN_DIR=gateway/target/plugins/router` is enough for a local gateway.

In standalone mode, use it from the YAML:

```yaml
routers:
  - name: cost-aware
    strategy: cheapest_first
    params: {}
    members:
      - model: dear-model
        params: {input_price_nano_usd_per_mtok: 300}
      - model: cheap-model
        params: {input_price_nano_usd_per_mtok: 100}
```

## Bench

A WASM strategy costs one host call, the wire copy of the request and the eligible candidates, plus whatever `pick` does; a native built-in does not cross the boundary. Bench it with the real driver (`bench/README.md`), never with a micro-benchmark that skips the gateway.

The bench calls the router named `mock` in `bench/lumewarp/config.yaml`. Make a local, uncommitted edit that points that router at the strategy, e.g.:

```yaml
  - name: mock
    strategy: cheapest_first
    params: {}
    members:
      - model: mock-model
        params: {input_price_nano_usd_per_mtok: 1}
```

Then, from the repo root (the gateway binary itself needs no special feature; it only needs the directory):

    (cd bench/mock-upstream && cargo build --release)
    (cd gateway && cargo build --release -p lumewarp-gateway)
    LUMEWARP_ROUTER_PLUGIN_DIR=$PWD/gateway/target/plugins/router \
      LUMEWARP_BIN=$PWD/gateway/target/release/lumewarp \
      bench/scripts/run.sh --quick --no-build

`--quick` is 1000 RPS for 15 s plus SSE clients; use `--full` for the 300/1000/5000/10000 RPS run. Compare overhead p99 with the same gateway using the native `weighted` strategy, not absolute latency. There is no fixed latency budget for a plugin: slowness is reported, and `lumewarp_plugin_duration_seconds` shows it. Revert the config edit afterwards.

## Porting a Python router

`.claude/skills/port-router-to-rust/SKILL.md` turns a policy that already runs in Python into a component crate: which inputs `pick` may read (and which ones mean it cannot be a strategy), the Python-to-Rust inventory table, the crate skeleton, tests compared against the Python, installing the file and the bench. Its worked example is `gateway/plugins/router/cheapest-first/`, ported from `.claude/skills/port-router-to-rust/example/cheapest_first.py`. `testdata/pick-table.json` is generated by the Python (`example/gen_pick_table.py`), not written by hand, and `tests/e2e/test_strategy_cheapest_first.py` proves it from `Hello` to the member that serves a request.

## Changing a built-in

Built-ins go through the same `register!` declaration in `lumewarp-plugin-sdk`/`lumewarp-router-api` and keep native dispatch, without crossing into WebAssembly. Their descriptor is committed for gateway-less validation. After changing one, with the four plugin directories unset so only built-ins are listed:

    cd gateway && cargo run -p lumewarp-gateway -- plugins --json \
      > ../control-plane/src/lumewarp_control_plane/compiler/builtin_plugins.json

CI diffs the two and fails while they differ.
