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
//! rejects slightly early; the alternative is spend that nobody counts.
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
//! # For a cross-gateway sync
//!
//! [`Scope::cum`] is the local counter, [`Scope::id`] its name, and
//! [`Guard::scopes`] lists them; a sync task can publish `cum - baseline`
//! per scope and fold the other gateways' spend into a second atomic that
//! [`BudgetRef::exceeded`] adds.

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
/// Samples kept per scope in memory.
const MAX_SAMPLES: usize = 128;
/// Samples written per scope to the ledger.
const PERSISTED_SAMPLES: usize = 32;
/// History older than this is dropped (a budget window is one month).
const RETAIN_MS: i64 = 40 * 24 * 3_600_000;
/// An unreferenced scope is forgotten after this long.
const UNUSED_GRACE_MS: i64 = 10 * 60_000;
const MAGIC: &[u8; 8] = b"LWBGL001";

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
}

impl Scope {
    fn new(id: Arc<str>, cum: i64, samples: Vec<Sample>, now: i64) -> Self {
        Self {
            id,
            cum: AtomicI64::new(cum),
            samples: Mutex::new(samples),
            touched: AtomicI64::new(now),
        }
    }

    #[allow(dead_code)] // for the cross-gateway sync
    pub fn id(&self) -> &str {
        &self.id
    }

    /// Everything charged to this scope by this process (and its predecessors
    /// through the ledger).
    #[allow(dead_code)] // for the cross-gateway sync
    pub fn cum(&self) -> i64 {
        self.cum.load(Ordering::Relaxed)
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
            && self.scope.cum.load(Ordering::Relaxed) - self.baseline >= self.remaining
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
}

impl Guard {
    pub fn new() -> Self {
        Self {
            scopes: Mutex::new(HashMap::new()),
            last_fingerprint: Mutex::new(0),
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
        BudgetRef {
            baseline: counter.cum_at(as_of_unix_ms.saturating_sub(REPORT_LAG_MS)),
            scope: counter,
            remaining: scope.remaining_nano_usd.max(0),
            window_end_ms: scope.window_end_unix_ms,
            kind: kind_of(&scope.id),
        }
    }

    /// Every tracked scope.
    #[allow(dead_code)] // for the cross-gateway sync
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
        let loaded = decode(bytes)?;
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

    /// Writes the ledger atomically (temp file, fsync, rename).
    pub fn persist(&self, path: &Path) -> std::io::Result<()> {
        use std::io::Write;
        let bytes = self.encode();
        let tmp = path.with_extension("tmp");
        let mut file = std::fs::File::create(&tmp)?;
        file.write_all(&bytes)?;
        file.sync_all()?;
        std::fs::rename(&tmp, path)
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

fn decode(bytes: &[u8]) -> Result<Vec<Loaded>, &'static str> {
    let (body, crc) = bytes
        .split_last_chunk::<4>()
        .map(|(body, crc)| (body, u32::from_le_bytes(*crc)))
        .ok_or("short")?;
    if crc32(body) != crc {
        return Err("checksum mismatch");
    }
    let mut cursor = body.strip_prefix(MAGIC.as_slice()).ok_or("bad magic")?;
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
    Ok(out)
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
}
