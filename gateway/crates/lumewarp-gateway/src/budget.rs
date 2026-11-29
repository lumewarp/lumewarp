//! Local budget guard: budgets keep holding while the control plane is
//! unreachable.
//!
//! The snapshot carries, per key, `budget_scopes` (`id`, `remaining_nano_usd`,
//! `window_end_unix_ms`) and `Snapshot.budget_as_of_unix_ms`, the compile time
//! at which the control plane read the spend. The control plane counts spend
//! per scope; the gateway counts what it spends after that moment and rejects
//! with `insufficient_quota` once `spend since as_of >= remaining`.
//!
//! # Accounting
//!
//! Each scope (ids are shared by every key of one org, team, member or
//! service account, the same ids as the rate-limit scopes) owns one monotonic
//! counter `cum`: every nano-USD this process ever charged to the scope. The
//! request path only ever does `cum.fetch_add` (in `UsageCapture::finalize`,
//! next to `metrics.spend`) and `cum.load` (the check).
//!
//! "Spend since `as_of`" is `cum - baseline`, where `baseline` is `cum` as it
//! was at the cutoff and is fixed when a snapshot is compiled into a routing
//! table, never on the request path. A later snapshot with a newer `as_of`
//! gets a larger baseline, which is how spend that is already inside the new
//! `remaining` is dropped without counting it twice, and spend completed after
//! `as_of` is never forgotten (`cum` itself is never reduced). The baseline is
//! part of the immutable routing table, so a snapshot that is refused leaves
//! no trace and a swap is atomic with everything else.
//!
//! To find `cum` at an arbitrary past cutoff a scope keeps a short history of
//! `(time, cum)` samples, taken once a second by the ledger task and only when
//! `cum` changed; when it grows past [`MAX_SAMPLES`] every other sample of the
//! older half is dropped, so old history is coarse and recent history is
//! fine. A lookup takes the last sample at or before the cutoff, which can only
//! over-count (by the spend of at most one sample interval), never forget.
//!
//! The cutoff is `as_of - REPORT_LAG_MS`: events that completed shortly before
//! `as_of` may still sit in the usage queue, the spool or a batch in flight
//! and not be in the control plane's total yet. Counting that margin twice
//! rejects slightly early; the alternative is spend that nobody counts. A
//! longer backlog (the spool replaying after a control-plane outage) moves the
//! cutoff back to the oldest event the control plane has not accepted yet
//! ([`Undelivered`], kept by the usage reporter).
//!
//! A scope is ignored once `window_end` has passed (the UTC month ended) until
//! a newer snapshot arrives.
//!
//! # Persistence
//!
//! In control-plane mode the ledger (every scope's `cum` and a thinned sample
//! history) is written to `<state-dir>/budget-ledger` every second when it
//! changed (temp file, fsync, rename) and loaded before the cached snapshot is
//! compiled at boot, so a restart does not forget spend. A missing or corrupt
//! ledger is ignored (counting restarts from zero). Standalone mode has no
//! budget scopes and no ledger.
//!
//! # Sharing between gateways
//!
//! Without Redis every gateway of a zone counts for itself, so N gateways can
//! together spend up to N times the remaining budget (the same "N x"
//! fallback as rpm). With `--shared-limits-redis-url` the shared-limits sync
//! task (`shared_limits`, never the request path) also exchanges budget spend,
//! every [`SYNC_MIN_MS`] at the earliest:
//!
//! * Each gateway publishes, per referenced scope whose window is open, its
//!   absolute `cum` and a thinned `(time, cum)` history ([`PUBLISHED_SAMPLES`]
//!   samples) as one field of the hash `{lw:<ns>}:b:<window_end>:<scope>`;
//!   `window_end` is the budget window's end, so each UTC month has its own
//!   hash and the old one expires (TTL: window end plus three days). The field
//!   name is the ledger's *lineage* id: a random id stored in the ledger, so a
//!   restart that restores the ledger overwrites its own field (the other
//!   gateways and this gateway's own `remote` never see the same spend twice),
//!   while a lost ledger starts a new lineage whose predecessor's field stays
//!   behind (its spend is counted by the others, and by the restarted gateway
//!   itself as "remote": an over-count, never an under-count).
//! * The sync reads every other field of the hash. For one field and one
//!   cutoff (`as_of - REPORT_LAG_MS`, the same cutoff the local baseline
//!   uses), the other gateway's spend since the cutoff is `latest - cum_at(cutoff)`
//!   with `cum_at` the last published sample at or before the cutoff (the first
//!   sample if none): spend that the other gateway completed before the cutoff
//!   is inside the control plane's `remaining` already and is not counted.
//!   Floor lookup and the lag margin can only over-count.
//! * The result is stored in an `AtomicI64` interned per `(scope, cutoff)`
//!   and held by the [`BudgetRef`] (so a routing table keeps the remote value
//!   that matches its own baseline; a refused snapshot leaves nothing but an
//!   entry that the next sync sweeps). The check is
//!   `cum - baseline + remote >= remaining`.
//! * Own spend is never counted twice: a gateway's own lineage field is
//!   skipped when reading. Redis down for [`crate::shared_limits`]'s fallback
//!   delay clears every `remote` (per-gateway counting, N x). Spend completed
//!   by other gateways within one sync interval is not visible yet, so a zone
//!   can overshoot by about (gateways - 1) x (spend per interval).

