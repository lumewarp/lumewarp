//! The `llm-middleware` request adapter: one configured guardrail per
//! `GuardrailPolicy`, called with the LLM request body before routing.
//!
//! A snapshot names at most four guardrails that apply to one request (wave 3
//! combines the key's list and the called name's list). Applying the snapshot
//! configures them ([`Cache::stage`]); the guest `configure` is pre-warmed
//! there, so a policy whose plugin refuses its parameters refuses the version
//! (`INVALID_CONFIG`) instead of failing the first request.
//!
//! Call hooks are **asynchronous**: a guest yields to the tokio executor at
//! every epoch tick (`epoch_deadline_async_yield_and_update`), so a slow plugin
//! never occupies a worker thread, and a caller that goes away drops the
//! future, which stops the guest and discards its Store.
//!
//! There is no fixed time limit in this module. Every call is bounded by the
//! caller's timeout (`PluginRef.timeout_ms`, 0 = [`DEFAULT_TIMEOUT`]): on
//! expiry the future is dropped, that Store is discarded, the call counts as
//! `timeout` and the plugin's breaker sees a failure.
//!
//! A guest `deny` is a deliberate, client-facing refusal ([`Error::Deny`]) with
//! bounded fields, distinct from a host failure (timeout, trap, open breaker,
//! oversized rewrite). The guest has no host imports and no I/O.

use std::{
    collections::HashMap,
    sync::{atomic::Ordering, Arc, Mutex, OnceLock, RwLock},
    time::{Duration, Instant},
};

use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use wasmtime::component::ResourceAny;

use crate::{
    llm::{exports::lumewarp::plugin::llm_middleware as wire, lumewarp::plugin::types},
    Plugin, Prepared, State,
};

/// `PluginDescriptor.kind` of the `llm-middleware` world.
pub const KIND: i32 = 4;
/// `lumewarp_plugin_*` label for this kind.
pub const KIND_LABEL: &str = "llm-middleware";
/// One hook call when the policy's `PluginRef.timeout_ms` is 0.
pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(60);
/// A rewritten body larger than this is refused by the host (the request body
/// limit is 32 MiB, so a rewrite can only grow into this bound).
pub const MAX_OUTPUT: usize = 32 * 1024 * 1024;
/// Longest `deny.category` kept (a span attribute); anything else becomes
/// [`OTHER_CATEGORY`].
pub const MAX_CATEGORY: usize = 64;
/// Longest `deny.message` kept; the client sees this text in enforce mode.
pub const MAX_MESSAGE: usize = 1024;
/// Categories that are not `[a-z0-9_-]` within `MAX_CATEGORY` become this.
pub const OTHER_CATEGORY: &str = "other";
/// Configured guardrails kept without a snapshot replacing them.
pub const MAX_CONFIGURED: usize = 4096;

/// The empty `types` interface has no host functions, but the world still needs
/// the empty host impl.
impl types::Host for State {}

/// The request a guardrail is asked about. The gateway fills it from the
/// request it already parsed; credentials and prompts stay in `body`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct RequestInfo {
    /// The name the client called (model, alias or router).
    pub requested: String,
    /// The model chosen so far; `None` before routing (always `None` in G1).
    pub served_model: Option<String>,
    /// Empty for an anonymous caller.
    pub team_id: String,
    /// Empty for an anonymous caller.
    pub key_id: String,
    /// Endpoint name (`"chat_completions"`, ...).
    pub endpoint: String,
    /// The client asked for a streamed response.
    pub stream: bool,
}

impl RequestInfo {
    fn to_wire(&self) -> wire::RequestInfo {
        wire::RequestInfo {
            requested: self.requested.clone(),
            served_model: self.served_model.clone(),
            team_id: self.team_id.clone(),
            key_id: self.key_id.clone(),
            endpoint: self.endpoint.clone(),
            stream: self.stream,
        }
    }
}

