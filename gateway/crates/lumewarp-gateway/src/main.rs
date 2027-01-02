mod a2a;
mod a2a_ids;
mod affinity;
mod anthropic;
mod auth;
mod balance;
mod budget;
mod catalog;
mod config_stream;
mod endpoint;
mod error;
mod gateway_id;
mod grants;
mod guardrail;
mod health;
mod mcp;
mod mcp_hash;
mod metrics;
#[cfg(test)]
mod model_types_tests;
mod multipart;
mod openapi;
mod probe;
mod proxy;
mod ratelimit;
mod request_body;
mod rewrite;
mod router;
mod runtime;
mod sealed;
mod server;
mod shared_limits;
mod snapshot;
mod targets;
mod telemetry;
mod transform;
mod upstream_auth;
mod usage;
mod usage_spool;

/// Per-thread allocation counter for allocation regression tests.
#[cfg(test)]
pub(crate) mod test_alloc {
    use std::{
        alloc::{GlobalAlloc, Layout, System},
        cell::Cell,
    };

    thread_local! {
        static COUNT: Cell<(usize, usize)> = const { Cell::new((0, 0)) };
    }

    struct Counting;

    fn bump(bytes: usize) {
        let _ = COUNT.try_with(|count| {
            let (n, total) = count.get();
            count.set((n + 1, total + bytes));
        });
    }

    unsafe impl GlobalAlloc for Counting {
        unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
            bump(layout.size());
            unsafe { System.alloc(layout) }
        }
        unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
            bump(layout.size());
            unsafe { System.alloc_zeroed(layout) }
        }
        unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
            bump(new_size);
            unsafe { System.realloc(ptr, layout, new_size) }
        }
        unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
            unsafe { System.dealloc(ptr, layout) }
        }
    }

    #[global_allocator]
    static GLOBAL: Counting = Counting;

    /// (allocations, requested bytes) made by this thread while running `f`.
    pub fn count<T>(f: impl FnOnce() -> T) -> ((usize, usize), T) {
        let before = COUNT.with(Cell::get);
        let value = f();
        let after = COUNT.with(Cell::get);
        ((after.0 - before.0, after.1 - before.1), value)
    }
}

use std::{path::PathBuf, sync::Arc, time::Duration};

use anyhow::Context;
use arc_swap::ArcSwapOption;
use clap::{Parser, Subcommand};
use lumewarp_config::{AuthMode, Config, LocalSettings};
use sha2::{Digest, Sha256};

#[derive(Parser)]
#[command(
    name = "lumewarp",
    version,
    about = "Lumewarp LLM gateway",
    subcommand_negates_reqs = true
)]
struct Args {
    #[command(subcommand)]
    command: Option<Command>,
    /// Standalone YAML config.
    #[arg(
        long,
        short,
        env = "LUMEWARP_CONFIG",
        conflicts_with_all = ["control_plane", "gateway_token_env", "state_dir", "zone", "local_config"],
        required_unless_present = "control_plane"
    )]
    config: Option<PathBuf>,
    /// Control-plane gRPC URL (http:// or https://); enables control-plane mode.
    #[arg(long, env = "LUMEWARP_CONTROL_PLANE", requires_all = ["gateway_token_env", "state_dir", "zone"])]
    control_plane: Option<String>,
    /// Name of the environment variable holding the gateway token.
    #[arg(long)]
    gateway_token_env: Option<String>,
    /// Directory for the last good snapshot (created 0700).
    #[arg(long)]
    state_dir: Option<PathBuf>,
    /// Control-plane zone this gateway serves.
    #[arg(long, env = "LUMEWARP_ZONE")]
    zone: Option<String>,
    /// YAML with only `server:` settings (listen, admin, timeouts).
    #[arg(long)]
    local_config: Option<PathBuf>,
    /// Redis URL (`redis://` or `rediss://`) for sharing rate-limit counters
    /// between gateways. Empty = per-gateway limits.
    #[arg(long, env = "LUMEWARP_SHARED_LIMITS_REDIS_URL", hide_env_values = true)]
    shared_limits_redis_url: Option<String>,
    /// Shared-limits sync interval in milliseconds (10-1000, default 100).
    #[arg(
        long,
        env = "LUMEWARP_SHARED_LIMITS_SYNC_MS",
        default_value_t = shared_limits::SYNC_MS_DEFAULT,
        value_parser = clap::value_parser!(u64).range(shared_limits::SYNC_MS_MIN..=shared_limits::SYNC_MS_MAX)
    )]
    shared_limits_sync_ms: u64,
    /// Redis key namespace for shared limits. Defaults to `--zone` in
    /// control-plane mode; required with a URL in standalone mode.
    #[arg(long, env = "LUMEWARP_SHARED_LIMITS_NAMESPACE")]
    shared_limits_namespace: Option<String>,
    /// Directory for the durable usage spool (created 0700). Default:
    /// <state-dir>/usage-spool in control-plane mode; standalone mode has no
    /// usage reporting and ignores it.
    #[arg(long, env = "LUMEWARP_USAGE_SPOOL_DIR")]
    usage_spool_dir: Option<PathBuf>,
    /// Maximum bytes the usage spool may hold before dropping the newest events
    /// (0 = unlimited).
    #[arg(
        long,
        env = "LUMEWARP_USAGE_SPOOL_MAX_BYTES",
        default_value_t = usage_spool::DEFAULT_MAX_BYTES
    )]
    usage_spool_max_bytes: u64,
    /// Fail admin `/healthz` with 503 `config_stream_stale` when the
    /// control-plane config stream has had no proof of liveness for longer than
    /// this duration in milliseconds (0 = off). Ignored in standalone mode.
    #[arg(
        long,
        env = "LUMEWARP_CONFIG_STREAM_LIVENESS_TIMEOUT_MS",
        default_value_t = 0
    )]
    config_stream_liveness_timeout_ms: u64,
}