use std::{
    collections::HashMap,
    path::Path,
    sync::{
        atomic::{AtomicI64, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};

use lumewarp_proto::config::v1::BudgetScope;

use crate::{ratelimit::clock, runtime::Runtime, usage_spool::crc32};

/// Events completed this long before `as_of` may not be in the control
/// plane's total yet (1 s report flush, a spooled batch, ingest).
pub const REPORT_LAG_MS: i64 = 3_000;

/// Completion time of the oldest usage event this process has not yet had
/// accepted by the control plane (`i64::MAX` when none is pending). The usage
/// reporter keeps it; [`Guard::bind`] never moves a cutoff past it, so spend
/// still waiting in the spool (a backlog after a control-plane outage) is
/// never assumed to be inside a newer snapshot's `remaining`.
#[derive(Debug)]
pub struct Undelivered(AtomicI64);

impl Undelivered {
    pub fn new() -> Arc<Self> {
        Arc::new(Self(AtomicI64::new(i64::MAX)))
    }

    pub fn set(&self, since_unix_ms: Option<i64>) {
        self.0
            .store(since_unix_ms.unwrap_or(i64::MAX), Ordering::Release);
    }

    /// Lowers the mark to `since_unix_ms` unless an older event is pending.
    pub fn lower(&self, since_unix_ms: i64) {
        self.0.fetch_min(since_unix_ms, Ordering::AcqRel);
    }

    pub fn get(&self) -> i64 {
        self.0.load(Ordering::Acquire)
    }
}
/// Samples kept per scope in memory.
const MAX_SAMPLES: usize = 128;
/// Samples written per scope to the ledger.
const PERSISTED_SAMPLES: usize = 32;
/// History older than this is dropped (a budget window is one month).
const RETAIN_MS: i64 = 40 * 24 * 3_600_000;
/// An unreferenced scope is forgotten after this long.
const UNUSED_GRACE_MS: i64 = 10 * 60_000;
/// The previous ledger format (no lineage), still readable.
const MAGIC_V1: &[u8; 8] = b"LWBGL001";
const MAGIC: &[u8; 8] = b"LWBGL002";
/// Shortest interval between two budget syncs with Redis.
pub const SYNC_MIN_MS: u64 = 250;
/// Samples published per scope.
const PUBLISHED_SAMPLES: usize = 16;
/// A scope unchanged for this long is republished anyway (heals a Redis that
/// lost its data).
const REPUBLISH_MS: i64 = 60_000;
/// The hash outlives its window by this much.
const TTL_GRACE_MS: i64 = 3 * 86_400_000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Sample {
    ts: i64,
    cum: i64,
}

/// One budget scope's process-lifetime counter.
pub struct Scope {
    id: Arc<str>,
    /// Nano-USD charged here since the scope was created (restored from the
    /// ledger); monotonic.
    cum: AtomicI64,
    samples: Mutex<Vec<Sample>>,
    /// Last time a compile referenced the scope.
    touched: AtomicI64,
    /// End of the latest bound budget window; names the shared hash.
    window_end: AtomicI64,
    shared: Mutex<Shared>,
}

/// What the cross-gateway sync knows about a scope.
#[derive(Default)]
struct Shared {
    /// The other gateways' last published fields.
    fields: Vec<RemoteField>,
    /// Others' spend since a cutoff, one cell per cutoff in use.
    remotes: Vec<(i64, Arc<AtomicI64>)>,
    /// `cum` last written to Redis and when.
    published: i64,
    published_at: i64,
    /// The newest history sample the published value carried; a newer one is
    /// republished even when `cum` did not move, or the others would look up
    /// their cutoff in a stale history.
    published_sample: Option<Sample>,
}

/// One other gateway's published spend.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RemoteField {
    latest: i64,
    samples: Vec<Sample>,
}

impl RemoteField {
    /// Parses `latest;ts:cum,ts:cum`; `None` for anything else.
    fn parse(value: &str) -> Option<Self> {
        let (latest, rest) = value.split_once(';')?;
        let mut samples = Vec::new();
        for pair in rest.split(',').filter(|p| !p.is_empty()) {
            let (ts, cum) = pair.split_once(':')?;
            samples.push(Sample {
                ts: ts.parse().ok()?,
                cum: cum.parse().ok()?,
            });
        }
        samples.sort_by_key(|s| s.ts);
        Some(Self {
            latest: latest.parse::<i64>().ok()?.max(0),
            samples,
        })
    }

    /// Spend since `cutoff`: `latest` minus the last sample at or before it
    /// (the first sample when the history starts later).
    fn since(&self, cutoff: i64) -> i64 {
        let at = self.samples.partition_point(|s| s.ts <= cutoff);
        let base = match at {
            0 => self.samples.first().map_or(0, |s| s.cum),
            n => self.samples[n - 1].cum,
        };
        (self.latest - base).max(0)
    }
}

fn remote_since(fields: &[RemoteField], cutoff: i64) -> i64 {
    fields
        .iter()
        .fold(0i64, |sum, f| sum.saturating_add(f.since(cutoff)))
}

impl Scope {
    fn new(id: Arc<str>, cum: i64, samples: Vec<Sample>, now: i64) -> Self {
        Self {
            id,
            cum: AtomicI64::new(cum),
            samples: Mutex::new(samples),
            touched: AtomicI64::new(now),
            window_end: AtomicI64::new(0),
            shared: Mutex::new(Shared {
                published: -1,
                ..Shared::default()
            }),
        }
    }

    #[cfg(test)]
    pub fn cum(&self) -> i64 {
        self.cum.load(Ordering::Relaxed)
    }

    fn shared(&self) -> std::sync::MutexGuard<'_, Shared> {
        self.shared.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The cell holding the other gateways' spend since `cutoff`, created
    /// from what the last sync read.
    fn remote_for(&self, cutoff: i64) -> Arc<AtomicI64> {
        let mut shared = self.shared();
        shared
            .remotes
            .retain(|(_, cell)| Arc::strong_count(cell) > 1);
        if let Some((_, cell)) = shared.remotes.iter().find(|(c, _)| *c == cutoff) {
            return cell.clone();
        }
        let cell = Arc::new(AtomicI64::new(remote_since(&shared.fields, cutoff)));
        shared.remotes.push((cutoff, cell.clone()));
        cell
    }

    fn apply_remote(&self, fields: Vec<RemoteField>) {
        let mut shared = self.shared();
        shared
            .remotes
            .retain(|(_, cell)| Arc::strong_count(cell) > 1);
        for (cutoff, cell) in &shared.remotes {
            cell.store(remote_since(&fields, *cutoff), Ordering::Relaxed);
        }
        shared.fields = fields;
    }

    fn clear_remote(&self) {
        self.apply_remote(Vec::new());
    }

    fn samples(&self) -> std::sync::MutexGuard<'_, Vec<Sample>> {
        self.samples.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// `cum` as it was at `t`: the last sample at or before it; before the
    /// first sample, the first sample (nothing older is known).
    fn cum_at(&self, t: i64) -> i64 {
        let samples = self.samples();
        let at = samples.partition_point(|s| s.ts <= t);
        match at {
            0 => samples
                .first()
                .map_or_else(|| self.cum.load(Ordering::Relaxed), |s| s.cum),
            n => samples[n - 1].cum,
        }
    }

    /// Takes a sample when `cum` changed; true when one was added.
    fn sample(&self, now: i64) -> bool {
        let cum = self.cum.load(Ordering::Relaxed);
        let mut samples = self.samples();
        if samples.last().is_some_and(|s| s.cum == cum) {
            return false;
        }
        samples.push(Sample { ts: now, cum });
        if samples.len() > MAX_SAMPLES {
            // Halve the older half: old history gets coarse, recent stays fine.
            let half = samples.len() / 2;
            let mut keep = 0;
            samples.retain(|_| {
                let i = keep;
                keep += 1;
                i >= half || i % 2 == 0
            });
        }
        while samples.len() > 1 && samples[1].ts < now - RETAIN_MS {
            samples.remove(0);
        }
        true
    }
}

/// A key's view of one scope in one snapshot. Immutable; shared by every key
/// of the scope.
#[derive(Clone)]
pub struct BudgetRef {
    scope: Arc<Scope>,
    /// `remaining_nano_usd` of the snapshot.
    remaining: i64,
    window_end_ms: i64,
    /// `cum` at the snapshot's cutoff.
    baseline: i64,
    /// The other gateways' spend since the same cutoff (0 without Redis).
    remote: Arc<AtomicI64>,
    kind: &'static str,
}

impl BudgetRef {
    /// The scope kind for the metric and the span: `org`, `team`, `member`,
    /// `service_account`.
    pub fn kind(&self) -> &'static str {
        self.kind
    }

    #[inline]
    fn exceeded(&self, now: i64) -> bool {
        now < self.window_end_ms
            && self.scope.cum.load(Ordering::Relaxed) - self.baseline
                + self.remote.load(Ordering::Relaxed)
                >= self.remaining
    }
}