/// What a guardrail decided for one request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Action {
    /// Forward the body unchanged.
    Allow,
    /// Forward this body instead. The caller re-parses it and refuses a changed
    /// `model` or `stream` field as a failed call.
    Rewrite(Vec<u8>),
}

/// Why a guardrail could not be configured, or one call could not be made.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("llm middleware plugin {0:?} is not loaded")]
    Missing(String),
    #[error("invalid settings: {0}")]
    Params(String),
    #[error("configure failed: {0}")]
    Configure(String),
    /// The guest denied the request. This is a deliberate decision, not a host
    /// failure; both fields are bounded by [`MAX_CATEGORY`] and [`MAX_MESSAGE`].
    #[error("guardrail denied the request ({category}): {message}")]
    Deny { category: String, message: String },
    /// The caller's timeout expired; the Store was discarded.
    #[error("guardrail call exceeded its timeout")]
    Timeout,
    #[error("guardrail trapped")]
    Trap,
    #[error("the guardrail call was cancelled")]
    Canceled,
    /// The plugin's breaker is open after repeated failures.
    #[error("the plugin is paused after repeated failures")]
    Paused,
    /// Apply-time `configure` did not finish inside [`crate::CONFIGURE_TIMEOUT`].
    #[error("configuring the guardrail timed out")]
    ConfigureTimeout,
    #[error("the rewritten body exceeds its size bound")]
    TooLarge,
}

impl Error {
    /// The guest's deliberate refusal, with its bounded category and message.
    /// `None` for every host failure (timeout, trap, breaker, size).
    pub fn deny(&self) -> Option<(&str, &str)> {
        match self {
            Self::Deny { category, message } => Some((category, message)),
            _ => None,
        }
    }
}

/// One guardrail's plugin and settings, as the snapshot carries them.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Spec {
    /// `GuardrailPolicy.id`; the cache key.
    pub id: String,
    pub name: String,
    pub plugin: String,
    pub params_json: String,
    pub digest: [u8; 32],
}

impl Spec {
    /// The cache identity of a guardrail.
    pub fn key(&self) -> String {
        self.id.clone()
    }
}

/// A policy whose guardrail would not load, as an `INVALID_CONFIG` NACK.
#[derive(Debug, thiserror::Error)]
#[error("guardrail {guardrail:?}: {source}")]
pub struct Refused {
    /// The guardrail name, for the gateway's log and NACK reason.
    pub guardrail: String,
    #[source]
    pub source: Error,
}

struct Instance {
    store: wasmtime::Store<State>,
    binding: crate::llm::Llm,
    resource: ResourceAny,
    /// Bounds the number of live Stores of this guardrail; held until the Store
    /// is dropped or returned to the idle pool.
    _permit: OwnedSemaphorePermit,
}

/// One guardrail's configured plugin. Cheap to share: a call checks out a
/// Store, and calls never run in one Store at the same time.
pub struct Guardrail {
    plugin: Arc<Plugin>,
    spec: Spec,
    info: wire::PolicyInfo,
    idle: Mutex<Vec<Instance>>,
    /// Live Stores (idle + in use) of this guardrail.
    permits: Arc<Semaphore>,
    max_idle: usize,
}

impl std::fmt::Debug for Guardrail {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Guardrail")
            .field("guardrail", &self.spec.name)
            .field("plugin", &self.spec.plugin)
            .finish_non_exhaustive()
    }
}

impl Guardrail {
    fn new(spec: Spec) -> Result<Self, Error> {
        let plugin = crate::global()
            .get(KIND, &spec.plugin)
            .filter(|plugin| plugin.descriptor.kind == KIND)
            .cloned()
            .ok_or_else(|| Error::Missing(spec.plugin.clone()))?;
        Self::with_plugin(plugin, spec)
    }

