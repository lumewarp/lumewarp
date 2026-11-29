//! Durable usage spool: at-least-once delivery of usage events across gateway
//! restarts and control-plane outages.
//!
//! The request path is untouched: `UsageSink::try_record` still does one
//! `try_send`. A writer task drains that queue into 64 MiB segment files, one
//! length-delimited `UsageEvent` frame at a time (`u32 payload length`, `u32
//! CRC32`, payload). Frames are fsynced per writer batch or every 100 ms,
//! whichever comes first. The reporter reads the frames back from disk and
//! advances an fsynced ACK offset only after the control plane accepted (or
//! rejected as invalid) the batch. Segments fully below the ACK are deleted.
//!
//! A crash may lose the last few milliseconds of events that were never
//! fsynced (the same window as the old in-memory queue), but every event the
//! writer published is reported again after a restart. Replayed events are
//! byte-identical to the original frames, so the control plane's
//! `(request_id, ts)` dedupe treats them as the same event.
//!
//! Layout under the spool directory:
//! - `seg-<20 digits>.spool`: segment files, ordered by sequence.
//! - `ack`: `LWSACK01 || seq (u64 LE) || offset (u64 LE) || crc32 (u32 LE)`.
//!   Written through `ack.tmp`, fsynced, renamed, and the directory fsynced.

use std::{
    io::{self, SeekFrom},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex, MutexGuard,
    },
    time::Duration,
};

use lumewarp_proto::usage::v1::UsageEvent;
use prost::Message;
use tokio::{
    fs::{self, File, OpenOptions},
    io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt},
    sync::{mpsc, oneshot, Notify},
    time::Instant as TokioInstant,
};

use crate::metrics::Metrics;

/// Default upper bound of the whole spool (`LUMEWARP_USAGE_SPOOL_MAX_BYTES`).
pub const DEFAULT_MAX_BYTES: u64 = 1024 * 1024 * 1024;
/// Segment size; a new segment starts before a frame would cross it.
pub const SEGMENT_BYTES: u64 = 64 * 1024 * 1024;

const SEGMENT_PREFIX: &str = "seg-";
const SEGMENT_SUFFIX: &str = ".spool";
const ACK_FILE: &str = "ack";
const ACK_TMP: &str = "ack.tmp";
const ACK_MAGIC: &[u8; 8] = b"LWSACK01";
const ACK_LEN: usize = 8 + 8 + 8 + 4;
const FRAME_HEADER: u64 = 8;
/// Larger than any valid `UsageEvent`; a frame with a longer length is corrupt.
const MAX_FRAME_BYTES: u64 = 16 * 1024 * 1024;
/// Events one writer batch drains before writing and fsyncing.
const WRITER_BATCH: usize = 500;
/// Fsync at least this often while events keep arriving.
const FLUSH_INTERVAL: Duration = Duration::from_millis(100);

/// Spool settings. `max_bytes = 0` means unlimited; `segment_bytes = 0` keeps
/// one growing segment (tests use this to exercise rotation cheaply).
#[derive(Clone, Debug)]
pub struct SpoolConfig {
    pub dir: PathBuf,
    pub max_bytes: u64,
    pub segment_bytes: u64,
}

/// Smallest segment a small `max_bytes` shrinks segments to.
const MIN_SEGMENT_BYTES: u64 = 64 * 1024;

impl SpoolConfig {
    /// A `max_bytes` below four segments shrinks the segments to a quarter of
    /// it: the writer's current segment is never deleted, so its ACKed bytes
    /// count against the cap until it rotates.
    pub fn new(dir: impl Into<PathBuf>, max_bytes: u64) -> Self {
        let segment_bytes = if max_bytes == 0 {
            SEGMENT_BYTES
        } else {
            (max_bytes / 4).clamp(MIN_SEGMENT_BYTES, SEGMENT_BYTES)
        };
        Self {
            dir: dir.into(),
            max_bytes,
            segment_bytes,
        }
    }
}

/// Byte position in the spool: `seq` names a segment, `offset` a frame boundary
/// within it. Always a frame boundary, never inside a frame.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Position {
    pub seq: u64,
    pub offset: u64,
}

/// Owns the spool writer task; `ReporterHandle::shutdown` stops it.
pub struct SpoolHandle {
    pub(crate) task: Option<tokio::task::JoinHandle<()>>,
    pub(crate) stop: Option<oneshot::Sender<TokioInstant>>,
}

/// Opens the spool and starts the writer. The caller keeps the returned
/// `SpoolReader` for the reporter and the handle for shutdown.
pub async fn spawn(
    config: SpoolConfig,
    events: mpsc::Receiver<UsageEvent>,
    metrics: Arc<Metrics>,
) -> io::Result<(SpoolReader, SpoolHandle)> {
    let (reader, writer) = Spool::open(config, metrics).await?.split();
    let (stop, stopped) = oneshot::channel();
    let task = tokio::spawn(writer.run(events, stopped));
    Ok((
        reader,
        SpoolHandle {
            task: Some(task),
            stop: Some(stop),
        },
    ))
}

/// Reads unACKed frames back in order for the reporter.
pub struct SpoolReader {
    shared: Arc<Shared>,
    /// Next frame to hand to the reporter; advanced ahead of the ACK file.
    position: Position,
    /// End position of the last frame handed to the reporter in the current
    /// batch (`take_end`). `None` after a commit.
    pending_end: Option<Position>,
    /// Cached file of `file_seq`; reopened when the reader crosses a segment.
    file: Option<(u64, File)>,
    metrics: Arc<Metrics>,
}