/// The scope that has no budget left for this key, if any. One clock load and
/// two atomic loads per scope; nothing for a key without a budget.
#[inline]
pub fn exceeded(refs: &[BudgetRef]) -> Option<&BudgetRef> {
    if refs.is_empty() {
        return None;
    }
    let now = clock::unix_ms();
    refs.iter().find(|r| r.exceeded(now))
}

/// Charges `nano_usd` to every scope of the key.
#[inline]
pub fn charge(refs: &[BudgetRef], nano_usd: u64) {
    let nano = i64::try_from(nano_usd).unwrap_or(i64::MAX);
    for r in refs {
        // Saturating in effect: a counter at i64::MAX is far beyond any budget.
        r.scope.cum.fetch_add(nano, Ordering::Relaxed);
    }
}

fn kind_of(id: &str) -> &'static str {
    match id.split_once(':').map_or(id, |(kind, _)| kind) {
        "org" => "org",
        "team" => "team",
        "member" => "member",
        "sa" => "service_account",
        _ => "other",
    }
}

/// All scopes of the process.
pub struct Guard {
    scopes: Mutex<HashMap<Arc<str>, Arc<Scope>>>,
    last_fingerprint: Mutex<u64>,
    /// The field this process publishes under; restored from the ledger.
    lineage: Mutex<Arc<str>>,
    /// The usage reporter's undelivered mark (control-plane mode only).
    undelivered: Mutex<Option<Arc<Undelivered>>>,
}

/// One scope's write and read for a sync.
#[derive(Clone, Debug)]
pub struct Publish {
    pub id: Arc<str>,
    pub window_end_ms: i64,
    /// TTL to set on the hash when writing.
    pub ttl_ms: i64,
    /// False: only read the other gateways.
    pub write: bool,
    /// `latest;ts:cum,...`, the field value.
    pub value: String,
    cum: i64,
    last_sample: Option<Sample>,
}

impl Publish {
    #[cfg(test)]
    pub fn for_test(id: &str, window_end_ms: i64, write: bool, value: &str) -> Self {
        Self {
            id: id.into(),
            window_end_ms,
            ttl_ms: window_end_ms - clock::unix_ms() + TTL_GRACE_MS,
            write,
            value: value.into(),
            cum: 0,
            last_sample: None,
        }
    }
}

/// The other gateways' raw fields of one scope: `(field, value)` pairs.
pub struct View {
    pub id: Arc<str>,
    pub fields: Vec<(String, String)>,
}

impl Guard {
    pub fn new() -> Self {
        Self {
            scopes: Mutex::new(HashMap::new()),
            last_fingerprint: Mutex::new(0),
            lineage: Mutex::new(uuid::Uuid::now_v7().simple().to_string().into()),
            undelivered: Mutex::new(None),
        }
    }

    /// Bounds every later cutoff by the reporter's undelivered mark.
    pub fn track_delivery(&self, undelivered: Arc<Undelivered>) {
        *self
            .undelivered
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(undelivered);
    }