    /// Builds a guardrail around an explicit plugin, so a test can own its
    /// breaker instead of sharing the process-wide one.
    pub(crate) fn with_plugin(plugin: Arc<Plugin>, spec: Spec) -> Result<Self, Error> {
        let params = match serde_json::from_str::<serde_json::Value>(&spec.params_json) {
            Ok(serde_json::Value::Object(params)) => params,
            _ => return Err(Error::Params("params_json must be a JSON object".into())),
        };
        let info = wire::PolicyInfo {
            id: spec.id.clone(),
            name: spec.name.clone(),
            params_json: serde_json::Value::Object(params).to_string(),
        };
        let max_idle = std::thread::available_parallelism()
            .map_or(1, usize::from)
            .min(4);
        Ok(Self {
            plugin,
            spec,
            info,
            idle: Mutex::new(Vec::new()),
            // A pool miss waits for a permit rather than failing.
            permits: Arc::new(Semaphore::new(max_idle * 2)),
            max_idle,
        })
    }

    /// `GuardrailPolicy.name`.
    pub fn guardrail_name(&self) -> &str {
        &self.spec.name
    }

    /// The plugin name, as the manifest declared it.
    pub fn plugin_name(&self) -> &str {
        &self.spec.plugin
    }

    /// Whether this guardrail still describes `spec`; unchanged policies are
    /// reused across snapshots.
    pub fn matches(&self, spec: &Spec) -> bool {
        self.spec == *spec
    }

    /// The request hook: allow the body or replace it. `deny` comes back as
    /// [`Error::Deny`] so the caller can tell a decision from a host failure.
    pub async fn on_request(
        self: &Arc<Self>,
        request: &RequestInfo,
        body: &[u8],
        timeout: Duration,
    ) -> Result<Action, Error> {
        let this = Arc::clone(self);
        let meta = request.to_wire();
        let body = body.to_vec();
        let span = tracing::info_span!(
            parent: tracing::Span::current(),
            "plugin",
            kind = KIND_LABEL,
            plugin = %self.spec.plugin,
            guardrail = %self.spec.name,
            hook = "on-request",
        );
        if self.plugin.paused() {
            crate::record(KIND_LABEL, &self.spec.plugin, "error", Duration::ZERO);
            return Err(Error::Paused);
        }
        let future = async move {
            let started = Instant::now();
            let mut instance = match this.checkout().await {
                Ok(instance) => instance,
                Err(error) => {
                    // A pool/configure failure is a plugin error: count it and
                    // keep the breaker honest.
                    this.plugin.record_failure();
                    crate::record(KIND_LABEL, &this.spec.plugin, "error", started.elapsed());
                    return Err(error);
                }
            };
            let interface = instance.binding.lumewarp_plugin_llm_middleware();
            let result = interface
                .policy()
                .call_on_request(&mut instance.store, instance.resource, &meta, &body)
                .await;
            let elapsed = started.elapsed();
            let (result, reusable, label) = match result {
                Ok(Ok(wire::RequestAction::Allow)) => (Ok(Action::Allow), true, "ok"),
                Ok(Ok(wire::RequestAction::Rewrite(body))) if body.len() > MAX_OUTPUT => {
                    (Err(Error::TooLarge), true, "error")
                }
                Ok(Ok(wire::RequestAction::Rewrite(body))) => {
                    (Ok(Action::Rewrite(body)), true, "ok")
                }
                // A guest-denied request leaves the Store usable.
                Ok(Err(deny)) => (
                    Err(Error::Deny {
                        category: bounded_category(&deny.category),
                        message: bounded_message(&deny.message),
                    }),
                    true,
                    "error",
                ),
                Err(_) => {
                    this.plugin.traps.fetch_add(1, Ordering::Relaxed);
                    (Err(Error::Trap), false, "trap")
                }
            };
            match &result {
                Ok(_) => this.plugin.record_success(),
                // A deny is the plugin doing its job and a size refusal is the
                // host rejecting one body: neither says the plugin is broken,
                // so neither trips the breaker. A trap, a timeout and a failed
                // configure do.
                Err(Error::Deny { .. }) | Err(Error::TooLarge) => {}
                Err(_) => this.plugin.record_failure(),
            }
            crate::record(KIND_LABEL, &this.spec.plugin, label, elapsed);
            // A trapped Store is poisoned and is never returned to the pool.
            if reusable {
                let mut idle = this.idle.lock().unwrap_or_else(|error| error.into_inner());
                if idle.len() < this.max_idle {
                    idle.push(instance);
                }
            }
            result
        };
        match tokio::time::timeout(timeout, tracing::Instrument::instrument(future, span)).await {
            Ok(result) => result,
            // Dropping the future drops its Store; the guest stops at its next
            // epoch yield.
            Err(_) => {
                self.plugin.timeouts.fetch_add(1, Ordering::Relaxed);
                self.plugin.record_failure();
                crate::record(KIND_LABEL, &self.spec.plugin, "timeout", timeout);
                Err(Error::Timeout)
            }
        }
    }