impl SpoolReader {
    /// Appends up to `max` events to `out`, waiting for the writer to publish
    /// more. Returns the number added; 0 only when the writer is closed and
    /// every published frame was read.
    pub async fn recv_many(&mut self, out: &mut Vec<UsageEvent>, max: usize) -> usize {
        if max == 0 {
            return 0;
        }
        loop {
            let n = self.fill(out, max).await;
            if n > 0 {
                return n;
            }
            if self.shared.closed.load(Ordering::Acquire) {
                return 0;
            }
            self.shared.notify.notified().await;
        }
    }

    /// One event if a complete published frame is already readable.
    pub async fn try_recv(&mut self) -> Option<UsageEvent> {
        let mut one = Vec::with_capacity(1);
        (self.fill(&mut one, 1).await > 0)
            .then(|| one.pop())
            .flatten()
    }

    /// Completion time of the next unread event, without consuming it. A
    /// corrupt frame in front of it is read (and counted) again later.
    pub async fn peek_timestamp(&mut self) -> Option<i64> {
        let (position, pending_end) = (self.position, self.pending_end);
        let mut one = Vec::with_capacity(1);
        self.fill(&mut one, 1).await;
        self.position = position;
        self.pending_end = pending_end;
        one.first().map(|event| event.timestamp_unix_ms)
    }

    /// End position of the last frame handed out since the last call. The
    /// reporter stores it with the batch and passes it to `commit`.
    pub fn take_end(&mut self) -> Option<Position> {
        self.pending_end.take()
    }

    /// Persists `end` as the ACK position, deletes fully acked segments and
    /// counts `rejected` poison-batch events. A failed ACK write is logged: a
    /// restart then replays the batch (at-least-once, deduped by the control
    /// plane), which is safer than losing it.
    pub async fn commit(&mut self, end: Position, rejected: usize) {
        self.position = end;
        self.pending_end = None;
        if let Err(err) = self.persist_ack(end).await {
            tracing::warn!(%err, "persisting the usage spool ACK failed; a restart may replay events");
        }
        if rejected > 0 {
            self.metrics
                .usage_spool_dropped_n("rejected", rejected as u64);
        }
        self.delete_before(end.seq).await;
    }

    async fn fill(&mut self, out: &mut Vec<UsageEvent>, max: usize) -> usize {
        let start = out.len();
        while out.len() - start < max {
            let Some((seq, path, len, next)) = self.segment_at(self.position.seq) else {
                break;
            };
            if seq > self.position.seq {
                // The ACK named a deleted segment (e.g. a crash between the ACK
                // and the deletion): resume at the first one still present.
                self.position = Position { seq, offset: 0 };
            }
            if self.position.offset >= len {
                match next {
                    Some(next) => {
                        self.position = Position {
                            seq: next,
                            offset: 0,
                        }
                    }
                    None => break,
                }
                continue;
            }
            if len - self.position.offset < FRAME_HEADER {
                // Durable bytes must end on a frame boundary; a short tail is
                // corruption (boot repair normally removed it).
                self.metrics.usage_spool_dropped_n("corrupt", 1);
                self.position = Position { seq, offset: len };
                self.pending_end = Some(self.position);
                continue;
            }
            if !matches!(&self.file, Some((cached, _)) if *cached == seq) {
                match File::open(&path).await {
                    Ok(file) => self.file = Some((seq, file)),
                    Err(err) => {
                        tracing::warn!(path = %path.display(), %err, "opening a usage spool segment failed");
                        self.metrics.usage_spool_dropped_n("corrupt", 1);
                        self.file = None;
                        self.position = Position {
                            seq: seq.saturating_add(1),
                            offset: 0,
                        };
                        self.pending_end = Some(self.position);
                        continue;
                    }
                }
            }
            let offset = self.position.offset;
            let mut header = [0u8; 8];
            let mut payload = Vec::new();
            let read: io::Result<Option<(u64, u32)>> = {
                let (_, file) = self.file.as_mut().expect("opened above");
                async {
                    file.seek(SeekFrom::Start(offset)).await?;
                    file.read_exact(&mut header).await?;
                    let plen = u32::from_le_bytes(header[..4].try_into().unwrap()) as u64;
                    let crc = u32::from_le_bytes(header[4..].try_into().unwrap());
                    if plen == 0 || plen > MAX_FRAME_BYTES || offset + FRAME_HEADER + plen > len {
                        return Ok(None);
                    }
                    payload.resize(plen as usize, 0);
                    file.read_exact(&mut payload).await?;
                    Ok(Some((plen, crc)))
                }
                .await
            };
            match read {
                Ok(Some((plen, crc))) => {
                    let end = Position {
                        seq,
                        offset: offset + FRAME_HEADER + plen,
                    };
                    if crc32(&payload) != crc {
                        tracing::warn!(seq, offset, "usage spool frame CRC mismatch");
                        self.metrics.usage_spool_dropped_n("corrupt", 1);
                        self.position = end;
                        self.pending_end = Some(end);
                        continue;
                    }
                    match UsageEvent::decode(&payload[..]) {
                        Ok(event) => {
                            out.push(event);
                            self.position = end;
                            self.pending_end = Some(end);
                        }
                        Err(err) => {
                            tracing::warn!(%err, seq, offset, "usage spool frame cannot be decoded");
                            self.metrics.usage_spool_dropped_n("corrupt", 1);
                            self.position = end;
                            self.pending_end = Some(end);
                        }
                    }
                }
                Ok(None) => {
                    // A frame that crosses the durable end (or an impossible
                    // length): the rest of this segment is unusable.
                    tracing::warn!(
                        seq,
                        offset,
                        "usage spool frame length is invalid; skipping the tail"
                    );
                    self.metrics.usage_spool_dropped_n("corrupt", 1);
                    self.position = Position { seq, offset: len };
                    self.pending_end = Some(self.position);
                    self.file = None;
                }
                Err(err) => {
                    tracing::warn!(%err, seq, offset, "reading a usage spool segment failed");
                    self.metrics.usage_spool_dropped_n("corrupt", 1);
                    self.file = None;
                    self.position = Position {
                        seq: seq.saturating_add(1),
                        offset: 0,
                    };
                    self.pending_end = Some(self.position);
                }
            }
        }
        out.len() - start
    }