    /// `as_of - REPORT_LAG_MS`, or earlier while this process still has
    /// undelivered usage completed before that.
    fn cutoff(&self, as_of_unix_ms: i64) -> i64 {
        let cutoff = as_of_unix_ms.saturating_sub(REPORT_LAG_MS);
        let pending = self
            .undelivered
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .as_ref()
            .map_or(i64::MAX, |u| u.get());
        cutoff.min(pending.saturating_sub(1))
    }

    /// The field this process publishes its spend under.
    pub fn lineage(&self) -> Arc<str> {
        self.lineage
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    /// The scopes a sync covers: referenced by a routing table, window open.
    /// A scope is written when its spend changed (or on a slow refresh) and
    /// never before it has spent anything.
    pub fn pending_sync(&self, now: i64) -> Vec<Publish> {
        self.scopes()
            .into_iter()
            .filter_map(|scope| {
                let window_end = scope.window_end.load(Ordering::Relaxed);
                // The map and this clone; anything more is a routing table.
                if Arc::strong_count(&scope) <= 2 || window_end <= now {
                    return None;
                }
                let cum = scope.cum.load(Ordering::Relaxed);
                let samples = scope.samples().clone();
                let last_sample = samples.last().copied();
                let shared = scope.shared();
                let write = cum > 0
                    && (cum != shared.published
                        || last_sample != shared.published_sample
                        || now - shared.published_at >= REPUBLISH_MS);
                drop(shared);
                let value = if write {
                    let samples = thin(&samples, PUBLISHED_SAMPLES);
                    let list: Vec<String> = samples
                        .iter()
                        .map(|s| format!("{}:{}", s.ts, s.cum))
                        .collect();
                    format!("{cum};{}", list.join(","))
                } else {
                    String::new()
                };
                Some(Publish {
                    id: scope.id.clone(),
                    window_end_ms: window_end,
                    ttl_ms: window_end - now + TTL_GRACE_MS,
                    write,
                    value,
                    cum,
                    last_sample,
                })
            })
            .collect()
    }

    /// Records that a batch reached Redis.
    pub fn mark_published(&self, batch: &[Publish], now: i64) {
        let map = self.map();
        for item in batch.iter().filter(|p| p.write) {
            if let Some(scope) = map.get(&item.id) {
                let mut shared = scope.shared();
                shared.published = item.cum;
                shared.published_at = now;
                shared.published_sample = item.last_sample;
            }
        }
    }

    /// Folds the other gateways' fields into every scope of the batch.
    pub fn apply_views(&self, views: &[View]) {
        let map = self.map();
        for view in views {
            if let Some(scope) = map.get(&view.id) {
                let fields = view
                    .fields
                    .iter()
                    .filter_map(|(_, value)| RemoteField::parse(value))
                    .collect();
                scope.apply_remote(fields);
            }
        }
    }

    /// Drops everything learned from other gateways (Redis unreachable): each
    /// gateway counts for itself again.
    pub fn clear_remote(&self) {
        for scope in self.scopes() {
            scope.clear_remote();
        }
    }

    fn map(&self) -> std::sync::MutexGuard<'_, HashMap<Arc<str>, Arc<Scope>>> {
        self.scopes.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn scope(&self, id: &str, now: i64) -> Arc<Scope> {
        let mut map = self.map();
        if let Some(scope) = map.get(id) {
            scope.touched.store(now, Ordering::Relaxed);
            return scope.clone();
        }
        let id: Arc<str> = id.into();
        let scope = Arc::new(Scope::new(
            id.clone(),
            0,
            vec![Sample { ts: now, cum: 0 }],
            now,
        ));
        map.insert(id, scope.clone());
        scope
    }

    /// Resolves one snapshot scope at compile time: the shared counter plus
    /// this snapshot's baseline. Pure with respect to the counters, so a
    /// snapshot that is later refused changes nothing.
    pub fn bind(&self, scope: &BudgetScope, as_of_unix_ms: i64) -> BudgetRef {
        let counter = self.scope(&scope.id, clock::unix_ms());
        let cutoff = self.cutoff(as_of_unix_ms);
        counter
            .window_end
            .fetch_max(scope.window_end_unix_ms, Ordering::Relaxed);
        BudgetRef {
            baseline: counter.cum_at(cutoff),
            remote: counter.remote_for(cutoff),
            scope: counter,
            remaining: scope.remaining_nano_usd.max(0),
            window_end_ms: scope.window_end_unix_ms,
            kind: kind_of(&scope.id),
        }
    }

    /// Every tracked scope.
    pub fn scopes(&self) -> Vec<Arc<Scope>> {
        self.map().values().cloned().collect()
    }

    pub fn tracked(&self) -> usize {
        self.map().len()
    }

    /// One ledger tick: samples changed scopes and forgets scopes no routing
    /// table refers to any more. True when the ledger content changed.
    pub fn tick(&self, now: i64) -> bool {
        let mut map = self.map();
        let before = map.len();
        map.retain(|_, scope| {
            Arc::strong_count(scope) > 1
                || now - scope.touched.load(Ordering::Relaxed) < UNUSED_GRACE_MS
        });
        let mut changed = map.len() != before;
        for scope in map.values() {
            changed |= scope.sample(now);
        }
        changed
    }

    /// The ledger bytes: magic, count, scopes, CRC32 of everything before it.
    pub fn encode(&self) -> Vec<u8> {
        let scopes = self.scopes();
        let mut out = Vec::with_capacity(16 + scopes.len() * 64);
        out.extend_from_slice(MAGIC);
        let lineage = self.lineage();
        out.extend_from_slice(&(lineage.len() as u16).to_le_bytes());
        out.extend_from_slice(lineage.as_bytes());
        out.extend_from_slice(&(scopes.len() as u32).to_le_bytes());
        for scope in scopes {
            let id = scope.id.as_bytes();
            out.extend_from_slice(&(id.len() as u16).to_le_bytes());
            out.extend_from_slice(id);
            out.extend_from_slice(&scope.cum.load(Ordering::Relaxed).to_le_bytes());
            let samples = thin(&scope.samples(), PERSISTED_SAMPLES);
            out.extend_from_slice(&(samples.len() as u16).to_le_bytes());
            for sample in samples {
                out.extend_from_slice(&sample.ts.to_le_bytes());
                out.extend_from_slice(&sample.cum.to_le_bytes());
            }
        }
        let crc = crc32(&out);
        out.extend_from_slice(&crc.to_le_bytes());
        out
    }

    /// Loads ledger bytes into an empty guard. A corrupt ledger loads nothing.
    pub fn restore(&self, bytes: &[u8], now: i64) -> Result<usize, &'static str> {
        let (lineage, loaded) = decode(bytes)?;
        if let Some(lineage) = lineage {
            *self.lineage.lock().unwrap_or_else(|e| e.into_inner()) = lineage.into();
        }
        let mut map = self.map();
        let count = loaded.len();
        for (id, cum, mut samples) in loaded {
            // Keep the history ordered; a newer sample is added by the next tick.
            if samples.last().is_none_or(|s| s.cum != cum && s.ts < now) {
                samples.push(Sample { ts: now, cum });
            }
            let id: Arc<str> = id.into();
            map.insert(id.clone(), Arc::new(Scope::new(id, cum, samples, now)));
        }
        Ok(count)
    }