    /// A pooled instance, or a new one. A pool miss waits for one of this
    /// guardrail's live-Store permits; it never fails on emptiness.
    async fn checkout(self: &Arc<Self>) -> Result<Instance, Error> {
        if let Some(instance) = self
            .idle
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .pop()
        {
            return Ok(instance);
        }
        let permit = Arc::clone(&self.permits)
            .acquire_owned()
            .await
            .map_err(|_| Error::Canceled)?;
        self.instantiate(permit, None).await
    }

    async fn instantiate(
        &self,
        permit: OwnedSemaphorePermit,
        budget: Option<Duration>,
    ) -> Result<Instance, Error> {
        let Prepared::Llm(pre) = self.plugin.prepared() else {
            return Err(Error::Missing(self.spec.plugin.clone()));
        };
        // The shared lane: fairness epoch, the process memory budget and the
        // circuit breaker state live on `Plugin`. Apply-time `configure` gets a
        // hard epoch budget instead of the fairness yield.
        let mut store = self.plugin.store();
        if let Some(budget) = budget {
            crate::set_apply_deadline(&mut store, budget);
        }
        let binding = pre
            .instantiate_async(&mut store)
            .await
            .map_err(|error| Error::Configure(format!("{error:#}")))?;
        let resource = binding
            .lumewarp_plugin_llm_middleware()
            .policy()
            .call_configure(&mut store, &self.info)
            .await
            .map_err(|error| {
                if budget.is_some() && crate::is_epoch_trap(&error) {
                    Error::ConfigureTimeout
                } else {
                    Error::Configure(format!("{error:#}"))
                }
            })?
            .map_err(Error::Configure)?;
        if budget.is_some() {
            // Back to yielding: a call is cancelled by its own timeout, never
            // trapped by the configure budget.
            crate::set_fair_epoch(&mut store);
        }
        Ok(Instance {
            store,
            binding,
            resource,
            _permit: permit,
        })
    }

    /// Apply-time pre-warm: one configured Store in the idle pool. Called only
    /// through [`Cache::stage`], never from a request, and bounded there.
    async fn warm(self: &Arc<Self>, timeout: Duration) -> Result<(), Error> {
        let permit = Arc::clone(&self.permits)
            .acquire_owned()
            .await
            .map_err(|_| Error::Canceled)?;
        let instance = self.instantiate(permit, Some(timeout)).await?;
        self.idle
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .push(instance);
        Ok(())
    }
}

/// Keeps `deny.category` inside a bounded `[a-z0-9_-]` string: the first
/// [`MAX_CATEGORY`] bytes when they are all allowed, [`OTHER_CATEGORY`]
/// otherwise.
fn bounded_category(category: &str) -> String {
    let mut end = category.len().min(MAX_CATEGORY);
    while end > 0 && !category.is_char_boundary(end) {
        end -= 1;
    }
    let head = &category[..end];
    if !head.is_empty()
        && head
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-')
    {
        head.to_owned()
    } else {
        OTHER_CATEGORY.to_owned()
    }
}

/// Truncates `deny.message` to [`MAX_MESSAGE`] bytes on a character boundary.
fn bounded_message(message: &str) -> String {
    if message.len() <= MAX_MESSAGE {
        return message.to_owned();
    }
    let mut end = MAX_MESSAGE;
    while end > 0 && !message.is_char_boundary(end) {
        end -= 1;
    }
    message[..end].to_owned()
}