    fn segment_at(&self, seq: u64) -> Option<(u64, PathBuf, u64, Option<u64>)> {
        let segments = lock(&self.shared.segments);
        let index = segments.iter().position(|s| s.seq >= seq)?;
        let segment = &segments[index];
        Some((
            segment.seq,
            segment.path.clone(),
            segment.len,
            segments.get(index + 1).map(|s| s.seq),
        ))
    }

    async fn persist_ack(&self, ack: Position) -> io::Result<()> {
        let bytes = encode_ack(ack);
        let tmp = self.shared.dir.join(ACK_TMP);
        let mut options = OpenOptions::new();
        options.write(true).create(true).truncate(true);
        #[cfg(unix)]
        options.mode(0o600);
        let mut file = options.open(&tmp).await?;
        file.write_all(&bytes).await?;
        file.sync_all().await?;
        fs::rename(&tmp, self.shared.dir.join(ACK_FILE)).await?;
        File::open(&self.shared.dir).await?.sync_all().await?;
        Ok(())
    }

    async fn delete_before(&mut self, seq: u64) {
        let removed = {
            let mut segments = lock(&self.shared.segments);
            let mut keep_from = segments
                .iter()
                .position(|s| s.seq >= seq)
                .unwrap_or(segments.len());
            // Never delete the segment the writer is appending to, even if a
            // ACK somehow points past it.
            if keep_from == segments.len() && !segments.is_empty() {
                keep_from -= 1;
            }
            segments.drain(..keep_from).collect::<Vec<_>>()
        };
        let mut freed = 0u64;
        for segment in removed {
            freed = freed.saturating_add(segment.len);
            if let Err(err) = fs::remove_file(&segment.path).await {
                if err.kind() != io::ErrorKind::NotFound {
                    tracing::warn!(path = %segment.path.display(), %err, "deleting an acked usage spool segment failed");
                }
            }
        }
        if freed > 0 {
            self.shared.total_bytes.fetch_sub(freed, Ordering::AcqRel);
        }
        self.file = None;
        self.publish_gauges();
    }

    fn publish_gauges(&self) {
        self.metrics
            .usage_spool_bytes(self.shared.total_bytes.load(Ordering::Acquire));
        self.metrics
            .usage_spool_segments(lock(&self.shared.segments).len());
    }
}

struct Spool {
    reader: SpoolReader,
    writer: SpoolWriter,
}

impl Spool {
    async fn open(config: SpoolConfig, metrics: Arc<Metrics>) -> io::Result<Self> {
        let cfg = config.clone();
        let opened = tokio::task::spawn_blocking(move || open_blocking(&cfg))
            .await
            .map_err(io::Error::other)??;
        if opened.corrupt > 0 {
            metrics.usage_spool_dropped_n("corrupt", opened.corrupt);
        }
        metrics.usage_spool_bytes(opened.total_bytes);
        metrics.usage_spool_segments(opened.segments.len());
        let shared = Arc::new(Shared {
            dir: config.dir.clone(),
            segments: Mutex::new(opened.segments),
            total_bytes: AtomicU64::new(opened.total_bytes),
            closed: AtomicBool::new(false),
            notify: Notify::new(),
            max_bytes: config.max_bytes,
            segment_bytes: config.segment_bytes,
        });
        let path = segment_path(&config.dir, opened.writer_seq);
        let file = OpenOptions::new().append(true).open(&path).await?;
        let reader = SpoolReader {
            shared: shared.clone(),
            position: Position {
                seq: opened.ack.seq,
                offset: opened.ack.offset,
            },
            pending_end: None,
            file: None,
            metrics: metrics.clone(),
        };
        let writer = SpoolWriter {
            shared,
            file,
            seq: opened.writer_seq,
            len: opened.writer_len,
            broken: false,
            batch: Vec::with_capacity(WRITER_BATCH),
            metrics,
        };
        Ok(Self { reader, writer })
    }

    fn split(self) -> (SpoolReader, SpoolWriter) {
        (self.reader, self.writer)
    }
}

struct SpoolWriter {
    shared: Arc<Shared>,
    file: File,
    seq: u64,
    /// Durable (or just appended) bytes in `file`; published after fsync.
    len: u64,
    /// `file` may hold a partial frame past `len` (a failed write could not be
    /// truncated): the next frame goes to a new segment.
    broken: bool,
    batch: Vec<UsageEvent>,
    metrics: Arc<Metrics>,
}