    /// Reads `<state-dir>/budget-ledger`; every failure is logged and
    /// ignored.
    pub fn load(&self, path: &Path) {
        match std::fs::read(path) {
            Ok(bytes) => match self.restore(&bytes, clock::unix_ms()) {
                Ok(count) => tracing::info!(scopes = count, "budget ledger loaded"),
                Err(err) => tracing::warn!(%err, path = %path.display(), "budget ledger ignored"),
            },
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
            Err(err) => tracing::warn!(%err, path = %path.display(), "budget ledger unreadable"),
        }
    }

    /// Writes the ledger atomically (temp file, fsync, rename, directory fsync).
    pub fn persist(&self, path: &Path) -> std::io::Result<()> {
        use std::io::Write;
        let bytes = self.encode();
        let tmp = path.with_extension("tmp");
        let mut file = std::fs::File::create(&tmp)?;
        file.write_all(&bytes)?;
        file.sync_all()?;
        std::fs::rename(&tmp, path)?;
        // The rename is durable only once the directory entry is.
        if let Some(parent) = path.parent() {
            let dir = if parent.as_os_str().is_empty() {
                Path::new(".")
            } else {
                parent
            };
            std::fs::File::open(dir)?.sync_all()?;
        }
        Ok(())
    }

    fn fingerprint(&self) -> u64 {
        let map = self.map();
        map.values().fold(map.len() as u64, |acc, s| {
            acc.wrapping_add(s.cum.load(Ordering::Relaxed) as u64)
                .wrapping_add(s.samples().len() as u64)
        })
    }
}

/// At most `max` samples, always the first and the last, evenly spaced.
fn thin(samples: &[Sample], max: usize) -> Vec<Sample> {
    if samples.len() <= max {
        return samples.to_vec();
    }
    let last = samples.len() - 1;
    (0..max).map(|i| samples[i * last / (max - 1)]).collect()
}

type Loaded = (String, i64, Vec<Sample>);

fn decode(bytes: &[u8]) -> Result<(Option<String>, Vec<Loaded>), &'static str> {
    let (body, crc) = bytes
        .split_last_chunk::<4>()
        .map(|(body, crc)| (body, u32::from_le_bytes(*crc)))
        .ok_or("short")?;
    if crc32(body) != crc {
        return Err("checksum mismatch");
    }
    let (mut cursor, v2) = match body.strip_prefix(MAGIC.as_slice()) {
        Some(rest) => (rest, true),
        None => (
            body.strip_prefix(MAGIC_V1.as_slice()).ok_or("bad magic")?,
            false,
        ),
    };
    fn take<'a>(cursor: &mut &'a [u8], n: usize) -> Result<&'a [u8], &'static str> {
        if cursor.len() < n {
            return Err("truncated");
        }
        let (head, tail) = cursor.split_at(n);
        *cursor = tail;
        Ok(head)
    }
    fn int(cursor: &mut &[u8]) -> Result<i64, &'static str> {
        Ok(i64::from_le_bytes(
            take(cursor, 8)?.try_into().expect("8 bytes"),
        ))
    }
    let lineage = if v2 {
        let len = u16::from_le_bytes(take(&mut cursor, 2)?.try_into().expect("2 bytes"));
        let name =
            std::str::from_utf8(take(&mut cursor, usize::from(len))?).map_err(|_| "bad lineage")?;
        (!name.is_empty()).then(|| name.to_owned())
    } else {
        None
    };
    let count = u32::from_le_bytes(take(&mut cursor, 4)?.try_into().expect("4 bytes"));
    let mut out = Vec::new();
    for _ in 0..count {
        let len = u16::from_le_bytes(take(&mut cursor, 2)?.try_into().expect("2 bytes"));
        let id = std::str::from_utf8(take(&mut cursor, usize::from(len))?)
            .map_err(|_| "bad id")?
            .to_owned();
        let cum = int(&mut cursor)?;
        let n = u16::from_le_bytes(take(&mut cursor, 2)?.try_into().expect("2 bytes"));
        let mut samples = Vec::with_capacity(usize::from(n));
        for _ in 0..n {
            samples.push(Sample {
                ts: int(&mut cursor)?,
                cum: int(&mut cursor)?,
            });
        }
        if cum < 0 {
            return Err("negative spend");
        }
        out.push((id, cum, samples));
    }
    if !cursor.is_empty() {
        return Err("trailing bytes");
    }
    Ok((lineage, out))
}