#[derive(Subcommand)]
enum Command {
    /// List built-in and startup-loaded plugins.
    Plugins {
        /// Print the manifest as JSON.
        #[arg(long)]
        json: bool,
    },
    /// Print the gateway's OpenAPI document (JSON).
    Openapi,
}

fn list_strategies(json: bool) -> anyhow::Result<()> {
    let descriptors = lumewarp_plugin_host::global().descriptors();
    let manifest = descriptors.iter().map(|d| serde_json::json!({
        "kind": match d.kind { 1 => "router-strategy", 2 => "upstream-auth", 3 => "a2a-middleware", 4 => "llm-middleware", _ => "unknown" }, "name": d.name, "title": d.title, "description": d.description,
        "builtin": d.builtin, "params_schema_json": d.params_schema_json,
        "router": d.router.as_ref().map(|r| serde_json::json!({"uses_weight": r.uses_weight, "needs": r.needs, "member_schema_json": r.member_schema_json})),
        "wasm_sha256": d.wasm_sha256, "digest": d.digest,
    })).collect::<Vec<_>>();
    if json {
        println!("{}", serde_json::to_string_pretty(&manifest)?);
    } else {
        for d in descriptors {
            println!("{}\t{}\t{}", d.kind, d.name, d.title);
        }
    }
    Ok(())
}

/// Activates a compiled table that is about to serve: starts its health probes
/// and publishes the plugin sets [`router::RoutingTable::compile`] staged, so the
/// first request after a boot reuses the plugins configured at boot instead of
/// configuring them again (N1). Every boot path — the standalone YAML and the
/// cached snapshot — goes through here.
fn activated(
    table: Result<router::RoutingTable, snapshot::ApplyError>,
) -> Result<router::RoutingTable, snapshot::ApplyError> {
    let mut table = table?;
    table.activate();
    Ok(table)
}