impl Drop for SpoolWriter {
    fn drop(&mut self) {
        self.shared.closed.store(true, Ordering::Release);
        self.shared.notify.notify_one();
    }
}

impl SpoolWriter {
    async fn run(
        mut self,
        mut events: mpsc::Receiver<UsageEvent>,
        stop: oneshot::Receiver<TokioInstant>,
    ) {
        let mut stop = Some(stop);
        let mut deadline: Option<TokioInstant> = None;
        let mut closed = false;
        loop {
            if deadline.is_none() && !closed {
                if self.batch.is_empty() {
                    tokio::select! {
                        n = events.recv_many(&mut self.batch, WRITER_BATCH) => closed = n == 0,
                        until = stop_deadline(&mut stop) => deadline = Some(until),
                    }
                }
                let flush_at = TokioInstant::now() + FLUSH_INTERVAL;
                while deadline.is_none() && !closed && self.batch.len() < WRITER_BATCH {
                    let room = WRITER_BATCH - self.batch.len();
                    tokio::select! {
                        n = events.recv_many(&mut self.batch, room) => closed = n == 0,
                        _ = tokio::time::sleep_until(flush_at) => break,
                        until = stop_deadline(&mut stop) => deadline = Some(until),
                    }
                }
            }
            if deadline.is_some() || closed {
                while self.batch.len() < WRITER_BATCH {
                    match events.try_recv() {
                        Ok(event) => self.batch.push(event),
                        Err(_) => break,
                    }
                }
            }
            if !self.batch.is_empty() {
                self.write_batch().await;
            }
            self.metrics.usage_queue_depth(events.len());
            if deadline.is_some_and(|until| TokioInstant::now() >= until)
                || deadline.is_some()
                || closed
            {
                break;
            }
        }
        // A sender racing with the last drain may still have one event; take it.
        while let Ok(event) = events.try_recv() {
            self.batch.push(event);
        }
        if !self.batch.is_empty() {
            self.write_batch().await;
        }
        if let Err(err) = self.file.sync_all().await {
            tracing::error!(%err, "usage spool final fsync failed");
        }
        self.shared.closed.store(true, Ordering::Release);
        self.shared.notify.notify_one();
        self.metrics.usage_queue_depth(0);
    }

    async fn write_batch(&mut self) {
        let mut events = std::mem::take(&mut self.batch);
        let mut full = 0u64;
        let mut corrupt = 0u64;
        // A failed rotation or truncate drops the rest of this batch; the next
        // batch tries again, so a transient ENOSPC/EMFILE never stops the spool.
        let mut skip_rest = false;
        for event in events.drain(..) {
            if skip_rest {
                full += 1;
                continue;
            }
            let Some(frame) = encode_frame(&event) else {
                corrupt += 1;
                continue;
            };
            let frame_len = frame.len() as u64;
            if self.shared.max_bytes > 0
                && self
                    .shared
                    .total_bytes
                    .load(Ordering::Acquire)
                    .saturating_add(frame_len)
                    > self.shared.max_bytes
            {
                full += 1;
                continue;
            }
            let needs_rotation = self.broken
                || (self.shared.segment_bytes > 0
                    && self.len > 0
                    && self.len.saturating_add(frame_len) > self.shared.segment_bytes);
            if needs_rotation && !self.rotate().await {
                skip_rest = true;
                full += 1;
                continue;
            }
            match self.file.write_all(&frame).await {
                Ok(()) => {
                    self.len += frame_len;
                    self.shared
                        .total_bytes
                        .fetch_add(frame_len, Ordering::AcqRel);
                }
                Err(err) => {
                    tracing::error!(%err, "usage spool write failed; dropping the batch tail");
                    full += 1;
                    if self.truncate_after_error().await.is_err() {
                        self.broken = true;
                    }
                    skip_rest = true;
                }
            }
        }
        self.batch = events;
        if full > 0 {
            self.metrics.usage_spool_dropped_n("full", full);
        }
        if corrupt > 0 {
            self.metrics.usage_spool_dropped_n("corrupt", corrupt);
        }
        if let Err(err) = self.file.sync_all().await {
            // The bytes are in the file; publishing lets the reporter send
            // them. A crash before the OS writes them back can lose this
            // batch, which is no worse than the old in-memory queue.
            tracing::error!(%err, "usage spool fsync failed");
        }
        self.publish();
    }

    async fn rotate(&mut self) -> bool {
        if let Err(err) = self.file.sync_all().await {
            tracing::error!(%err, "usage spool fsync before rotation failed");
            // A broken segment is abandoned anyway; its frames up to `len`
            // were fsynced by an earlier batch or are lost like any unsynced
            // tail.
            if !self.broken {
                return false;
            }
        }
        self.publish();
        let seq = self.seq.saturating_add(1);
        let path = segment_path(&self.shared.dir, seq);
        match create_segment_async(&path).await {
            Ok(file) => {
                {
                    let mut segments = lock(&self.shared.segments);
                    segments.push(Segment { seq, path, len: 0 });
                }
                self.file = file;
                self.seq = seq;
                self.len = 0;
                self.broken = false;
                self.shared.notify.notify_one();
                self.metrics
                    .usage_spool_segments(lock(&self.shared.segments).len());
                true
            }
            Err(err) => {
                tracing::error!(path = %path.display(), %err, "creating a usage spool segment failed");
                false
            }
        }
    }

