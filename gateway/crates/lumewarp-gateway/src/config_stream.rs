//! Control-plane config stream client (`docs/config-protocol.md`). One
//! background task owns the session loop and applies updates strictly one at
//! a time: apply -> validate -> compile -> persist -> swap -> ACK. Nothing here
//! runs on the request path; the only shared state is the `ArcSwapOption`.

use std::{
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use lumewarp_config::AuthMode;
use lumewarp_proto::config::v1::{
    config_service_client::ConfigServiceClient, config_update::Update, gateway_message::Msg, Ack,
    CatalogReport, ConfigUpdate, GatewayMessage, HealthReport, Hello, Nack, NackCode,
    PluginDescriptor, ProbeRequest, SharedLimits, Snapshot, TargetHealth,
};
use tokio::{sync::mpsc, task::JoinHandle};
use tokio_stream::wrappers::ReceiverStream;
use tonic::{
    metadata::MetadataValue,
    transport::{ClientTlsConfig, Endpoint},
    Request,
};

use crate::{
    catalog, gateway_id,
    router::RoutingTable,
    runtime::Runtime,
    server,
    snapshot::{self, ApplyError},
};

const MAX_MESSAGE_BYTES: usize = snapshot::MAX_SNAPSHOT_BYTES;
const BACKOFF_MIN: Duration = Duration::from_millis(500);
const BACKOFF_MAX: Duration = Duration::from_secs(30);
/// Upper bound from connect through the first `Welcome` message.
const ESTABLISH_TIMEOUT: Duration = Duration::from_secs(30);
/// Probe state changes are coalesced into at most one report per interval.
const HEALTH_REPORT_INTERVAL: Duration = Duration::from_secs(1);
/// Catalog observations are coalesced the same way; the registry already drops
/// repeats within its own 10-minute window, so this only avoids one message per
/// observed tool while `tools/list` answers.
const CATALOG_REPORT_INTERVAL: Duration = Duration::from_secs(1);

/// Monotonic liveness tracker for the opt-in admin `/healthz` check. Never
/// touched on the request path: written by the config-stream task and read by
/// admin `/healthz`.
pub struct Liveness {
    inner: Mutex<LivenessState>,
}

struct LivenessState {
    timeout: Duration,
    last_proof: Instant,
    /// True while a stream whose `Welcome.heartbeat_interval_ms == 0` is open:
    /// an established interval-0 session counts as proof until it ends.
    established_without_heartbeat: bool,
    /// Ensures one warning is logged per stale period rather than per probe.
    stale_logged: bool,
}

impl Liveness {
    pub fn new(timeout: Duration) -> Self {
        Self {
            inner: Mutex::new(LivenessState {
                timeout,
                last_proof: Instant::now(),
                established_without_heartbeat: false,
                stale_logged: false,
            }),
        }
    }

    pub fn set_timeout(&self, timeout: Duration) {
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        state.timeout = timeout;
    }

    /// Welcome with `heartbeat_interval_ms > 0`: proves liveness now and
    /// switches back to message-driven proof.
    pub fn on_heartbeat_established(&self) {
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        state.last_proof = Instant::now();
        state.established_without_heartbeat = false;
        state.stale_logged = false;
    }

    /// Welcome with `heartbeat_interval_ms == 0`: the established session
    /// counts as proof until it ends.
    pub fn on_interval_zero_established(&self) {
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        state.last_proof = Instant::now();
        state.established_without_heartbeat = true;
        state.stale_logged = false;
    }

    /// Any control-plane message on the stream proves liveness.
    pub fn on_message(&self) {
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        state.last_proof = Instant::now();
        state.stale_logged = false;
    }

    /// Called when an established session ends. If it was an interval-0
    /// session, the silence clock starts now; otherwise the clock keeps
    /// running from the last control-plane message.
    pub fn on_session_ended(&self) {
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if state.established_without_heartbeat {
            state.established_without_heartbeat = false;
            state.last_proof = Instant::now();
        }
    }

    /// True when the timeout is enabled (> 0) and no proof of a live stream
    /// has been observed within it. Logs one warning per stale period.
    pub fn is_stale(&self) -> bool {
        let mut state = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if state.timeout.is_zero() || state.established_without_heartbeat {
            return false;
        }
        let elapsed = state.last_proof.elapsed();
        if elapsed > state.timeout {
            if !state.stale_logged {
                state.stale_logged = true;
                tracing::warn!(
                    elapsed_ms = elapsed.as_millis() as u64,
                    timeout_ms = state.timeout.as_millis() as u64,
                    "config stream liveness timeout exceeded; admin /healthz will return 503"
                );
            }
            true
        } else {
            false
        }
    }
}

struct SessionLivenessGuard(Arc<Runtime>);

impl Drop for SessionLivenessGuard {
    fn drop(&mut self) {
        self.0.liveness.on_session_ended();
    }
}

#[derive(Debug)]
enum SendFailure {
    Closed(Box<GatewayMessage>),
    Watchdog(Box<GatewayMessage>),
}

/// Reserves outbound channel capacity and sends `message`, bounded by
/// `watchdog_deadline` when set. Uses `reserve()` so `message` is returned
/// intact on failure (preserving lossless catalog restoration).
async fn send_bounded(
    tx: &mpsc::Sender<GatewayMessage>,
    message: GatewayMessage,
    watchdog_deadline: Option<tokio::time::Instant>,
) -> Result<(), SendFailure> {
    let permit = match watchdog_deadline {
        Some(deadline) => match tokio::time::timeout_at(deadline, tx.reserve()).await {
            Ok(Ok(permit)) => permit,
            Ok(Err(_)) => return Err(SendFailure::Closed(Box::new(message))),
            Err(_) => return Err(SendFailure::Watchdog(Box::new(message))),
        },
        None => match tx.reserve().await {
            Ok(permit) => permit,
            Err(_) => return Err(SendFailure::Closed(Box::new(message))),
        },
    };
    permit.send(message);
    Ok(())
}

pub struct StreamConfig {
    pub url: String,
    /// Read from the environment by the caller; never persisted or logged.
    pub token: String,
    pub zone: String,
    pub state_dir: PathBuf,
    /// Shared with the usage reporter: the id the control plane assigns in
    /// `Welcome`.
    pub identity: gateway_id::Identity,
    /// `Some` when this gateway shares its limiter through Redis; reported in
    /// `Hello.shared_limits` for the Gateways page.
    pub shared_limits_namespace: Option<String>,
}

/// The immutable startup plugin set as Hello reports it.
fn plugin_descriptors() -> Vec<PluginDescriptor> {
    lumewarp_plugin_host::global().descriptors()
}

/// Compiles a snapshot loaded from disk for immediate serving.
pub fn compile(snapshot: &Snapshot, runtime: &Arc<Runtime>) -> Result<RoutingTable, ApplyError> {
    RoutingTable::compile(snapshot, AuthMode::RequireKey, runtime)
}

/// Starts the stream task. `current` is the snapshot already active in
/// `slot` (an empty one carrying only the zone when cold-booting).
/// `has_base` says whether `current` is a real, complete snapshot (loaded
/// cache); without one every delta is refused until a full has been applied.
pub fn spawn(
    config: StreamConfig,
    current: Snapshot,
    digest: Vec<u8>,
    has_base: bool,
    slot: server::Snapshot,
    runtime: Arc<Runtime>,
) -> anyhow::Result<JoinHandle<()>> {
    spawn_with_establish_timeout(
        config,
        current,
        digest,
        has_base,
        slot,
        runtime,
        ESTABLISH_TIMEOUT,
    )
}

fn spawn_with_establish_timeout(
    config: StreamConfig,
    current: Snapshot,
    digest: Vec<u8>,
    has_base: bool,
    slot: server::Snapshot,
    runtime: Arc<Runtime>,
    establish_timeout: Duration,
) -> anyhow::Result<JoinHandle<()>> {
    let mut endpoint = Endpoint::from_shared(config.url.clone())?
        .connect_timeout(Duration::from_secs(10))
        .tcp_nodelay(true)
        .http2_keep_alive_interval(Duration::from_secs(30))
        .keep_alive_timeout(Duration::from_secs(10))
        .keep_alive_while_idle(true);
    if config.url.starts_with("https://") {
        endpoint = endpoint.tls_config(ClientTlsConfig::new().with_webpki_roots())?;
    }
    let bearer: MetadataValue<_> = format!("Bearer {}", config.token)
        .parse()
        .map_err(|_| anyhow::anyhow!("gateway token is not a valid header value"))?;
    let mut bearer = bearer;
    bearer.set_sensitive(true);
    let zone_header: MetadataValue<tonic::metadata::Ascii> = config
        .zone
        .as_str()
        .try_into()
        .map_err(|_| anyhow::anyhow!("zone is not a valid header value"))?;
    tracing::info!(hostname = %gateway_id::hostname(), zone = %config.zone, "gateway process");
    let client = Client {
        endpoint,
        bearer,
        zone_header,
        config,
        current: Arc::new(current),
        digest,
        has_base,
        slot,
        runtime,
        plugins: plugin_descriptors(),
        establish_timeout,
    };
    Ok(tokio::spawn(client.run()))
}

struct Client {
    endpoint: Endpoint,
    bearer: MetadataValue<tonic::metadata::Ascii>,
    /// Sent as `x-lumewarp-zone` on every stream.
    zone_header: MetadataValue<tonic::metadata::Ascii>,
    config: StreamConfig,
    /// The snapshot that is active and durable; base of the next update.
    current: Arc<Snapshot>,
    /// Opaque control-plane digest of `current`; echoed in Hello.
    digest: Vec<u8>,
    /// A valid complete base exists: a loaded cache or an applied full. Never
    /// inferred from version numbers (the empty cold-boot base has version 0).
    has_base: bool,
    slot: server::Snapshot,
    runtime: Arc<Runtime>,
    /// Sent in every Hello; fixed at startup.
    plugins: Vec<PluginDescriptor>,
    /// Total deadline from connect through the first `Welcome`.
    establish_timeout: Duration,
}

/// Exponential backoff with full jitter.
fn backoff(attempt: u32) -> Duration {
    let ceiling = BACKOFF_MIN
        .saturating_mul(1u32.checked_shl(attempt).unwrap_or(u32::MAX))
        .min(BACKOFF_MAX);
    Duration::from_secs_f64(fastrand::f64() * ceiling.as_secs_f64())
}

impl Client {
    async fn run(mut self) {
        let mut attempt = 0u32;
        loop {
            let started = Instant::now();
            match self.session().await {
                Ok(received) if received => attempt = 0,
                Ok(_) => {}
                Err(err) => tracing::warn!(error = %err, "config stream ended"),
            }
            self.runtime.metrics.config_stream_connected(false);
            // A session that stayed up was healthy; start from the minimum.
            if started.elapsed() > BACKOFF_MAX {
                attempt = 0;
            }
            let delay = backoff(attempt);
            attempt = attempt.saturating_add(1);
            tokio::time::sleep(delay).await;
        }
    }

    /// Returns whether at least one update (including `Welcome`) was received.
    async fn session(&mut self) -> anyhow::Result<bool> {
        let have = self.current.version;
        // Everything from connect through the first `Welcome` is bounded by
        // `self.establish_timeout` in total; `config_stream_connected` stays 0
        // until `Welcome` arrives.
        let (tx, mut inbound, welcome) = tokio::time::timeout(self.establish_timeout, async {
            let channel = self.endpoint.connect().await?;
            let mut client = ConfigServiceClient::new(channel)
                .max_decoding_message_size(MAX_MESSAGE_BYTES)
                .max_encoding_message_size(MAX_MESSAGE_BYTES);
            let (tx, rx) = mpsc::channel::<GatewayMessage>(4);
            // What the table already serving (an on-disk one at boot) reports.
            let (warnings, visible_env) = self
                .slot
                .load_full()
                .map(|table| (table.warnings().to_vec(), table.visible_env().to_vec()))
                .unwrap_or_default();
            tx.send(GatewayMessage {
                msg: Some(Msg::Hello(Hello {
                    have_version: have,
                    gateway_version: env!("CARGO_PKG_VERSION").into(),
                    supported_capabilities: snapshot::supported_capabilities(),
                    have_digest: if have > 0 {
                        self.digest.clone()
                    } else {
                        Vec::new()
                    },
                    zone: self.config.zone.clone(),
                    plugins: self.plugins.clone(),
                    plugin_abi: lumewarp_plugin_host::ABI,
                    hostname: gateway_id::hostname(),
                    shared_limits: Some(SharedLimits {
                        enabled: self.config.shared_limits_namespace.is_some(),
                        namespace: self
                            .config
                            .shared_limits_namespace
                            .clone()
                            .unwrap_or_default(),
                    }),
                    warnings,
                    visible_env,
                })),
            })
            .await?;
            let mut request = Request::new(ReceiverStream::new(rx));
            request
                .metadata_mut()
                .insert("authorization", self.bearer.clone());
            request
                .metadata_mut()
                .insert("x-lumewarp-zone", self.zone_header.clone());
            let mut inbound = client.stream(request).await?.into_inner();
            let welcome = match inbound.message().await? {
                Some(ConfigUpdate {
                    update: Some(Update::Welcome(welcome)),
                    ..
                }) => welcome,
                Some(_) => anyhow::bail!("expected Welcome as first config stream message"),
                None => anyhow::bail!("config stream closed before Welcome"),
            };
            Ok::<_, anyhow::Error>((tx, inbound, welcome))
        })
        .await
        .map_err(|_| {
            anyhow::anyhow!(
                "config stream did not receive Welcome within {}ms",
                self.establish_timeout.as_millis()
            )
        })??;

        let mut watchdog_timeout = self.apply_welcome(&welcome);
        self.runtime.metrics.config_stream_connected(true);
        let _liveness_guard = SessionLivenessGuard(self.runtime.clone());
        tracing::info!(have_version = have, "config stream connected");

        let mut watchdog_deadline = watchdog_timeout.map(|d| tokio::time::Instant::now() + d);
        // Report once right away: the state may come from the on-disk snapshot.
        let mut report_at = Some(tokio::time::Instant::now());
        // Catalog observations wake the loop like probe changes do; a report is
        // only sent when something was queued (`drain_report` is lossless).
        let mut catalog_at: Option<tokio::time::Instant> = None;
        loop {
            let watchdog_due = async {
                match watchdog_deadline {
                    Some(at) => tokio::time::sleep_until(at).await,
                    None => std::future::pending().await,
                }
            };
            let report_due = async {
                match report_at {
                    Some(at) => tokio::time::sleep_until(at).await,
                    None => std::future::pending().await,
                }
            };
            let catalog_due = async {
                match catalog_at {
                    Some(at) => tokio::time::sleep_until(at).await,
                    None => std::future::pending().await,
                }
            };
            tokio::select! {
                // Poll `inbound.message()` before `watchdog_due` so a queued
                // control-plane message always wins over a simultaneously due
                // watchdog timer (e.g. after a slow snapshot apply).
                biased;

                update = inbound.message() => {
                    let Some(update) = update? else { break };
                    if let Some(Update::Welcome(welcome)) = &update.update {
                        watchdog_timeout = self.apply_welcome(welcome);
                        watchdog_deadline =
                            watchdog_timeout.map(|d| tokio::time::Instant::now() + d);
                        continue;
                    }
                    if watchdog_timeout.is_some() {
                        self.runtime.metrics.record_config_stream_last_message();
                    }
                    self.runtime.liveness.on_message();
                    watchdog_deadline = watchdog_timeout.map(|d| tokio::time::Instant::now() + d);
                    // A probe is not a config version: answer it with
                    // ProbeResult on the same stream, never ACK/NACK.
                    if let Some(Update::Probe(request)) = &update.update {
                        self.spawn_probe(request.clone(), tx.clone());
                        continue;
                    }
                    // Heartbeat is not a config version; never ACK/NACKed.
                    if matches!(&update.update, Some(Update::Heartbeat(_))) {
                        continue;
                    }
                    // Run `handle` to completion without cancelling mid-apply;
                    // reset the watchdog afterwards so apply time never counts
                    // as silence.
                    let reply = self.handle(update).await;
                    watchdog_deadline = watchdog_timeout.map(|d| tokio::time::Instant::now() + d);
                    let acked = matches!(reply.msg, Some(Msg::Ack(_)));
                    match send_bounded(&tx, reply, watchdog_deadline).await {
                        Ok(()) => {}
                        Err(SendFailure::Closed(_)) => break,
                        Err(SendFailure::Watchdog(_)) => {
                            tracing::warn!(
                                timeout_ms = watchdog_timeout.unwrap_or_default().as_millis() as u64,
                                "config stream watchdog expired while sending reply; reconnecting"
                            );
                            anyhow::bail!("config stream watchdog expired");
                        }
                    }
                    if acked {
                        report_at.get_or_insert_with(tokio::time::Instant::now);
                        // An apply can change what is reportable only through
                        // the proxies, but a fresh ACK is a natural flush point.
                        if catalog_at.is_none() && self.runtime.catalog.pending() > 0 {
                            catalog_at = Some(tokio::time::Instant::now());
                        }
                    }
                }
                () = watchdog_due => {
                    tracing::warn!(
                        timeout_ms = watchdog_timeout.unwrap_or_default().as_millis() as u64,
                        "config stream watchdog expired; reconnecting"
                    );
                    anyhow::bail!("config stream watchdog expired");
                }
                () = self.runtime.health.changed(), if report_at.is_none() => {
                    report_at = Some(tokio::time::Instant::now() + HEALTH_REPORT_INTERVAL);
                }
                () = self.runtime.catalog.changed(), if catalog_at.is_none() => {
                    catalog_at = Some(tokio::time::Instant::now() + CATALOG_REPORT_INTERVAL);
                }
                () = report_due => {
                    report_at = None;
                    match send_bounded(&tx, self.health_report(), watchdog_deadline).await {
                        Ok(()) => {}
                        Err(SendFailure::Closed(_)) => break,
                        Err(SendFailure::Watchdog(_)) => {
                            tracing::warn!(
                                timeout_ms = watchdog_timeout.unwrap_or_default().as_millis() as u64,
                                "config stream watchdog expired while sending health report; reconnecting"
                            );
                            anyhow::bail!("config stream watchdog expired");
                        }
                    }
                }
                () = catalog_due => {
                    catalog_at = None;
                    if let Some(report) = self.catalog_report() {
                        let message = GatewayMessage {
                            msg: Some(Msg::Catalog(report)),
                        };
                        match send_bounded(&tx, message, watchdog_deadline).await {
                            Ok(()) => {}
                            Err(SendFailure::Closed(msg)) => {
                                // The message never left this gateway: put what it
                                // carried back so the next session reports it
                                // (M5). The queue is bounded, so this cannot grow
                                // without limit.
                                if let Some(Msg::Catalog(report)) = msg.msg {
                                    self.runtime.catalog.restore(report);
                                }
                                break;
                            }
                            Err(SendFailure::Watchdog(msg)) => {
                                if let Some(Msg::Catalog(report)) = msg.msg {
                                    self.runtime.catalog.restore(report);
                                }
                                tracing::warn!(
                                    timeout_ms = watchdog_timeout.unwrap_or_default().as_millis() as u64,
                                    "config stream watchdog expired while sending catalog report; reconnecting"
                                );
                                anyhow::bail!("config stream watchdog expired");
                            }
                        }
                        // A batch may have been size- or count-limited; drain
                        // the rest right away instead of waiting a second.
                        if self.runtime.catalog.pending() > 0 && catalog_at.is_none() {
                            catalog_at = Some(tokio::time::Instant::now());
                        }
                    }
                }
            }
        }
        Ok(true)
    }

    fn apply_welcome(&self, welcome: &lumewarp_proto::config::v1::Welcome) -> Option<Duration> {
        tracing::info!(
            gateway_id = %welcome.gateway_id,
            heartbeat_interval_ms = welcome.heartbeat_interval_ms,
            "gateway id assigned"
        );
        self.config.identity.assign(welcome.gateway_id.clone());
        self.runtime
            .metrics
            .set_gateway_info(&self.config.zone, &welcome.gateway_id);
        if welcome.heartbeat_interval_ms > 0 {
            let interval = Duration::from_millis(u64::from(welcome.heartbeat_interval_ms));
            self.runtime.metrics.record_config_stream_last_message();
            self.runtime.liveness.on_heartbeat_established();
            Some(interval.saturating_mul(3))
        } else {
            self.runtime.metrics.clear_config_stream_last_message();
            self.runtime.liveness.on_interval_zero_established();
            None
        }
    }

    /// Runs one probe against the snapshot active when the request arrived,
    /// off the config loop, and queues its answer. A closed or full stream
    /// drops the answer; the control plane then times the probe out.
    fn spawn_probe(&self, request: ProbeRequest, tx: mpsc::Sender<GatewayMessage>) {
        let snapshot = self.current.clone();
        let runtime = self.runtime.clone();
        tokio::spawn(async move {
            // The control plane waits at most PROBE_DEADLINE; the whole probe,
            // the auth plugin call included, is bounded by it so a slow plugin
            // or a long upstream timeout never leaves a task running unseen.
            let result = match tokio::time::timeout(
                crate::probe::PROBE_DEADLINE,
                crate::probe::run_probe(&snapshot, &runtime, &request),
            )
            .await
            {
                Ok(result) => result,
                Err(_) => crate::probe::timed_out(&request),
            };
            let _ = tx
                .send(GatewayMessage {
                    msg: Some(Msg::ProbeResult(result)),
                })
                .await;
        });
    }

    fn health_report(&self) -> GatewayMessage {
        let (upstreams, models) = self.runtime.health.probed();
        let wire = |probed: Vec<(String, bool)>| {
            probed
                .into_iter()
                .map(|(name, healthy)| TargetHealth { name, healthy })
                .collect()
        };
        GatewayMessage {
            msg: Some(Msg::Health(HealthReport {
                upstreams: wire(upstreams),
                models: wire(models),
            })),
        }
    }

    /// The next queued catalog batch, or `None` when there is nothing to
    /// report. Unlike `HealthReport`, a `CatalogReport` adds to what was
    /// reported before (`config_service.proto`, "Each report adds to what was
    /// reported before"), so only non-empty reports are sent. The batch is
    /// bounded (`MAX_REPORT_ITEMS`, `MAX_REPORT_BYTES`); anything that did not
    /// fit stays queued and is sent next (M5).
    fn catalog_report(&self) -> Option<CatalogReport> {
        let report = self
            .runtime
            .catalog
            .drain_report(catalog::MAX_REPORT_ITEMS, catalog::MAX_REPORT_BYTES);
        (!report.definitions.is_empty() || !report.cards.is_empty()).then_some(report)
    }

    /// Applies one update and returns the ACK or NACK to send.
    async fn handle(&mut self, update: ConfigUpdate) -> GatewayMessage {
        let version = match &update.update {
            Some(Update::Full(full)) => full.version,
            Some(Update::Delta(delta)) => delta.version,
            // Intercepted by the session loop; never applied, never ACK/NACKed.
            Some(Update::Probe(_)) | Some(Update::Welcome(_)) | Some(Update::Heartbeat(_)) => 0,
            None => 0,
        };
        let target_digest = update.target_digest.clone();
        let refuse_delta = !self.has_base && matches!(update.update, Some(Update::Delta(_)));
        let base = self.current.clone();
        let runtime = self.runtime.clone();
        let dir = self.config.state_dir.clone();
        let applied = tokio::task::spawn_blocking(move || {
            if refuse_delta {
                return Err(ApplyError {
                    code: NackCode::BaseMismatch,
                    reason: "delta received but no complete base snapshot is held".into(),
                });
            }
            apply_update(&base, update, &target_digest, &dir, &runtime)
                .map(|(s, r)| (s, r, target_digest))
        })
        .await
        .unwrap_or_else(|_| Err(ApplyError::invalid("apply task failed")));
        match applied {
            Ok((next, mut routing_table, digest)) => {
                routing_table.activate();
                // L1: observations of a server this snapshot no longer
                // configures are dropped with it.
                self.runtime
                    .observed
                    .retain_servers(routing_table.targets.servers().map(|s| s.name.as_ref()));
                let warnings = routing_table.warnings().to_vec();
                let visible_env = routing_table.visible_env().to_vec();
                for warning in &warnings {
                    tracing::warn!(
                        version = next.version,
                        kind = %warning.kind,
                        name = %warning.name,
                        reason = %warning.reason,
                        "config applied with a warning"
                    );
                }
                self.slot.store(Some(Arc::new(routing_table)));
                self.runtime.metrics.config_applied(next.version);
                tracing::info!(version = next.version, "config applied");
                self.current = Arc::new(next);
                self.digest = digest;
                self.has_base = true;
                GatewayMessage {
                    msg: Some(Msg::Ack(Ack {
                        version,
                        warnings,
                        visible_env,
                    })),
                }
            }
            Err(err) => {
                self.runtime.metrics.config_apply_failed(err.code);
                tracing::warn!(version, code = ?err.code, reason = %err.reason, "config update rejected");
                GatewayMessage {
                    msg: Some(Msg::Nack(Nack {
                        version,
                        reason: err.reason,
                        have_version: self.current.version,
                        code: err.code as i32,
                    })),
                }
            }
        }
    }
}

/// Blocking: apply on a private copy, validate and compile, then persist.
/// The caller swaps only on `Ok`.
fn apply_update(
    base: &Snapshot,
    update: ConfigUpdate,
    digest: &[u8],
    dir: &std::path::Path,
    runtime: &Arc<Runtime>,
) -> Result<(Snapshot, RoutingTable), ApplyError> {
    let next = snapshot::apply(base, update)?;
    let routing_table = compile(&next, runtime)?;
    snapshot::store_with_digest(dir, &next, digest).map_err(|err| ApplyError {
        code: NackCode::PersistFailed,
        reason: format!("persisting snapshot failed: {:?}", err.kind()),
    })?;
    Ok((next, routing_table))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn backoff_stays_within_bounds() {
        for attempt in 0..70 {
            assert!(backoff(attempt) <= BACKOFF_MAX);
        }
        assert!(backoff(0) <= BACKOFF_MIN);
    }

    /// The session loop against an in-process `ConfigService`: a queued
    /// observation becomes one `CatalogReport` on the stream, and nothing is
    /// reported while the registry is empty.
    mod catalog {
        use super::super::*;
        use lumewarp_proto::config::v1::{config_update::Update, gateway_message::Msg, Welcome};
        use std::{
            convert::Infallible,
            net::SocketAddr,
            pin::Pin,
            task::{Context, Poll},
        };
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            sync::mpsc,
        };
        use tokio_stream::{wrappers::TcpListenerStream, Stream};
        use tonic::{
            codegen::{http, BoxFuture, Service},
            server::NamedService,
            Request, Response, Status, Streaming,
        };

        /// The id this fake control plane assigns to every stream.
        const WELCOME_ID: &str = "fake-host-0123abcd";

        struct Conn {
            authorization: Option<String>,
            zone: Option<String>,
            inbound: mpsc::UnboundedReceiver<GatewayMessage>,
            outbound: mpsc::UnboundedSender<Result<ConfigUpdate, Status>>,
        }

        impl Conn {
            fn send(&self, update: ConfigUpdate) {
                self.outbound
                    .send(Ok(update))
                    .expect("gateway stream closed");
            }

            /// The next Hello/ACK/NACK/Catalog; health reports are skipped.
            async fn recv(&mut self) -> Msg {
                loop {
                    let message = tokio::time::timeout(Duration::from_secs(5), self.inbound.recv())
                        .await
                        .expect("gateway sent nothing")
                        .expect("gateway closed the stream");
                    match message.msg {
                        Some(Msg::Health(_)) => continue,
                        Some(msg) => return msg,
                        None => continue,
                    }
                }
            }
        }

        type Conns = mpsc::UnboundedSender<Conn>;

        #[derive(Clone)]
        struct Svc(Conns);

        impl NamedService for Svc {
            const NAME: &'static str = "lumewarp.config.v1.ConfigService";
        }

        struct Updates(mpsc::UnboundedReceiver<Result<ConfigUpdate, Status>>);
        impl Stream for Updates {
            type Item = Result<ConfigUpdate, Status>;
            fn poll_next(
                mut self: Pin<&mut Self>,
                cx: &mut Context<'_>,
            ) -> Poll<Option<Self::Item>> {
                self.0.poll_recv(cx)
            }
        }

        struct StreamImpl(Conns);
        impl tonic::server::StreamingService<GatewayMessage> for StreamImpl {
            type Response = ConfigUpdate;
            type ResponseStream = Updates;
            type Future = BoxFuture<Response<Updates>, Status>;

            fn call(&mut self, request: Request<Streaming<GatewayMessage>>) -> Self::Future {
                let conns = self.0.clone();
                Box::pin(async move {
                    let authorization = request
                        .metadata()
                        .get("authorization")
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_owned);
                    let zone = request
                        .metadata()
                        .get("x-lumewarp-zone")
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_owned);
                    let mut incoming = request.into_inner();
                    let (in_tx, in_rx) = mpsc::unbounded_channel();
                    let (out_tx, out_rx) = mpsc::unbounded_channel();
                    // Welcome is the first message of every stream.
                    let _ = out_tx.send(Ok(ConfigUpdate {
                        update: Some(Update::Welcome(Welcome {
                            gateway_id: WELCOME_ID.into(),
                            heartbeat_interval_ms: 0,
                        })),
                        target_digest: Vec::new(),
                    }));
                    tokio::spawn(async move {
                        while let Ok(Some(message)) = incoming.message().await {
                            if in_tx.send(message).is_err() {
                                break;
                            }
                        }
                    });
                    let _ = conns.send(Conn {
                        authorization,
                        zone,
                        inbound: in_rx,
                        outbound: out_tx,
                    });
                    Ok(Response::new(Updates(out_rx)))
                })
            }
        }

        impl Service<http::Request<tonic::body::Body>> for Svc {
            type Response = http::Response<tonic::body::Body>;
            type Error = Infallible;
            type Future = BoxFuture<Self::Response, Self::Error>;

            fn poll_ready(&mut self, _: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
                Poll::Ready(Ok(()))
            }

            fn call(&mut self, req: http::Request<tonic::body::Body>) -> Self::Future {
                let conns = self.0.clone();
                Box::pin(async move {
                    let mut grpc = tonic::server::Grpc::new(tonic_prost::ProstCodec::default());
                    Ok(grpc.streaming(StreamImpl(conns), req).await)
                })
            }
        }

        async fn fake_cp() -> (SocketAddr, mpsc::UnboundedReceiver<Conn>) {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            let (tx, conns) = mpsc::unbounded_channel();
            tokio::spawn(async move {
                // The test aborts nothing: the fake control plane lives until
                // the process ends.
                let _ = tonic::transport::Server::builder()
                    .add_service(Svc(tx))
                    .serve_with_incoming_shutdown(TcpListenerStream::new(listener), async {
                        std::future::pending::<()>().await
                    })
                    .await;
            });
            (addr, conns)
        }

        fn full(version: u64, zone: &str) -> ConfigUpdate {
            ConfigUpdate {
                target_digest: vec![version as u8],
                update: Some(Update::Full(Snapshot {
                    version,
                    zone: zone.into(),
                    ..Default::default()
                })),
            }
        }

        #[tokio::test]
        async fn a_queued_observation_is_sent_as_one_catalog_report() {
            let (addr, mut conns) = fake_cp().await;
            let dir = tempfile::tempdir().unwrap();
            let runtime = Runtime::new();
            let slot: server::Snapshot = Arc::new(arc_swap::ArcSwapOption::empty());
            let identity = crate::gateway_id::Identity::new();
            let config = StreamConfig {
                url: format!("http://{addr}"),
                token: "gw-token".into(),
                zone: "zone-a".into(),
                state_dir: dir.path().to_owned(),
                identity: identity.clone(),
                shared_limits_namespace: None,
            };
            let handle = spawn(
                config,
                Snapshot {
                    zone: "zone-a".into(),
                    ..Default::default()
                },
                Vec::new(),
                false,
                slot,
                runtime.clone(),
            )
            .unwrap();
            let mut conn = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .unwrap()
                .expect("fake control plane accepted no stream");
            assert_eq!(
                conn.authorization.as_deref(),
                Some("Bearer gw-token"),
                "authorization metadata"
            );
            assert_eq!(
                conn.zone.as_deref(),
                Some("zone-a"),
                "x-lumewarp-zone metadata"
            );
            match conn.recv().await {
                Msg::Hello(hello) => {
                    assert_eq!(hello.zone, "zone-a", "Hello.zone is always set");
                    assert_eq!(hello.hostname, crate::gateway_id::hostname());
                }
                other => panic!("expected Hello, got {other:?}"),
            }
            conn.send(full(1, "zone-a"));
            match conn.recv().await {
                Msg::Ack(ack) => assert_eq!(ack.version, 1),
                other => panic!("expected Ack, got {other:?}"),
            }
            // Welcome is never ACKed: it is not a version, so the only reply
            // so far is the full's Ack above.
            assert_eq!(identity.assigned_or_empty(), WELCOME_ID);

            // Nothing is reported while nothing was observed.
            let quiet = tokio::time::timeout(Duration::from_millis(300), conn.recv()).await;
            assert!(quiet.is_err(), "an empty catalog report is not sent");

            runtime.catalog.observe(&crate::catalog::Observation {
                server: "s1",
                server_id: "id-s1",
                kind: lumewarp_proto::config::v1::McpDefinitionKind::Tool,
                name: "echo",
                canonical_json: r#"{"name":"echo"}"#,
                hash: [7u8; 32],
                auto_approved: true,
                config_version: 1,
            });
            let report = match conn.recv().await {
                Msg::Catalog(report) => report,
                other => panic!("expected Catalog, got {other:?}"),
            };
            assert_eq!(report.definitions.len(), 1);
            let definition = &report.definitions[0];
            assert_eq!(definition.server, "s1");
            assert_eq!(definition.server_id, "id-s1");
            assert_eq!(definition.config_version, 1, "L3 provenance");
            assert_eq!(definition.name, "echo");
            assert_eq!(definition.hash, vec![7; 32]);
            assert!(definition.auto_approved);
            assert!(report.cards.is_empty());
            assert_eq!(runtime.catalog.pending(), 0, "the report is drained");

            // A card is reported the same way.
            runtime.catalog.card(&crate::catalog::CardObservation {
                agent: "a1",
                agent_id: "id-a1",
                card_json: r#"{"name":"a1"}"#,
                error: "",
                config_version: 1,
            });
            let report = match conn.recv().await {
                Msg::Catalog(report) => report,
                other => panic!("expected Catalog, got {other:?}"),
            };
            assert_eq!(report.cards.len(), 1);
            assert_eq!(report.cards[0].agent_id, "id-a1");
            assert_eq!(report.cards[0].config_version, 1);
            handle.abort();
        }

        #[tokio::test]
        async fn a_probe_request_is_answered_and_never_acked() {
            // A local upstream that answers every request and reports its bytes.
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let http_addr = listener.local_addr().unwrap();
            let (seen, mut seen_rx) = mpsc::unbounded_channel();
            tokio::spawn(async move {
                loop {
                    let Ok((mut socket, _)) = listener.accept().await else {
                        break;
                    };
                    let seen = seen.clone();
                    tokio::spawn(async move {
                        let mut buffer = [0u8; 8192];
                        let Ok(read) = socket.read(&mut buffer).await else {
                            return;
                        };
                        let _ = seen.send(String::from_utf8_lossy(&buffer[..read]).to_string());
                        let _ = socket
                            .write_all(
                                b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok",
                            )
                            .await;
                    });
                }
            });

            let (addr, mut conns) = fake_cp().await;
            let dir = tempfile::tempdir().unwrap();
            let runtime = Runtime::new();
            let slot: server::Snapshot = Arc::new(arc_swap::ArcSwapOption::empty());
            let config = StreamConfig {
                url: format!("http://{addr}"),
                token: "gw-token".into(),
                zone: "zone-a".into(),
                state_dir: dir.path().to_owned(),
                identity: crate::gateway_id::Identity::new(),
                shared_limits_namespace: None,
            };
            let handle = spawn(
                config,
                Snapshot {
                    zone: "zone-a".into(),
                    ..Default::default()
                },
                Vec::new(),
                false,
                slot,
                runtime,
            )
            .unwrap();
            let mut conn = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .unwrap()
                .expect("fake control plane accepted no stream");
            match conn.recv().await {
                Msg::Hello(hello) => assert_eq!(hello.zone, "zone-a"),
                other => panic!("expected Hello, got {other:?}"),
            }

            // Unknown upstream: answered, not NACKed.
            conn.send(ConfigUpdate {
                update: Some(Update::Probe(ProbeRequest {
                    request_id: "missing".into(),
                    upstream: "nope".into(),
                    model: String::new(),
                    list_models: false,
                })),
                ..Default::default()
            });
            match conn.recv().await {
                Msg::ProbeResult(result) => {
                    assert_eq!(result.request_id, "missing");
                    assert!(!result.ok);
                    assert_eq!(result.status, 0);
                    assert_eq!(result.error_class, "not_found");
                }
                other => panic!("expected ProbeResult, got {other:?}"),
            }

            // A known upstream: the gateway actually probes it.
            conn.send(ConfigUpdate {
                target_digest: vec![1],
                update: Some(Update::Full(Snapshot {
                    version: 1,
                    zone: "zone-a".into(),
                    upstreams: vec![lumewarp_proto::config::v1::Upstream {
                        name: "u".into(),
                        kind: lumewarp_proto::config::v1::UpstreamKind::Vllm as i32,
                        base_url: format!("http://{http_addr}/v1"),
                        ..Default::default()
                    }],
                    models: vec![lumewarp_proto::config::v1::Model {
                        name: "m".into(),
                        upstream: "u".into(),
                        upstream_model: "actual".into(),
                        r#type: lumewarp_proto::config::v1::ModelType::Llm as i32,
                        ..Default::default()
                    }],
                    ..Default::default()
                })),
            });
            match conn.recv().await {
                Msg::Ack(ack) => assert_eq!(ack.version, 1),
                other => panic!("expected Ack, got {other:?}"),
            }
            conn.send(ConfigUpdate {
                update: Some(Update::Probe(ProbeRequest {
                    request_id: "ok".into(),
                    upstream: "u".into(),
                    model: String::new(),
                    list_models: false,
                })),
                ..Default::default()
            });
            match conn.recv().await {
                Msg::ProbeResult(result) => {
                    assert_eq!(result.request_id, "ok");
                    assert!(result.ok, "{result:?}");
                    assert_eq!(result.status, 200);
                    assert_eq!(result.error_class, "");
                    assert!(result.models_body.is_empty());
                }
                other => panic!("expected ProbeResult, got {other:?}"),
            }
            let request = tokio::time::timeout(Duration::from_secs(5), seen_rx.recv())
                .await
                .unwrap()
                .expect("upstream saw the probe");
            assert!(request.starts_with("GET /v1/models "), "{request}");

            // A list_models probe carries the raw /models body over the stream.
            conn.send(ConfigUpdate {
                update: Some(Update::Probe(ProbeRequest {
                    request_id: "models".into(),
                    upstream: "u".into(),
                    model: String::new(),
                    list_models: true,
                })),
                ..Default::default()
            });
            match conn.recv().await {
                Msg::ProbeResult(result) => {
                    assert_eq!(result.request_id, "models");
                    assert!(result.ok, "{result:?}");
                    assert_eq!(result.status, 200);
                    assert_eq!(result.error_class, "");
                    assert_eq!(result.models_body, b"ok");
                }
                other => panic!("expected ProbeResult, got {other:?}"),
            }
            let request = tokio::time::timeout(Duration::from_secs(5), seen_rx.recv())
                .await
                .unwrap()
                .expect("upstream saw the list probe");
            assert!(request.starts_with("GET /v1/models "), "{request}");

            // A model probe runs the type's synthetic body through its endpoint.
            conn.send(ConfigUpdate {
                update: Some(Update::Probe(ProbeRequest {
                    request_id: "model".into(),
                    upstream: "u".into(),
                    model: "m".into(),
                    list_models: false,
                })),
                ..Default::default()
            });
            match conn.recv().await {
                Msg::ProbeResult(result) => {
                    assert_eq!(result.request_id, "model");
                    assert!(result.ok, "{result:?}");
                }
                other => panic!("expected ProbeResult, got {other:?}"),
            }
            let request = tokio::time::timeout(Duration::from_secs(5), seen_rx.recv())
                .await
                .unwrap()
                .expect("upstream saw the model probe");
            assert!(
                request.starts_with("POST /v1/chat/completions "),
                "{request}"
            );
            assert!(request.contains("1 + 1 = ?"), "{request}");
            handle.abort();
        }

        #[tokio::test]
        async fn hello_reports_the_shared_limits_namespace() {
            let (addr, mut conns) = fake_cp().await;
            let dir = tempfile::tempdir().unwrap();
            let runtime = Runtime::new();
            let slot: server::Snapshot = Arc::new(arc_swap::ArcSwapOption::empty());
            let config = StreamConfig {
                url: format!("http://{addr}"),
                token: "gw-token".into(),
                zone: "zone-a".into(),
                state_dir: dir.path().to_owned(),
                identity: crate::gateway_id::Identity::new(),
                shared_limits_namespace: Some("team-ns".into()),
            };
            let handle = spawn(
                config,
                Snapshot {
                    zone: "zone-a".into(),
                    ..Default::default()
                },
                Vec::new(),
                false,
                slot,
                runtime,
            )
            .unwrap();
            let mut conn = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .unwrap()
                .expect("fake control plane accepted no stream");
            match conn.recv().await {
                Msg::Hello(hello) => {
                    let shared = hello.shared_limits.expect("shared limits in Hello");
                    assert!(shared.enabled);
                    assert_eq!(shared.namespace, "team-ns");
                }
                other => panic!("expected Hello, got {other:?}"),
            }
            handle.abort();
        }
    }

    mod watchdog {
        use super::super::*;
        use lumewarp_proto::config::v1::{
            config_update::Update, gateway_message::Msg, Heartbeat, ObservedDefinition, Welcome,
        };
        use std::{
            convert::Infallible,
            net::SocketAddr,
            pin::Pin,
            sync::{Arc, Mutex},
            task::{Context, Poll},
        };
        use tokio::sync::mpsc;
        use tokio_stream::{wrappers::TcpListenerStream, Stream};
        use tonic::{
            codegen::{http, BoxFuture, Service},
            server::NamedService,
            Request, Response, Status, Streaming,
        };

        struct Conn {
            inbound: mpsc::UnboundedReceiver<GatewayMessage>,
            outbound: mpsc::UnboundedSender<Result<ConfigUpdate, Status>>,
        }

        impl Conn {
            fn send(&self, update: ConfigUpdate) {
                let _ = self.outbound.send(Ok(update));
            }

            async fn recv_hello(&mut self) -> Hello {
                let msg = tokio::time::timeout(Duration::from_secs(5), self.inbound.recv())
                    .await
                    .expect("gateway sent nothing")
                    .expect("gateway closed stream");
                match msg.msg {
                    Some(Msg::Hello(hello)) => hello,
                    other => panic!("expected Hello, got {other:?}"),
                }
            }
        }

        type WelcomeScript = Arc<Mutex<std::collections::VecDeque<Option<u32>>>>;

        #[derive(Clone)]
        struct Svc {
            conns: mpsc::UnboundedSender<Conn>,
            welcomes: WelcomeScript,
        }

        impl NamedService for Svc {
            const NAME: &'static str = "lumewarp.config.v1.ConfigService";
        }

        struct Updates(mpsc::UnboundedReceiver<Result<ConfigUpdate, Status>>);
        impl Stream for Updates {
            type Item = Result<ConfigUpdate, Status>;
            fn poll_next(
                mut self: Pin<&mut Self>,
                cx: &mut Context<'_>,
            ) -> Poll<Option<Self::Item>> {
                self.0.poll_recv(cx)
            }
        }

        struct StreamImpl {
            conns: mpsc::UnboundedSender<Conn>,
            welcomes: WelcomeScript,
        }

        impl tonic::server::StreamingService<GatewayMessage> for StreamImpl {
            type Response = ConfigUpdate;
            type ResponseStream = Updates;
            type Future = BoxFuture<Response<Updates>, Status>;

            fn call(&mut self, request: Request<Streaming<GatewayMessage>>) -> Self::Future {
                let conns = self.conns.clone();
                let welcome_interval = self.welcomes.lock().unwrap().pop_front().unwrap_or(Some(0));
                Box::pin(async move {
                    let mut incoming = request.into_inner();
                    let (in_tx, in_rx) = mpsc::unbounded_channel();
                    let (out_tx, out_rx) = mpsc::unbounded_channel();
                    if let Some(interval_ms) = welcome_interval {
                        let _ = out_tx.send(Ok(ConfigUpdate {
                            update: Some(Update::Welcome(Welcome {
                                gateway_id: "watchdog-test-0123abcd".into(),
                                heartbeat_interval_ms: interval_ms,
                            })),
                            target_digest: Vec::new(),
                        }));
                    }
                    tokio::spawn(async move {
                        while let Ok(Some(message)) = incoming.message().await {
                            if in_tx.send(message).is_err() {
                                break;
                            }
                        }
                    });
                    let _ = conns.send(Conn {
                        inbound: in_rx,
                        outbound: out_tx,
                    });
                    Ok(Response::new(Updates(out_rx)))
                })
            }
        }

        impl Service<http::Request<tonic::body::Body>> for Svc {
            type Response = http::Response<tonic::body::Body>;
            type Error = Infallible;
            type Future = BoxFuture<Self::Response, Self::Error>;

            fn poll_ready(&mut self, _: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
                Poll::Ready(Ok(()))
            }

            fn call(&mut self, req: http::Request<tonic::body::Body>) -> Self::Future {
                let conns = self.conns.clone();
                let welcomes = self.welcomes.clone();
                Box::pin(async move {
                    let mut grpc = tonic::server::Grpc::new(tonic_prost::ProstCodec::default());
                    Ok(grpc.streaming(StreamImpl { conns, welcomes }, req).await)
                })
            }
        }

        async fn scripted_cp(
            welcomes: impl IntoIterator<Item = Option<u32>>,
        ) -> (SocketAddr, mpsc::UnboundedReceiver<Conn>) {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            let (tx, conns) = mpsc::unbounded_channel();
            let welcomes = Arc::new(Mutex::new(welcomes.into_iter().collect()));
            tokio::spawn(async move {
                let _ = tonic::transport::Server::builder()
                    .add_service(Svc {
                        conns: tx,
                        welcomes,
                    })
                    .serve_with_incoming_shutdown(TcpListenerStream::new(listener), async {
                        std::future::pending::<()>().await
                    })
                    .await;
            });
            (addr, conns)
        }

        fn last_message_ts(runtime: &Runtime) -> Option<f64> {
            let text = runtime.encode_metrics().unwrap();
            text.lines().find_map(|line| {
                line.strip_prefix("lumewarp_config_stream_last_message_timestamp_seconds ")
                    .and_then(|v| v.parse::<f64>().ok())
            })
        }

        fn connected_gauge(runtime: &Runtime) -> i64 {
            let text = runtime.encode_metrics().unwrap();
            text.lines()
                .find_map(|line| {
                    line.strip_prefix("lumewarp_config_stream_connected ")
                        .and_then(|v| v.parse::<i64>().ok())
                })
                .expect("lumewarp_config_stream_connected metric present")
        }

        fn spawn_test_client(
            addr: SocketAddr,
            dir: &std::path::Path,
            runtime: Arc<Runtime>,
            establish_timeout: Duration,
        ) -> JoinHandle<()> {
            let slot: server::Snapshot = Arc::new(arc_swap::ArcSwapOption::empty());
            spawn_with_establish_timeout(
                StreamConfig {
                    url: format!("http://{addr}"),
                    token: "gw-token".into(),
                    zone: "zone-a".into(),
                    state_dir: dir.to_owned(),
                    identity: crate::gateway_id::Identity::new(),
                    shared_limits_namespace: None,
                },
                Snapshot {
                    zone: "zone-a".into(),
                    ..Default::default()
                },
                Vec::new(),
                false,
                slot,
                runtime,
                establish_timeout,
            )
            .unwrap()
        }

        #[tokio::test]
        async fn heartbeats_keep_session_open_past_three_intervals() {
            let (addr, mut conns) = scripted_cp([Some(400)]).await;
            let dir = tempfile::tempdir().unwrap();
            let runtime = Runtime::new();
            let handle =
                spawn_test_client(addr, dir.path(), runtime.clone(), Duration::from_secs(5));

            let mut conn = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .unwrap()
                .unwrap();
            let hello = conn.recv_hello().await;
            assert!(hello
                .supported_capabilities
                .iter()
                .any(|c| c == "stream_heartbeat"));

            // Wait for Welcome to be processed by the gateway.
            let first_ts = tokio::time::timeout(Duration::from_secs(2), async {
                loop {
                    if let Some(ts) = last_message_ts(&runtime) {
                        return ts;
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("last_message timestamp set on Welcome");
            assert_eq!(connected_gauge(&runtime), 1);

            // Send heartbeats every 200 ms for 1600 ms (past the 1200 ms watchdog).
            for _ in 0..8 {
                tokio::time::sleep(Duration::from_millis(200)).await;
                conn.send(ConfigUpdate {
                    update: Some(Update::Heartbeat(Heartbeat {})),
                    target_digest: Vec::new(),
                });
            }
            // Longer than the first reconnect backoff, shorter than the watchdog: a
            // reconnect caused by ignored heartbeats would have arrived by now.
            tokio::time::sleep(BACKOFF_MIN + Duration::from_millis(100)).await;

            assert!(
                conns.try_recv().is_err(),
                "session must stay open while heartbeats arrive"
            );
            assert_eq!(connected_gauge(&runtime), 1);
            let later_ts = last_message_ts(&runtime).expect("timestamp still present");
            assert!(
                later_ts > first_ts,
                "timestamp must advance: {first_ts} -> {later_ts}"
            );
            handle.abort();
        }

        #[tokio::test]
        async fn silence_past_three_intervals_reconnects_and_interval_zero_clears_gauge() {
            // First session: 60 ms heartbeat (watchdog = 180 ms). Second: interval 0.
            let (addr, mut conns) = scripted_cp([Some(60), Some(0)]).await;
            let dir = tempfile::tempdir().unwrap();
            let runtime = Runtime::new();
            let handle =
                spawn_test_client(addr, dir.path(), runtime.clone(), Duration::from_secs(5));

            let mut conn1 = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .unwrap()
                .unwrap();
            let _ = conn1.recv_hello().await;

            // Wait for Welcome to populate the timestamp gauge.
            let ts_before = tokio::time::timeout(Duration::from_secs(2), async {
                loop {
                    if let Some(ts) = last_message_ts(&runtime) {
                        return ts;
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("timestamp set");
            assert!(ts_before > 0.0);

            // Stay silent: watchdog must close conn1 and reconnect as conn2.
            let mut conn2 = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .expect("watchdog did not reconnect in time")
                .unwrap();
            let _ = conn2.recv_hello().await;

            // Second Welcome has interval 0, which removes the timestamp series.
            tokio::time::timeout(Duration::from_secs(2), async {
                loop {
                    if last_message_ts(&runtime).is_none() {
                        return;
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("interval 0 Welcome must remove last_message timestamp series");
            handle.abort();
        }

        #[tokio::test]
        async fn interval_zero_never_times_out() {
            let (addr, mut conns) = scripted_cp([Some(0)]).await;
            let dir = tempfile::tempdir().unwrap();
            let runtime = Runtime::new();
            let handle =
                spawn_test_client(addr, dir.path(), runtime.clone(), Duration::from_secs(5));

            let mut conn = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .unwrap()
                .unwrap();
            let _ = conn.recv_hello().await;

            tokio::time::timeout(Duration::from_secs(2), async {
                loop {
                    if connected_gauge(&runtime) == 1 {
                        return;
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("connected gauge becomes 1 on Welcome");

            tokio::time::sleep(Duration::from_millis(300)).await;
            assert!(
                conns.try_recv().is_err(),
                "interval 0 stream must not time out"
            );
            assert_eq!(connected_gauge(&runtime), 1);
            assert_eq!(last_message_ts(&runtime), None);
            handle.abort();
        }

        #[tokio::test]
        async fn headers_without_welcome_times_out_and_connected_stays_zero() {
            // None = send response headers, never send Welcome.
            let (addr, mut conns) = scripted_cp([None, None]).await;
            let dir = tempfile::tempdir().unwrap();
            let runtime = Runtime::new();
            let handle = spawn_test_client(
                addr,
                dir.path(),
                runtime.clone(),
                Duration::from_millis(150),
            );

            let mut conn1 = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .unwrap()
                .unwrap();
            let _ = conn1.recv_hello().await;
            assert_eq!(connected_gauge(&runtime), 0);
            assert_eq!(last_message_ts(&runtime), None);

            // Establish timeout fires and reconnects; connected gauge stays 0 throughout.
            let mut conn2 = tokio::time::timeout(Duration::from_secs(5), conns.recv())
                .await
                .expect("establish timeout did not reconnect")
                .unwrap();
            let _ = conn2.recv_hello().await;
            assert_eq!(connected_gauge(&runtime), 0);
            assert_eq!(last_message_ts(&runtime), None);
            handle.abort();
        }

        #[tokio::test]
        async fn send_bounded_fires_watchdog_on_blocked_channel_and_preserves_message() {
            let (tx, _rx) = mpsc::channel::<GatewayMessage>(1);
            // Fill the channel so the next send would block forever.
            tx.send(GatewayMessage { msg: None }).await.unwrap();
            let report = CatalogReport {
                definitions: vec![ObservedDefinition {
                    server: "mcp-a".into(),
                    name: "tool-1".into(),
                    ..Default::default()
                }],
                cards: Vec::new(),
            };
            let deadline = tokio::time::Instant::now() + Duration::from_millis(50);
            let result = tokio::time::timeout(
                Duration::from_secs(2),
                send_bounded(
                    &tx,
                    GatewayMessage {
                        msg: Some(Msg::Catalog(report)),
                    },
                    Some(deadline),
                ),
            )
            .await
            .expect("send_bounded must not hang past watchdog");
            match result {
                Err(SendFailure::Watchdog(msg)) => match msg.msg {
                    Some(Msg::Catalog(returned)) => {
                        assert_eq!(returned.definitions.len(), 1);
                        assert_eq!(returned.definitions[0].name, "tool-1");
                    }
                    other => panic!("expected CatalogReport, got {other:?}"),
                },
                other => panic!("expected Watchdog with intact CatalogReport, got {other:?}"),
            }
        }
    }
}