/// Standalone mode: the YAML is the whole configuration.
fn standalone(
    path: &std::path::Path,
    shared_limits: bool,
) -> anyhow::Result<(LocalSettings, server::Snapshot, Arc<runtime::Runtime>)> {
    let yaml =
        std::fs::read_to_string(path).with_context(|| format!("loading {}", path.display()))?;
    let (settings, snapshot) = Config::parse(&yaml)?;
    let runtime = runtime::Runtime::from_env_shared_limits(shared_limits);
    let routing_table =
        router::RoutingTable::compile(&snapshot, AuthMode::standalone(&snapshot), &runtime)
            .context("compiling routing table snapshot")?;
    // Standalone mode fails fast: a pushed config degrades an entity with a
    // missing credential, but a YAML file is read once at boot, so a missing
    // credential is a startup error, not a half-working gateway.
    if let Some(warning) = routing_table.warnings().first() {
        anyhow::bail!(
            "compiling routing table snapshot: {}: {}",
            warning.name,
            warning.reason
        );
    }
    let routing_table = activated(Ok(routing_table)).context("compiling routing table snapshot")?;
    runtime
        .metrics
        .set_yaml_hash(&hex::encode(Sha256::digest(yaml.as_bytes()))[..12]);
    runtime.metrics.config_applied(routing_table.version);
    // Standalone has no zone and no control-plane assigned id.
    runtime.metrics.set_gateway_info("", "");
    runtime
        .observed
        .retain_servers(routing_table.targets.servers().map(|s| s.name.as_ref()));
    Ok((
        settings,
        Arc::new(ArcSwapOption::from_pointee(routing_table)),
        runtime,
    ))
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let args = Args::parse();
    // Before the plugin host: printing the document needs no plugin directory.
    if let Some(Command::Openapi) = args.command {
        println!("{}", serde_json::to_string_pretty(&openapi::document())?);
        return Ok(());
    }
    lumewarp_plugin_host::initialize()?;
    if let Some(Command::Plugins { json }) = args.command {
        return list_strategies(json);
    }
    // A malformed URL or a missing standalone namespace is a startup error; an
    // unreachable Redis is not (the task starts in fallback).
    let default_namespace = if args.control_plane.is_some() {
        args.zone.as_deref()
    } else {
        None
    };
    let shared_limits = shared_limits::Config::from_args(
        args.shared_limits_redis_url.as_deref(),
        args.shared_limits_sync_ms,
        args.shared_limits_namespace.as_deref(),
        default_namespace,
    )?;
    let telemetry = tokio::task::spawn_blocking(telemetry::init).await??;
    if args.config.is_some() {
        if let Some(dir) = &args.usage_spool_dir {
            tracing::warn!(
                dir = %dir.display(),
                "usage spool ignored: standalone mode has no usage reporting"
            );
        }
    }
    let mut stream = None;
    let mut reporter = None;
    let mut ledger = None;
    let (settings, snapshot, runtime) = match (&args.config, &args.control_plane) {
        (Some(path), _) => standalone(path, shared_limits.is_some())?,
        (None, Some(url)) => {
            let env_name = args
                .gateway_token_env
                .clone()
                .context("--gateway-token-env")?;
            let token = std::env::var(&env_name)
                .ok()
                .filter(|token| !token.is_empty())
                .with_context(|| format!("gateway token variable {env_name} is not set"))?;
            let zone = args.zone.clone().context("--zone")?;
            let state_dir = args.state_dir.clone().context("--state-dir")?;
            let identity = gateway_id::Identity::new();
            let settings = match &args.local_config {
                Some(path) => {
                    let yaml = std::fs::read_to_string(path)
                        .with_context(|| format!("loading {}", path.display()))?;
                    Config::from_yaml(&yaml)?.into_parts()?.0
                }
                None => Config::from_yaml("{}")?.into_parts()?.0,
            };

            let metrics = Arc::new(metrics::Metrics::with_shared_limits(
                shared_limits.is_some(),
            ));
            let spool_dir = args
                .usage_spool_dir
                .clone()
                .unwrap_or_else(|| state_dir.join("usage-spool"));
            let undelivered = budget::Undelivered::new();
            let (sink, handle) = usage::spawn_reporter_with_spool(
                usage::ReporterConfig {
                    endpoint: url.clone(),
                    token: token.clone(),
                    zone: zone.clone(),
                    identity: identity.clone(),
                    capacity: usage::ReporterConfig::DEFAULT_CAPACITY,
                    batch_max: usage::ReporterConfig::DEFAULT_BATCH_MAX,
                    flush_interval: usage::ReporterConfig::DEFAULT_FLUSH_INTERVAL,
                },
                usage_spool::SpoolConfig::new(spool_dir, args.usage_spool_max_bytes),
                metrics.clone(),
                undelivered.clone(),
            )
            .await
            .context("opening the usage spool")?;
            reporter = Some(handle);
            // Zone known now; the id arrives in the stream's Welcome.
            metrics.set_gateway_info(&zone, "");
            let runtime = runtime::Runtime::with_usage_and_env(
                metrics,
                sink,
                runtime::EnvOptions::from_env(),
            );
            runtime.liveness.set_timeout(Duration::from_millis(
                args.config_stream_liveness_timeout_ms,
            ));
            // Before the cached snapshot is compiled, so its budget scopes find
            // the spend a previous process recorded.
            let path = state_dir.join("budget-ledger");
            runtime.budget.load(&path);
            runtime.budget.track_delivery(undelivered);
            ledger = Some((budget::spawn_ledger(runtime.clone(), path.clone()), path));

            // Serve a valid cached snapshot immediately; otherwise stay
            // not-ready (never an open routing table) until the first full arrives.
            let mut current = lumewarp_proto::config::v1::Snapshot {
                zone: zone.clone(),
                ..Default::default()
            };
            let slot = Arc::new(ArcSwapOption::empty());
            let mut digest = Vec::new();
            let mut has_base = false;
            match snapshot::load_with_digest(&state_dir, &zone) {
                Ok(Some((cached, cached_digest))) => {
                    match activated(config_stream::compile(&cached, &runtime)) {
                        Ok(routing_table) => {
                            tracing::info!(
                                version = cached.version,
                                "booting from cached snapshot"
                            );
                            runtime.metrics.config_applied(cached.version);
                            slot.store(Some(Arc::new(routing_table)));
                            current = cached;
                            digest = cached_digest;
                            has_base = true;
                        }
                        Err(err) => tracing::error!(%err, "cached snapshot rejected; not ready"),
                    }
                }
                Ok(None) => tracing::info!("no cached snapshot; not ready until the first full"),
                Err(err) => tracing::error!(%err, "cached snapshot unusable; not ready"),
            }
            stream = Some(config_stream::spawn(
                config_stream::StreamConfig {
                    url: url.clone(),
                    token,
                    zone,
                    state_dir,
                    identity,
                    shared_limits_namespace: shared_limits
                        .as_ref()
                        .map(|config| config.namespace.clone()),
                },
                current,
                digest,
                has_base,
                slot.clone(),
                runtime.clone(),
            )?);
            (settings, slot, runtime)
        }
        (None, None) => unreachable!("clap requires --config or --control-plane"),
    };
    let shared_sync = match &shared_limits {
        Some(config) => Some(shared_limits::spawn(runtime.clone(), config.clone())?),
        None => None,
    };
    // Same Redis and namespace, never the request path: overrides move between
    // replicas once per shared-limits tick.
    let affinity_sync = match &shared_limits {
        Some(config) => Some(affinity::spawn(
            runtime.clone(),
            &config.redis_url,
            &config.namespace,
            config.sync_interval,
        )?),
        None => None,
    };
    let server_runtime = runtime.clone();
    let result = server::serve(&settings, snapshot, runtime, telemetry.is_some()).await;
    if let Some(task) = shared_sync {
        task.abort();
    }
    if let Some(task) = affinity_sync {
        task.abort();
    }
    if let Some(stream) = stream {
        stream.abort();
    }
    if let Some((task, path)) = ledger {
        task.abort();
        if let Err(err) = budget::tick_and_persist(&server_runtime, &path).await {
            tracing::warn!(%err, "final budget ledger write failed");
        }
    }
    if let Some(reporter) = reporter {
        reporter.shutdown(Duration::from_secs(5)).await;
    }
    if let Some(provider) = telemetry {
        match tokio::task::spawn_blocking(move || provider.shutdown()).await {
            Ok(Ok(())) => {}
            Ok(Err(err)) => tracing::warn!(%err, "OTLP exporter shutdown failed"),
            Err(err) => tracing::warn!(%err, "OTLP exporter shutdown task failed"),
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Standalone mode is the YAML only. `--config` conflicts with every
    /// control-plane flag, so a standalone process can never be handed a URL,
    /// token variable, state directory or zone; the standalone branch above
    /// therefore has nothing with which to build a config-stream or usage gRPC
    /// channel.
    #[test]
    fn standalone_cannot_reach_a_control_plane() {
        let args = Args::try_parse_from(["lumewarp", "--config", "gateway.yaml"]).unwrap();
        assert!(args.control_plane.is_none());
        assert!(args.gateway_token_env.is_none());
        assert!(args.state_dir.is_none());
        assert!(args.zone.is_none());

        let combined = Args::try_parse_from([
            "lumewarp",
            "--config",
            "gateway.yaml",
            "--control-plane",
            "http://127.0.0.1:1",
            "--gateway-token-env",
            "LUMEWARP_TEST_TOKEN",
            "--state-dir",
            "/tmp/lumewarp-test-state",
            "--zone",
            "zone-a",
        ]);
        assert!(
            combined.is_err(),
            "standalone must not accept a control-plane URL"
        );
    }

    /// The standalone boot path has neither a config-stream task nor a usage
    /// reporter: the snapshot is active immediately and the runtime's sink is
    /// the disabled one.
    #[test]
    fn standalone_builds_no_control_plane_clients() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("gateway.yaml");
        std::fs::write(&path, "{}").unwrap();
        let (_, snapshot, runtime) = standalone(&path, false).unwrap();
        assert!(
            snapshot.load_full().is_some(),
            "the YAML snapshot is active without a stream"
        );
        assert!(!runtime.usage.enabled(), "no usage reporter is built");
    }

    /// A pushed config degrades an entity with a missing credential, but the
    /// standalone YAML fails fast at load.
    #[test]
    fn standalone_still_fails_fast_on_a_missing_credential() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("gateway.yaml");
        std::fs::write(
            &path,
            "upstreams:\n  - {name: u, kind: vllm, base_url: 'http://localhost:8000/v1', api_key_env: LUMEWARP_YAML_NO_SUCH_VAR_1F2E}\nmodels:\n  - {type: llm, name: d, upstream: u, upstream_model: m}\nrouters:\n  - {name: r, members: [{model: d}]}\n",
        )
        .unwrap();
        let error = format!("{:#}", standalone(&path, false).err().expect("must fail"));
        assert!(error.contains("upstream:u"), "{error}");
        assert!(error.contains("LUMEWARP_YAML_NO_SUCH_VAR_1F2E"), "{error}");
    }
}