    async fn truncate_after_error(&mut self) -> io::Result<()> {
        self.file.set_len(self.len).await?;
        self.file.seek(SeekFrom::Start(self.len)).await?;
        Ok(())
    }

    fn publish(&self) {
        {
            let mut segments = lock(&self.shared.segments);
            if let Some(last) = segments.last_mut() {
                if last.seq == self.seq {
                    last.len = self.len;
                }
            }
        }
        self.shared.notify.notify_one();
        self.metrics
            .usage_spool_bytes(self.shared.total_bytes.load(Ordering::Acquire));
        self.metrics
            .usage_spool_segments(lock(&self.shared.segments).len());
    }
}

struct Shared {
    dir: PathBuf,
    segments: Mutex<Vec<Segment>>,
    total_bytes: AtomicU64,
    /// Set when the writer stopped or panicked; the reader returns 0 after the
    /// last published frame.
    closed: AtomicBool,
    notify: Notify,
    max_bytes: u64,
    segment_bytes: u64,
}

#[derive(Clone, Debug)]
struct Segment {
    seq: u64,
    path: PathBuf,
    len: u64,
}

#[derive(Clone, Copy, Debug)]
struct Ack {
    seq: u64,
    offset: u64,
}

struct Opened {
    segments: Vec<Segment>,
    ack: Ack,
    writer_seq: u64,
    writer_len: u64,
    total_bytes: u64,
    corrupt: u64,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn segment_path(dir: &Path, seq: u64) -> PathBuf {
    dir.join(format!("{SEGMENT_PREFIX}{seq:020}{SEGMENT_SUFFIX}"))
}

fn parse_segment_name(name: &str) -> Option<u64> {
    name.strip_prefix(SEGMENT_PREFIX)?
        .strip_suffix(SEGMENT_SUFFIX)?
        .parse()
        .ok()
}

fn list_segments(dir: &Path) -> io::Result<Vec<Segment>> {
    let mut segments = Vec::new();
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry.file_name();
        let Some(seq) = name.to_str().and_then(parse_segment_name) else {
            continue;
        };
        segments.push(Segment {
            seq,
            path: entry.path(),
            len: entry.metadata()?.len(),
        });
    }
    segments.sort_by_key(|s| s.seq);
    Ok(segments)
}

fn create_dir(dir: &Path) -> io::Result<()> {
    // The spool usually lives under the state dir, whose own 0700 mode is part
    // of the gateway's contract. `DirBuilder::mode` applies to every directory
    // this call creates, so creating the spool first cannot widen the state
    // dir before the snapshot store does.
    let mut builder = std::fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(dir)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
    }
    Ok(())
}

fn create_segment_file(path: &Path) -> io::Result<()> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.open(path)?;
    Ok(())
}

async fn create_segment_async(path: &Path) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    options.mode(0o600);
    options.open(path).await
}

fn open_blocking(config: &SpoolConfig) -> io::Result<Opened> {
    create_dir(&config.dir)?;
    let mut segments = list_segments(&config.dir)?;
    let mut corrupt = 0u64;
    if let Some(last) = segments.last_mut() {
        let (valid, bad) = repair_segment(&last.path)?;
        last.len = valid;
        corrupt = corrupt.saturating_add(bad);
    }
    let mut ack = read_ack(&config.dir)?.unwrap_or_else(|| Ack {
        seq: segments.first().map_or(0, |s| s.seq),
        offset: 0,
    });

    // Segments fully below the ACK are done; a crash may have left them.
    let keep_from = segments
        .iter()
        .position(|s| s.seq >= ack.seq)
        .unwrap_or(segments.len());
    for segment in segments.drain(..keep_from) {
        if let Err(err) = std::fs::remove_file(&segment.path) {
            if err.kind() != io::ErrorKind::NotFound {
                tracing::warn!(path = %segment.path.display(), %err, "removing an acked usage spool segment failed");
            }
        }
    }

    // Clamp the ACK to the segments that exist.
    if let Some(first) = segments.first() {
        if ack.seq < first.seq {
            ack = Ack {
                seq: first.seq,
                offset: 0,
            };
        }
    }
    if let Some(segment) = segments.iter().find(|s| s.seq == ack.seq) {
        ack.offset = ack.offset.min(segment.len);
    } else if let Some(next) = segments.iter().find(|s| s.seq > ack.seq) {
        ack = Ack {
            seq: next.seq,
            offset: 0,
        };
    }

    // Pick the segment the writer appends to. Rotate a full last segment so a
    // single frame never straddles two files.
    let writer_seq = match segments.last() {
        Some(last) if ack.seq <= last.seq => {
            if config.segment_bytes > 0 && last.len >= config.segment_bytes {
                last.seq.saturating_add(1)
            } else {
                last.seq
            }
        }
        _ => ack.seq,
    };
    let path = segment_path(&config.dir, writer_seq);
    if !path.exists() {
        create_segment_file(&path)?;
    }
    if !segments.iter().any(|s| s.seq == writer_seq) {
        segments.push(Segment {
            seq: writer_seq,
            path: path.clone(),
            len: std::fs::metadata(&path)?.len(),
        });
        segments.sort_by_key(|s| s.seq);
    }
    let writer_len = segments
        .iter()
        .find(|s| s.seq == writer_seq)
        .map_or(0, |s| s.len);
    if let Some(segment) = segments.iter().find(|s| s.seq == ack.seq) {
        ack.offset = ack.offset.min(segment.len);
    }
    let total_bytes = segments.iter().map(|s| s.len).sum();
    Ok(Opened {
        segments,
        ack,
        writer_seq,
        writer_len,
        total_bytes,
        corrupt,
    })
}