/// Registered guardrails of the current configuration, keyed by guardrail id.
#[derive(Default)]
pub struct Cache {
    entries: RwLock<HashMap<String, Arc<Guardrail>>>,
}

impl Cache {
    pub fn new() -> Self {
        Self::default()
    }

    /// The guardrail registered for `guardrail_id`, if any.
    pub fn get(&self, guardrail_id: &str) -> Option<Arc<Guardrail>> {
        self.entries
            .read()
            .unwrap_or_else(|error| error.into_inner())
            .get(guardrail_id)
            .cloned()
    }

    /// The guardrail of `spec`, registering it if this id is new or its
    /// settings changed. The guest `configure` is deferred to the first call.
    pub fn get_or_configure(&self, spec: &Spec) -> Result<Arc<Guardrail>, Error> {
        let key = spec.key();
        if let Some(existing) = self
            .entries
            .read()
            .unwrap_or_else(|error| error.into_inner())
            .get(&key)
        {
            if existing.matches(spec) {
                return Ok(Arc::clone(existing));
            }
        }
        let configured = Arc::new(Guardrail::new(spec.clone())?);
        let mut entries = self
            .entries
            .write()
            .unwrap_or_else(|error| error.into_inner());
        if let Some(existing) = entries.get(&key) {
            if existing.matches(spec) {
                return Ok(Arc::clone(existing));
            }
        }
        if entries.len() >= MAX_CONFIGURED && !entries.contains_key(&key) {
            if let Some(stale) = entries.keys().find(|entry| *entry != &key).cloned() {
                entries.remove(&stale);
            }
        }
        entries.insert(key, Arc::clone(&configured));
        Ok(configured)
    }

    /// Configures `specs` into a set that does not serve yet: a version the
    /// gateway later refuses leaves the previous set untouched.
    ///
    /// Guardrails whose name, settings and plugin did not change keep their
    /// configured value; a fresh one is warmed inside
    /// [`crate::CONFIGURE_TIMEOUT`], so a `configure` error or a `configure`
    /// that never returns refuses the version. No lock is held while it runs.
    pub fn stage(&self, specs: &[Spec]) -> Result<Staged, Refused> {
        self.stage_within(specs, crate::CONFIGURE_TIMEOUT)
    }

    /// [`Cache::stage`] with an explicit configure budget (tests use a short
    /// one; the gateway always takes the default).
    pub fn stage_within(&self, specs: &[Spec], timeout: Duration) -> Result<Staged, Refused> {
        let current: HashMap<_, _> = self
            .entries
            .read()
            .unwrap_or_else(|error| error.into_inner())
            .clone();
        let mut next: HashMap<String, Arc<Guardrail>> = HashMap::with_capacity(specs.len());
        for spec in specs {
            let key = spec.key();
            let (configured, fresh) = match current.get(&key) {
                Some(existing) if existing.matches(spec) => (Arc::clone(existing), false),
                _ => (
                    Arc::new(Guardrail::new(spec.clone()).map_err(|source| Refused {
                        guardrail: spec.name.clone(),
                        source,
                    })?),
                    true,
                ),
            };
            if fresh {
                // Pre-warm on the apply path: a refused `configure` is a NACK,
                // not a failure on the first request, and the wait is bounded so
                // a `configure` that never returns cannot wedge the config
                // stream. `block_on` runs on its own thread and runtime
                // (`lib.rs`), so this works from a tokio worker or a thread.
                let guardrail = Arc::clone(&configured);
                let warmed =
                    crate::block_on_timeout(async move { guardrail.warm(timeout).await }, timeout);
                match warmed {
                    Some(Ok(())) => {}
                    Some(Err(source)) => {
                        return Err(Refused {
                            guardrail: spec.name.clone(),
                            source,
                        })
                    }
                    None => {
                        return Err(Refused {
                            guardrail: spec.name.clone(),
                            source: Error::ConfigureTimeout,
                        })
                    }
                }
            }
            if next.insert(key, configured).is_some() {
                return Err(Refused {
                    guardrail: spec.name.clone(),
                    source: Error::Params(format!("two guardrails share the id {:?}", spec.id)),
                });
            }
        }
        Ok(Staged { entries: next })
    }