/// The ledger task: every second samples the scopes, publishes the gauge and
/// writes the ledger when it changed.
pub fn spawn_ledger(
    runtime: Arc<Runtime>,
    path: std::path::PathBuf,
) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(1));
        interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            interval.tick().await;
            if let Err(err) = tick_and_persist(&runtime, &path).await {
                tracing::warn!(%err, path = %path.display(), "writing the budget ledger failed");
            }
        }
    })
}

/// One ledger round; also used for the final write at shutdown.
pub async fn tick_and_persist(runtime: &Arc<Runtime>, path: &Path) -> std::io::Result<()> {
    let guard = &runtime.budget;
    let changed = guard.tick(unix_now());
    runtime.metrics.budget_scopes(guard.tracked());
    let fingerprint = guard.fingerprint();
    let dirty = {
        let mut last = guard
            .last_fingerprint
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let dirty = changed || *last != fingerprint;
        *last = fingerprint;
        dirty
    };
    if !dirty {
        return Ok(());
    }
    let runtime = runtime.clone();
    let path = path.to_owned();
    tokio::task::spawn_blocking(move || runtime.budget.persist(&path))
        .await
        .map_err(std::io::Error::other)?
}

fn unix_now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_millis() as i64)
}

#[cfg(test)]
mod tests {
    use super::*;

    const T0: i64 = 1_000_000_000_000;
    const MONTH_END: i64 = T0 + 30 * 86_400_000;

    fn scope(id: &str, remaining: i64) -> BudgetScope {
        BudgetScope {
            id: id.into(),
            remaining_nano_usd: remaining,
            window_end_unix_ms: MONTH_END,
        }
    }

    /// A guard whose clock-independent pieces are driven by hand: scopes are
    /// created through `bind`, which stamps with the real clock, so tests pass
    /// explicit times to `tick` relative to the real now.
    fn now() -> i64 {
        clock::unix_ms()
    }

    fn bound(guard: &Guard, id: &str, remaining: i64, as_of: i64) -> BudgetRef {
        let mut s = scope(id, remaining);
        s.window_end_unix_ms = now() + 86_400_000;
        guard.bind(&s, as_of)
    }

    #[test]
    fn spend_accumulates_until_the_remaining_is_gone() {
        let guard = Guard::new();
        let r = bound(&guard, "team:a", 1_000, now());
        let refs = [r];
        assert!(exceeded(&refs).is_none());
        charge(&refs, 600);
        assert!(exceeded(&refs).is_none());
        charge(&refs, 399);
        assert!(exceeded(&refs).is_none());
        charge(&refs, 1);
        assert_eq!(exceeded(&refs).map(BudgetRef::kind), Some("team"));
    }

    #[test]
    fn keys_of_one_scope_share_the_counter_and_any_scope_rejects() {
        let guard = Guard::new();
        let a = [
            bound(&guard, "member:m", 500, now()),
            bound(&guard, "org:o", 10_000, now()),
        ];
        let b = [bound(&guard, "member:m", 500, now())];
        charge(&b, 500);
        assert_eq!(exceeded(&a).map(BudgetRef::kind), Some("member"));
        let other = [bound(&guard, "org:o", 10_000, now())];
        assert!(exceeded(&other).is_none());
    }

    #[test]
    fn zero_remaining_rejects_at_once() {
        let guard = Guard::new();
        let refs = [bound(&guard, "sa:x", 0, now())];
        assert_eq!(
            exceeded(&refs).map(BudgetRef::kind),
            Some("service_account")
        );
    }

    #[test]
    fn a_passed_window_is_ignored() {
        let guard = Guard::new();
        let mut s = scope("org:o", 10);
        s.window_end_unix_ms = now() - 1;
        let refs = [guard.bind(&s, now())];
        charge(&refs, 1_000);
        assert!(exceeded(&refs).is_none());
    }

    #[test]
    fn a_newer_as_of_drops_spend_the_control_plane_already_counted() {
        let guard = Guard::new();
        let counter = guard.scope("team:t", now());
        // History by hand: 400 by T0+1s, 700 by T0+10s, 900 by T0+20s.
        {
            let mut samples = counter.samples();
            *samples = vec![
                Sample { ts: T0, cum: 0 },
                Sample {
                    ts: T0 + 1_000,
                    cum: 400,
                },
                Sample {
                    ts: T0 + 10_000,
                    cum: 700,
                },
                Sample {
                    ts: T0 + 20_000,
                    cum: 900,
                },
            ];
        }
        counter.cum.store(900, Ordering::Relaxed);
        let ms = |t| t + REPORT_LAG_MS;
        // as_of right after the 700 sample: 700 was counted by the control
        // plane, only 200 is new.
        let next = guard.bind(&scope("team:t", 1_000), ms(T0 + 10_000));
        assert_eq!(next.baseline, 700);
        assert_eq!(counter.cum() - next.baseline, 200);
        // An older as_of keeps more.
        let older = guard.bind(&scope("team:t", 1_000), ms(T0 + 1_000));
        assert_eq!(older.baseline, 400);
        // Before any history: nothing is dropped.
        let first = guard.bind(&scope("team:t", 1_000), ms(T0 - 5_000));
        assert_eq!(first.baseline, 0);
        // Spend after the swap is counted on top, once.
        charge(std::slice::from_ref(&next), 50);
        assert_eq!(counter.cum() - next.baseline, 250);
    }