/// Scans the newest segment and truncates the first incomplete/CRC-bad frame,
/// returning the valid length and how many corrupt frames were removed.
fn repair_segment(path: &Path) -> io::Result<(u64, u64)> {
    use std::io::{Read, Seek, Write};

    let mut file = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)?;
    let total = file.metadata()?.len();
    let mut offset = 0u64;
    let mut corrupt = 0u64;
    let mut header = [0u8; 8];
    let mut payload = Vec::new();
    while offset < total {
        if total - offset < FRAME_HEADER {
            corrupt += 1;
            break;
        }
        file.seek(SeekFrom::Start(offset))?;
        file.read_exact(&mut header)?;
        let plen = u32::from_le_bytes(header[..4].try_into().unwrap()) as u64;
        let crc = u32::from_le_bytes(header[4..].try_into().unwrap());
        if plen == 0 || plen > MAX_FRAME_BYTES || offset + FRAME_HEADER + plen > total {
            corrupt += 1;
            break;
        }
        payload.resize(plen as usize, 0);
        file.read_exact(&mut payload)?;
        if crc32(&payload) != crc {
            corrupt += 1;
            break;
        }
        offset += FRAME_HEADER + plen;
    }
    if offset != total {
        file.set_len(offset)?;
        file.flush()?;
        file.sync_all()?;
    }
    Ok((offset, corrupt))
}

fn read_ack(dir: &Path) -> io::Result<Option<Ack>> {
    match std::fs::read(dir.join(ACK_FILE)) {
        Ok(bytes) => {
            let ack = decode_ack(&bytes);
            if ack.is_none() {
                tracing::warn!("usage spool ACK file is corrupt; replaying from the first segment");
            }
            Ok(ack)
        }
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(err),
    }
}

fn encode_ack(ack: Position) -> [u8; ACK_LEN] {
    let mut bytes = [0u8; ACK_LEN];
    bytes[..8].copy_from_slice(ACK_MAGIC);
    bytes[8..16].copy_from_slice(&ack.seq.to_le_bytes());
    bytes[16..24].copy_from_slice(&ack.offset.to_le_bytes());
    let crc = crc32(&bytes[8..24]);
    bytes[24..].copy_from_slice(&crc.to_le_bytes());
    bytes
}

fn decode_ack(bytes: &[u8]) -> Option<Ack> {
    if bytes.len() != ACK_LEN || &bytes[..8] != ACK_MAGIC {
        return None;
    }
    let seq = u64::from_le_bytes(bytes[8..16].try_into().ok()?);
    let offset = u64::from_le_bytes(bytes[16..24].try_into().ok()?);
    let crc = u32::from_le_bytes(bytes[24..28].try_into().ok()?);
    (crc32(&bytes[8..24]) == crc).then_some(Ack { seq, offset })
}

fn encode_frame(event: &UsageEvent) -> Option<Vec<u8>> {
    let payload = event.encode_to_vec();
    if payload.len() as u64 > MAX_FRAME_BYTES {
        return None;
    }
    let mut frame = Vec::with_capacity(8 + payload.len());
    frame.extend_from_slice(&(payload.len() as u32).to_le_bytes());
    frame.extend_from_slice(&crc32(&payload).to_le_bytes());
    frame.extend_from_slice(&payload);
    Some(frame)
}