    /// Makes a staged set the one serving; called once the version is accepted.
    pub fn publish(&self, staged: Staged) {
        *self
            .entries
            .write()
            .unwrap_or_else(|error| error.into_inner()) = staged.entries;
    }

    /// Stage and publish in one step (tests and standalone load).
    pub fn replace(&self, specs: &[Spec]) -> Result<(), Refused> {
        let staged = self.stage(specs)?;
        self.publish(staged);
        Ok(())
    }
}

/// Guardrails configured for one version that has not been accepted yet.
#[derive(Debug, Default)]
pub struct Staged {
    entries: HashMap<String, Arc<Guardrail>>,
}

impl Staged {
    /// How many guardrails it configures (tests and logging).
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

static GLOBAL: OnceLock<Cache> = OnceLock::new();

/// The process-wide guardrail cache. One gateway process serves one set of
/// guardrails at a time, so there is one cache.
pub fn global() -> &'static Cache {
    GLOBAL.get_or_init(Cache::new)
}

/// The guardrail registered for `guardrail_id` in the process-wide cache.
pub fn get(guardrail_id: &str) -> Option<Arc<Guardrail>> {
    global().get(guardrail_id)
}

/// Stage and publish in one step, for a caller that is already sure the version
/// is accepted (the gateway uses [`Cache::stage`] at apply time and
/// [`Cache::publish`] on activation instead, so a refused version never changes
/// what is serving).
///
/// A missing plugin, unparseable settings or a `configure` that fails or times
/// out becomes a `Refused` (an `INVALID_CONFIG` NACK for the gateway).
pub fn precompile(specs: &[Spec]) -> Result<(), Refused> {
    global().replace(specs)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::Mutex as StdMutex;

    #[test]
    fn deny_fields_are_bounded() {
        assert_eq!(bounded_category("pii"), "pii");
        assert_eq!(bounded_category("pii-2_x"), "pii-2_x");
        assert_eq!(bounded_category(""), OTHER_CATEGORY);
        assert_eq!(bounded_category("PII"), OTHER_CATEGORY);
        assert_eq!(bounded_category("pii policy"), OTHER_CATEGORY);
        assert_eq!(bounded_category(&"a".repeat(200)), "a".repeat(MAX_CATEGORY));
        // A multi-byte character at the cut is dropped instead of panicking.
        let wide = format!("{}é", "a".repeat(63));
        assert_eq!(bounded_category(&wide), "a".repeat(63));
        assert_eq!(bounded_message("short"), "short");
        let long = "m".repeat(MAX_MESSAGE * 2);
        assert_eq!(bounded_message(&long).len(), MAX_MESSAGE);
        let wide = format!("{}é", "m".repeat(MAX_MESSAGE - 1));
        assert_eq!(bounded_message(&wide).len(), MAX_MESSAGE - 1);
    }

    #[test]
    fn action_and_spec_are_stable() {
        let spec = Spec {
            id: "guardrail-id".into(),
            name: "guardrail".into(),
            plugin: "pii_redact".into(),
            params_json: "{}".into(),
            digest: [0; 32],
        };
        assert_eq!(spec.key(), "guardrail-id");
        assert_eq!(DEFAULT_TIMEOUT, Duration::from_secs(60));
        assert_eq!(Action::Allow, Action::Allow);
        assert_eq!(
            Action::Rewrite(b"x".to_vec()),
            Action::Rewrite(b"x".to_vec())
        );
    }

    /// Component compilation is the expensive part; load the fixtures once for
    /// the whole test binary.
    fn install_fixtures() -> Option<()> {
        static INSTALLED: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
        INSTALLED
            .get_or_init(|| {
                let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../target");
                let fixtures = root.join("plugins-test/llm-middleware");
                let examples = root.join("plugins/llm-middleware");
                if !fixtures.join("misbehave.wasm").exists()
                    || !examples.join("pii-redact.wasm").exists()
                {
                    eprintln!(
                        "SKIP: build the llm-middleware components with bash gateway/plugins/build.sh --tests"
                    );
                    return false;
                }
                let mut registry = crate::Registry::default();
                if registry.load_dir(&fixtures, KIND).is_err()
                    || registry.load_dir(&examples, KIND).is_err()
                {
                    return false;
                }
                // Another test in this binary may have installed the registry
                // first; both load the same fixtures.
                let _ = crate::install(registry);
                crate::global().get(KIND, "misbehave_test").is_some()
                    && crate::global().get(KIND, "pii_redact").is_some()
            })
            .then_some(())
    }

    fn spec(id: &str, plugin: &str, params_json: &str) -> Spec {
        Spec {
            id: id.into(),
            name: id.into(),
            plugin: plugin.into(),
            params_json: params_json.into(),
            digest: [0; 32],
        }
    }

    fn guardrail(id: &str, plugin: &str, params_json: &str) -> Arc<Guardrail> {
        let plugin = crate::global().get(KIND, plugin).unwrap().clone();
        let name = plugin.descriptor.name.clone();
        Arc::new(Guardrail::with_plugin(plugin, spec(id, &name, params_json)).unwrap())
    }

    /// A guardrail over its own copy of the plugin, so a test that trips the
    /// breaker cannot affect another test in this binary.
    fn isolated(id: &str, plugin: &str, params_json: &str) -> Arc<Guardrail> {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../target");
        let mut registry = crate::Registry::default();
        registry
            .load_dir(&root.join("plugins-test/llm-middleware"), KIND)
            .unwrap();
        let loaded = registry.get(KIND, plugin).unwrap().clone();
        let name = loaded.descriptor.name.clone();
        Arc::new(Guardrail::with_plugin(loaded, spec(id, &name, params_json)).unwrap())
    }

    fn request() -> RequestInfo {
        RequestInfo {
            requested: "gpt".into(),
            served_model: None,
            team_id: "t".into(),
            key_id: "k".into(),
            endpoint: "chat_completions".into(),
            stream: false,
        }
    }

    #[test]
    fn descriptors_and_capabilities_include_kind_4() {
        if install_fixtures().is_none() {
            return;
        }
        let descriptor = crate::global()
            .descriptors()
            .into_iter()
            .find(|d| d.name == "pii_redact")
            .unwrap();
        assert_eq!(descriptor.kind, KIND);
        assert!(crate::global()
            .capabilities()
            .iter()
            .any(|c| c == "llm_middleware:pii_redact"));
    }

    #[test]
    fn bad_parameters_refuse_the_version() {
        if install_fixtures().is_none() {
            return;
        }
        let cache = Cache::new();
        let refused = cache
            .stage_within(
                &[spec(
                    "bad-params",
                    "pii_redact",
                    r#"{"action":"something-else"}"#,
                )],
                Duration::from_secs(10),
            )
            .unwrap_err();
        assert!(matches!(refused.source, Error::Configure(_)), "{refused:?}");
        assert!(cache.get("bad-params").is_none());
    }

    #[test]
    fn a_staged_guardrail_serves_only_after_publish() {
        if install_fixtures().is_none() {
            return;
        }
        let cache = Cache::new();
        let staged = cache
            .stage_within(
                &[spec("staged", "misbehave_test", r#"{"mode":"pass"}"#)],
                Duration::from_secs(10),
            )
            .unwrap();
        assert_eq!(staged.len(), 1);
        assert!(cache.get("staged").is_none());
        cache.publish(staged);
        assert!(cache.get("staged").is_some());
    }

    #[tokio::test]
    async fn allow_and_rewrite_come_back_as_actions() {
        if install_fixtures().is_none() {
            return;
        }
        let body = br#"{"model":"m","stream":false,"messages":[{"role":"user","content":"mail me at a@b.co"}]}"#;

        let rewrites = guardrail("pii", "pii_redact", r#"{"action":"redact"}"#);
        let Action::Rewrite(rewritten) = rewrites
            .on_request(&request(), body, Duration::from_secs(10))
            .await
            .unwrap()
        else {
            panic!("expected a rewrite");
        };
        let text = String::from_utf8(rewritten).unwrap();
        assert!(text.contains("[EMAIL]"), "{text}");
        assert!(!text.contains("a@b.co"), "{text}");

        let allows = guardrail("clean", "pii_redact", r#"{"action":"redact"}"#);
        assert_eq!(
            allows
                .on_request(
                    &request(),
                    br#"{"model":"m","stream":false}"#,
                    Duration::from_secs(10)
                )
                .await
                .unwrap(),
            Action::Allow
        );
    }

    #[tokio::test]
    async fn deny_is_distinct_from_host_failures() {
        if install_fixtures().is_none() {
            return;
        }
        let deny = guardrail("deny", "pii_redact", r#"{"action":"deny"}"#);
        let error = deny
            .on_request(
                &request(),
                br#"{"model":"m","stream":false,"messages":[{"role":"user","content":"a@b.co"}]}"#,
                Duration::from_secs(10),
            )
            .await
            .unwrap_err();
        assert_eq!(
            error.deny(),
            Some(("pii", "request contains personal data"))
        );
    }

    #[tokio::test]
    async fn a_trap_is_an_error_and_trips_the_breaker() {
        if install_fixtures().is_none() {
            return;
        }
        let trapped = isolated("trap", "misbehave_test", r#"{"mode":"trap"}"#);
        for _ in 0..crate::BREAKER_FAILURES {
            let error = trapped
                .on_request(&request(), b"{}", Duration::from_secs(10))
                .await
                .unwrap_err();
            assert!(matches!(error, Error::Trap), "{error:?}");
        }
        assert!(matches!(
            trapped
                .on_request(&request(), b"{}", Duration::from_secs(10))
                .await,
            Err(Error::Paused)
        ));
    }

    #[tokio::test]
    async fn a_call_is_cancelled_at_its_configured_timeout() {
        if install_fixtures().is_none() {
            return;
        }
        let slow = isolated(
            "slow",
            "misbehave_test",
            r#"{"mode":"spin","spin":4000000000}"#,
        );
        let started = Instant::now();
        let result = slow
            .on_request(&request(), b"{}", Duration::from_millis(50))
            .await;
        assert!(matches!(result, Err(Error::Timeout)), "{result:?}");
        assert!(started.elapsed() >= Duration::from_millis(50));
        assert!(started.elapsed() < Duration::from_secs(2));
    }

    #[tokio::test]
    async fn calls_are_recorded_under_the_llm_middleware_kind() {
        if install_fixtures().is_none() {
            return;
        }
        struct Recorder(StdMutex<Vec<(String, String, String)>>);
        impl crate::Metrics for Recorder {
            fn record(&self, kind: &str, plugin: &str, result: &str, _seconds: f64) {
                self.0
                    .lock()
                    .unwrap()
                    .push((kind.into(), plugin.into(), result.into()));
            }
        }
        static RECORDED: OnceLock<Arc<Recorder>> = OnceLock::new();
        let recorder = RECORDED
            .get_or_init(|| Arc::new(Recorder(StdMutex::new(Vec::new()))))
            .clone();
        let _ = crate::install_metrics(recorder);
        let allows = guardrail("metric", "misbehave_test", r#"{"mode":"pass"}"#);
        allows
            .on_request(&request(), b"{}", Duration::from_secs(10))
            .await
            .unwrap();
        assert!(RECORDED.get().unwrap().0.lock().unwrap().iter().any(
            |(kind, plugin, result)| kind == KIND_LABEL
                && plugin == "misbehave_test"
                && result == "ok"
        ));
    }
}