    #[test]
    fn undelivered_usage_keeps_the_cutoff_before_it() {
        let guard = Guard::new();
        let undelivered = Undelivered::new();
        guard.track_delivery(undelivered.clone());
        let counter = guard.scope("team:t", now());
        {
            let mut samples = counter.samples();
            *samples = vec![
                Sample { ts: T0, cum: 0 },
                Sample {
                    ts: T0 + 1_000,
                    cum: 400,
                },
                Sample {
                    ts: T0 + 60_000,
                    cum: 900,
                },
            ];
        }
        counter.cum.store(900, Ordering::Relaxed);
        let as_of = T0 + 120_000;
        // Everything delivered: only the lag margin is kept.
        assert_eq!(guard.bind(&scope("team:t", 1_000), as_of).baseline, 900);
        // An outage backlog from T0+2s is still in the spool: the 500 spent
        // since then is not inside the snapshot's `remaining` yet.
        undelivered.set(Some(T0 + 2_000));
        let backlog = guard.bind(&scope("team:t", 1_000), as_of);
        assert_eq!(backlog.baseline, 400);
        // Delivered again: the next snapshot drops it.
        undelivered.set(None);
        assert_eq!(guard.bind(&scope("team:t", 1_000), as_of).baseline, 900);
        // `lower` never raises a mark set by an older pending event.
        undelivered.set(Some(T0 + 2_000));
        undelivered.lower(T0 + 50_000);
        assert_eq!(undelivered.get(), T0 + 2_000);
    }

    #[test]
    fn rebinding_the_same_as_of_changes_nothing() {
        let guard = Guard::new();
        let a = bound(&guard, "team:t", 1_000, now());
        charge(std::slice::from_ref(&a), 300);
        guard.tick(now() + 1);
        let again = bound(&guard, "team:t", 1_000, a.baseline + REPORT_LAG_MS);
        assert_eq!(again.baseline, a.baseline);
    }

    #[test]
    fn the_sample_history_stays_bounded_and_ordered() {
        let guard = Guard::new();
        let counter = guard.scope("team:t", T0);
        for i in 1..=1_000_i64 {
            counter.cum.store(i, Ordering::Relaxed);
            counter.sample(T0 + i * 1_000);
        }
        let samples = counter.samples();
        assert!(samples.len() <= MAX_SAMPLES);
        assert!(samples
            .windows(2)
            .all(|w| w[0].ts < w[1].ts && w[0].cum < w[1].cum));
        assert_eq!(samples.last().unwrap().cum, 1_000);
        drop(samples);
        // Old lookups are coarse but never above the truth.
        assert!(counter.cum_at(T0 + 500_000) <= 500);
        assert_eq!(counter.cum_at(T0 + 2_000_000), 1_000);
    }

    #[test]
    fn unreferenced_scopes_are_forgotten_after_the_grace() {
        let guard = Guard::new();
        {
            let _held = guard.scope("team:keep", now());
            let _ = guard.scope("team:gone", now());
        }
        let held = guard.scope("team:held", now());
        assert_eq!(guard.tracked(), 3);
        guard.tick(now() + UNUSED_GRACE_MS + 1);
        assert_eq!(guard.tracked(), 1);
        drop(held);
    }

    #[test]
    fn the_ledger_round_trips() {
        let guard = Guard::new();
        let t0 = now();
        let refs = [
            bound(&guard, "team:t", 5_000, t0),
            bound(&guard, "sa:s", 5_000, t0),
        ];
        charge(&refs, 1_234);
        guard.tick(t0 + 1_000);
        charge(&refs[..1], 66);
        let bytes = guard.encode();

        let restored = Guard::new();
        assert_eq!(restored.restore(&bytes, now()), Ok(2));
        let team = restored.scope("team:t", now());
        assert_eq!(team.cum(), 1_300);
        assert_eq!(restored.scope("sa:s", now()).cum(), 1_234);
        // History survived: an older cutoff still finds the earlier sample.
        assert_eq!(team.cum_at(t0 + 1_000), 1_234);
        assert_eq!(team.cum_at(t0 + 999), 0);
    }

    #[test]
    fn a_corrupt_or_foreign_ledger_is_ignored() {
        let guard = Guard::new();
        let refs = [bound(&guard, "team:t", 5_000, now())];
        charge(&refs, 10);
        let good = guard.encode();
        for bad in [
            Vec::new(),
            b"garbage".to_vec(),
            good[..good.len() - 3].to_vec(),
            {
                let mut flipped = good.clone();
                flipped[14] ^= 0xff;
                flipped
            },
        ] {
            let fresh = Guard::new();
            assert!(fresh.restore(&bad, now()).is_err());
            assert_eq!(fresh.tracked(), 0);
        }
    }