/// CRC-32 (IEEE 802.3), the polynomial used by `crc32fast`.
pub(crate) fn crc32(data: &[u8]) -> u32 {
    let mut crc = !0u32;
    for &byte in data {
        crc ^= u32::from(byte);
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

async fn stop_deadline(stop: &mut Option<oneshot::Receiver<TokioInstant>>) -> TokioInstant {
    if let Some(receiver) = stop {
        let result = receiver.await;
        *stop = None;
        if let Ok(until) = result {
            return until;
        }
    }
    std::future::pending().await
}

#[cfg(test)]
mod tests {
    use std::path::Path;

    use tokio::sync::mpsc;

    use super::*;
    use crate::runtime::InFlightRegistry;

    fn metrics() -> Arc<Metrics> {
        Arc::new(Metrics::new())
    }

    fn metric(metrics: &Metrics, line: &str) -> bool {
        metrics
            .encode(&InFlightRegistry::default())
            .unwrap()
            .contains(line)
    }

    fn event(id: &str) -> UsageEvent {
        UsageEvent {
            request_id: id.into(),
            timestamp_unix_ms: 1_700_000_000_000,
            key_id: "k1".into(),
            team_id: "t1".into(),
            requested: "public".into(),
            model: "d".into(),
            endpoint: "chat_completions".into(),
            status: 200,
            prompt_tokens: 5,
            completion_tokens: 3,
            duration_ms: 7,
            usage_state: 2,
            outcome: 1,
            ..Default::default()
        }
    }

    fn sized_event(id: &str, bytes: usize) -> UsageEvent {
        UsageEvent {
            requested: "x".repeat(bytes),
            ..event(id)
        }
    }

    fn config(dir: &Path, max_bytes: u64, segment_bytes: u64) -> SpoolConfig {
        SpoolConfig {
            dir: dir.to_path_buf(),
            max_bytes,
            segment_bytes,
        }
    }

    async fn send(events: &mpsc::Sender<UsageEvent>, values: &[UsageEvent]) {
        for value in values {
            events.send(value.clone()).await.unwrap();
        }
    }

    async fn read(reader: &mut SpoolReader, count: usize) -> Vec<UsageEvent> {
        let mut out = Vec::new();
        while out.len() < count {
            let n = reader.recv_many(&mut out, count).await;
            assert!(n > 0, "spool closed with {} of {count} events", out.len());
        }
        out
    }

    #[test]
    fn crc32_known_vector() {
        assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
        assert_eq!(crc32(b""), 0);
    }

    #[tokio::test]
    async fn roundtrip_and_partial_ack_replays_the_tail() {
        let dir = tempfile::tempdir().unwrap();
        let metrics = metrics();
        let (tx, rx) = mpsc::channel(16);
        let (mut reader, handle) = spawn(config(dir.path(), 1 << 20, 1 << 20), rx, metrics.clone())
            .await
            .unwrap();
        let first = vec![event("a"), event("b")];
        send(&tx, &first).await;
        assert_eq!(read(&mut reader, 2).await, first);
        let end = reader.take_end().unwrap();
        reader.commit(end, 0).await;

        let tail = event("c");
        send(&tx, std::slice::from_ref(&tail)).await;
        assert_eq!(read(&mut reader, 1).await, vec![tail.clone()]);
        // Leave it unACKed and simulate a crash.
        drop(reader);
        handle.task.unwrap().abort();
        drop(tx);

        let (mut reader, writer) = Spool::open(config(dir.path(), 1 << 20, 1 << 20), metrics)
            .await
            .unwrap()
            .split();
        drop(writer);
        let replay = read(&mut reader, 1).await;
        assert_eq!(replay.len(), 1);
        assert_eq!(replay[0], tail);
        assert_eq!(
            replay[0].encode_to_vec(),
            tail.encode_to_vec(),
            "replayed frames are byte-identical"
        );
    }

    #[tokio::test]
    async fn crash_without_ack_replays_everything() {
        let dir = tempfile::tempdir().unwrap();
        let metrics = metrics();
        let (tx, rx) = mpsc::channel(16);
        let (mut reader, handle) = spawn(config(dir.path(), 1 << 20, 1 << 20), rx, metrics.clone())
            .await
            .unwrap();
        let values = vec![event("a"), event("b"), event("c")];
        send(&tx, &values).await;
        assert_eq!(read(&mut reader, 3).await, values);
        drop(reader);
        handle.task.unwrap().abort();
        drop(tx);

        let (mut reader, writer) = Spool::open(config(dir.path(), 1 << 20, 1 << 20), metrics)
            .await
            .unwrap()
            .split();
        drop(writer);
        assert_eq!(read(&mut reader, 3).await, values);
    }

    #[tokio::test]
    async fn corrupt_tail_is_truncated_and_counted() {
        let dir = tempfile::tempdir().unwrap();
        let metrics = metrics();
        let (tx, rx) = mpsc::channel(16);
        let (mut reader, handle) = spawn(config(dir.path(), 1 << 20, 1 << 20), rx, metrics.clone())
            .await
            .unwrap();
        let values = vec![event("a"), event("b")];
        send(&tx, &values).await;
        assert_eq!(read(&mut reader, 2).await, values);
        drop(reader);
        handle.task.unwrap().abort();
        drop(tx);

        let segment = std::fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|entry| {
                let entry = entry.unwrap();
                entry
                    .file_name()
                    .to_str()
                    .and_then(parse_segment_name)
                    .map(|_| entry.path())
            })
            .next()
            .unwrap();
        let len = std::fs::metadata(&segment).unwrap().len();
        std::fs::OpenOptions::new()
            .write(true)
            .open(&segment)
            .unwrap()
            .set_len(len - 4)
            .unwrap();

        let (mut reader, writer) =
            Spool::open(config(dir.path(), 1 << 20, 1 << 20), metrics.clone())
                .await
                .unwrap()
                .split();
        drop(writer);
        let replay = read(&mut reader, 1).await;
        assert_eq!(replay, vec![values[0].clone()]);
        assert!(
            metric(
                &metrics,
                "lumewarp_usage_spool_dropped_total{reason=\"corrupt\"} 1"
            ),
            "{}",
            metrics.encode(&InFlightRegistry::default()).unwrap()
        );
    }

    #[tokio::test]
    async fn ack_file_corrupt_replays_from_the_start() {
        let dir = tempfile::tempdir().unwrap();
        let metrics = metrics();
        let (tx, rx) = mpsc::channel(16);
        let (mut reader, handle) = spawn(config(dir.path(), 1 << 20, 1 << 20), rx, metrics.clone())
            .await
            .unwrap();
        let values = vec![event("a"), event("b")];
        send(&tx, &values).await;
        let mut out = Vec::new();
        reader.recv_many(&mut out, 1).await;
        let end = reader.take_end().unwrap();
        reader.commit(end, 0).await;
        drop(reader);
        handle.task.unwrap().abort();
        drop(tx);

        std::fs::write(dir.path().join(ACK_FILE), b"not-an-ack").unwrap();
        let (mut reader, writer) = Spool::open(config(dir.path(), 1 << 20, 1 << 20), metrics)
            .await
            .unwrap()
            .split();
        drop(writer);
        assert_eq!(read(&mut reader, 2).await, values);
    }

    #[tokio::test]
    async fn rotation_crosses_segments_and_deletes_acked_ones() {
        let dir = tempfile::tempdir().unwrap();
        let metrics = metrics();
        let (tx, rx) = mpsc::channel(32);
        let (mut reader, handle) = spawn(config(dir.path(), 1 << 20, 80), rx, metrics.clone())
            .await
            .unwrap();
        let values: Vec<_> = (0..8).map(|i| sized_event(&format!("e{i}"), 40)).collect();
        send(&tx, &values).await;
        assert_eq!(read(&mut reader, values.len()).await, values);
        let end = reader.take_end().unwrap();
        assert!(end.seq > 0, "the test must cross a segment boundary");
        reader.commit(end, 0).await;
        handle.task.unwrap().abort();
        drop(tx);

        let files: Vec<_> = std::fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|entry| entry.ok())
            .filter(|entry| {
                entry
                    .file_name()
                    .to_str()
                    .is_some_and(|name| parse_segment_name(name).is_some())
            })
            .collect();
        assert!(
            files.iter().all(|entry| {
                entry
                    .file_name()
                    .to_str()
                    .and_then(parse_segment_name)
                    .is_some_and(|seq| seq >= end.seq)
            }),
            "acked segments are gone"
        );
        assert!(
            files.iter().any(
                |entry| entry.file_name().to_str().and_then(parse_segment_name) == Some(end.seq)
            ),
            "the active segment is kept"
        );
    }

    #[tokio::test]
    async fn max_bytes_drops_newest_and_counts_full() {
        let dir = tempfile::tempdir().unwrap();
        let metrics = metrics();
        let (tx, rx) = mpsc::channel(32);
        let (mut reader, handle) = spawn(config(dir.path(), 200, 1 << 20), rx, metrics.clone())
            .await
            .unwrap();
        let values: Vec<_> = (0..10).map(|i| sized_event(&format!("e{i}"), 60)).collect();
        send(&tx, &values).await;
        // Closing the producer lets the writer seal the tail and the reader
        // stop at the last written frame.
        drop(tx);
        let mut out = Vec::new();
        // Read whatever made it; the rest was dropped as newest.
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                let n = reader.recv_many(&mut out, 10).await;
                if n == 0 || out.len() >= 2 {
                    break;
                }
            }
        })
        .await
        .unwrap();
        handle.task.unwrap().abort();
        assert!(out.len() < values.len(), "some events must be dropped");
        let text = metrics.encode(&InFlightRegistry::default()).unwrap();
        assert!(
            text.contains("lumewarp_usage_spool_dropped_total{reason=\"full\"}"),
            "{text}"
        );
        assert!(
            !text.contains("lumewarp_usage_spool_dropped_total{reason=\"full\"} 0"),
            "{text}"
        );
        let bytes: u64 = std::fs::read_dir(dir.path())
            .unwrap()
            .filter_map(|entry| {
                let entry = entry.unwrap();
                entry
                    .file_name()
                    .to_str()
                    .is_some_and(|name| parse_segment_name(name).is_some())
                    .then(|| entry.metadata().unwrap().len())
            })
            .sum();
        assert!(bytes <= 200, "spool grew to {bytes} bytes");
    }

    #[test]
    fn a_small_cap_shrinks_the_segments() {
        assert_eq!(SpoolConfig::new("d", 0).segment_bytes, SEGMENT_BYTES);
        assert_eq!(SpoolConfig::new("d", 1 << 40).segment_bytes, SEGMENT_BYTES);
        assert_eq!(
            SpoolConfig::new("d", 10 << 20).segment_bytes,
            (10 << 20) / 4
        );
        assert_eq!(SpoolConfig::new("d", 1000).segment_bytes, MIN_SEGMENT_BYTES);
    }

    #[tokio::test]
    async fn acked_events_never_fill_a_cap_below_one_default_segment() {
        let dir = tempfile::tempdir().unwrap();
        let metrics = metrics();
        let (tx, rx) = mpsc::channel(32);
        let (mut reader, handle) = spawn(
            SpoolConfig::new(dir.path(), 256 * 1024),
            rx,
            metrics.clone(),
        )
        .await
        .unwrap();
        // 1 MiB of usage through a 256 KiB cap, ACKed batch by batch.
        for batch in 0..20 {
            let values: Vec<_> = (0..10)
                .map(|i| sized_event(&format!("e{batch}-{i}"), 5000))
                .collect();
            send(&tx, &values).await;
            assert_eq!(read(&mut reader, values.len()).await, values);
            let end = reader.take_end().unwrap();
            reader.commit(end, 0).await;
        }
        drop(tx);
        handle.task.unwrap().abort();
        let text = metrics.encode(&InFlightRegistry::default()).unwrap();
        let full = "lumewarp_usage_spool_dropped_total{reason=\"full\"}";
        assert!(
            text.lines()
                .filter(|line| line.starts_with(full))
                .all(|line| line.ends_with(" 0")),
            "{text}"
        );
    }

    #[test]
    fn ack_roundtrip_and_crc() {
        let ack = Ack {
            seq: 7,
            offset: 123,
        };
        let bytes = encode_ack(Position {
            seq: ack.seq,
            offset: ack.offset,
        });
        assert_eq!(
            decode_ack(&bytes).map(|a| (a.seq, a.offset)),
            Some((7, 123))
        );
        let mut corrupt = bytes;
        corrupt[10] ^= 1;
        assert!(decode_ack(&corrupt).is_none());
    }
}