    #[test]
    fn persist_is_atomic_and_load_reads_it_back() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("budget-ledger");
        let guard = Guard::new();
        let refs = [bound(&guard, "org:o", 5_000, now())];
        charge(&refs, 777);
        guard.persist(&path).unwrap();
        assert!(!path.with_extension("tmp").exists());
        let loaded = Guard::new();
        loaded.load(&path);
        assert_eq!(loaded.scope("org:o", now()).cum(), 777);
        // Corrupt content on disk is ignored.
        std::fs::write(&path, b"not a ledger").unwrap();
        let ignored = Guard::new();
        ignored.load(&path);
        assert_eq!(ignored.tracked(), 0);
    }

    #[test]
    fn a_restart_keeps_spend_charged_before_the_new_as_of() {
        // Spend 700 recorded and persisted; a restart with the same snapshot
        // (same as_of) still counts it against `remaining`.
        let guard = Guard::new();
        let as_of = now();
        let refs = [bound(&guard, "team:t", 1_000, as_of)];
        charge(&refs, 700);
        let bytes = guard.encode();
        let restarted = Guard::new();
        restarted.restore(&bytes, now()).unwrap();
        let again = bound(&restarted, "team:t", 1_000, as_of);
        assert!(exceeded(std::slice::from_ref(&again)).is_none());
        charge(std::slice::from_ref(&again), 300);
        assert!(exceeded(&[again]).is_some());
    }

    #[test]
    fn scope_kinds() {
        assert_eq!(kind_of("org:1"), "org");
        assert_eq!(kind_of("team:1"), "team");
        assert_eq!(kind_of("member:1"), "member");
        assert_eq!(kind_of("sa:1"), "service_account");
        assert_eq!(kind_of("key:1"), "other");
    }

    fn field(latest: i64, samples: &[(i64, i64)]) -> RemoteField {
        RemoteField {
            latest,
            samples: samples
                .iter()
                .map(|&(ts, cum)| Sample { ts, cum })
                .collect(),
        }
    }

    #[test]
    fn remote_fields_round_trip_and_reject_garbage() {
        let f = RemoteField::parse("900;1000:0,2000:400,3000:900").unwrap();
        assert_eq!(f, field(900, &[(1000, 0), (2000, 400), (3000, 900)]));
        assert!(RemoteField::parse("nonsense").is_none());
        assert!(RemoteField::parse("5;x:y").is_none());
        assert_eq!(RemoteField::parse("7;").unwrap(), field(7, &[]));
    }

    #[test]
    fn remote_spend_counts_only_what_followed_the_cutoff() {
        let f = field(900, &[(1000, 0), (2000, 400), (3000, 900)]);
        // Before the first sample: everything the history knows.
        assert_eq!(f.since(500), 900);
        // Floor lookup: the sample at or before the cutoff is the base, so
        // spend inside the sample interval over-counts, never under-counts.
        assert_eq!(f.since(2000), 500);
        assert_eq!(f.since(2999), 500);
        assert_eq!(f.since(3000), 0);
        assert_eq!(f.since(9999), 0);
        // A history that starts late falls back to its first sample.
        let late = field(900, &[(5000, 300)]);
        assert_eq!(late.since(1000), 600);
        // The sum over gateways; a field that went backwards counts zero.
        assert_eq!(
            remote_since(&[f, late, field(5, &[(0, 9)])], 2000),
            500 + 600
        );
    }

    #[test]
    fn the_remote_cell_follows_syncs_per_cutoff_and_clears() {
        let t = now();
        let history = format!(
            "600;{}:0,{}:400,{}:600",
            t - 7_200_000,
            t - 3_700_000,
            t - 1_000
        );
        let guard = Guard::new();
        // Cutoff an hour ago: the other gateway spent 200 since its 400 sample.
        let far = [bound(&guard, "team:u", 1_000, t - 3_600_000)];
        // Cutoff now: its 600 is already in the control plane's remaining.
        let near = [bound(&guard, "team:u", 1_000, t)];
        guard.apply_views(&[View {
            id: "team:u".into(),
            fields: vec![("o".into(), history)],
        }]);
        charge(&far, 799);
        assert!(exceeded(&far).is_none(), "799 + 200 < 1000");
        charge(&far, 1);
        assert!(exceeded(&far).is_some(), "800 + 200 >= 1000");
        // The other gateway's last sample is inside near's 3 s lag margin, so
        // its 200 still counts there: an over-count, never a miss.
        assert!(exceeded(&near).is_some());
        // Redis down: back to the local count.
        guard.clear_remote();
        assert!(exceeded(&far).is_none());
    }

    #[test]
    fn a_new_table_sees_the_remote_spend_already_read() {
        let guard = Guard::new();
        let _keep = bound(&guard, "team:t", 1_000, now());
        guard.apply_views(&[View {
            id: "team:t".into(),
            fields: vec![("o".into(), format!("500;{}:0", now() - 60_000))],
        }]);
        // Bound after the sync, with an older cutoff than any sample.
        let late = [bound(&guard, "team:t", 1_000, now() - 30_000)];
        charge(&late, 499);
        assert!(exceeded(&late).is_none());
        charge(&late, 1);
        assert!(exceeded(&late).is_some());
    }

    #[test]
    fn pending_sync_covers_referenced_open_scopes_and_writes_on_change() {
        let guard = Guard::new();
        assert!(guard.pending_sync(now()).is_empty());
        let refs = [bound(&guard, "team:t", 1_000, now())];
        let batch = guard.pending_sync(now());
        assert_eq!(batch.len(), 1);
        assert!(!batch[0].write, "nothing spent, nothing to publish");
        charge(&refs, 300);
        // Published before the ledger tick sampled it ...
        let early = guard.pending_sync(now());
        guard.mark_published(&early, now());
        assert!(!guard.pending_sync(now())[0].write);
        // ... so the new sample is published although `cum` did not move.
        assert!(guard.tick(now()));
        let batch = guard.pending_sync(now());
        assert!(batch[0].write);
        assert!(batch[0].value.starts_with("300;"), "{}", batch[0].value);
        assert!(RemoteField::parse(&batch[0].value).is_some());
        guard.mark_published(&batch, now());
        assert!(!guard.pending_sync(now())[0].write, "unchanged");
        charge(&refs, 1);
        assert!(guard.pending_sync(now())[0].write);
        // A passed window or no referencing table: not synced.
        assert!(guard.pending_sync(now() + 2 * 86_400_000).is_empty());
        drop(refs);
        assert!(guard.pending_sync(now()).is_empty());
    }

    #[test]
    fn the_lineage_survives_the_ledger_and_a_lost_ledger_gets_a_new_one() {
        let guard = Guard::new();
        let lineage = guard.lineage();
        let restored = Guard::new();
        assert_ne!(restored.lineage(), lineage);
        restored.restore(&guard.encode(), now()).unwrap();
        assert_eq!(restored.lineage(), lineage);
        // A v1 ledger has none and keeps the fresh one.
        let mut v1 = Vec::new();
        v1.extend_from_slice(MAGIC_V1);
        v1.extend_from_slice(&0u32.to_le_bytes());
        let crc = crc32(&v1);
        v1.extend_from_slice(&crc.to_le_bytes());
        let other = Guard::new();
        let own = other.lineage();
        other.restore(&v1, now()).unwrap();
        assert_eq!(other.lineage(), own);
    }
}
