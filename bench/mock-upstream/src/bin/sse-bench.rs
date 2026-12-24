//! Concurrent SSE load client for long-lived streams.
//!
//! Streams can be opened gradually (`--ramp-secs`), held at a fixed
//! concurrency (`--hold-secs`) and spread over several gateway URLs and source
//! addresses, which is what makes tens of thousands of concurrent streams fit
//! in one machine's loopback port range.

use clap::{Parser, ValueEnum};
use futures_util::StreamExt;
use hdrhistogram::Histogram;
use serde_json::{json, Value};
use std::{
    net::IpAddr,
    path::PathBuf,
    sync::{
        atomic::{AtomicU32, AtomicU64, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, ValueEnum)]
enum Endpoint {
    Chat,
    Completions,
    /// Anthropic Messages (`/v1/messages`): content is a `content_block_delta`
    /// with non-empty `delta.text`, the end is the `message_stop` event.
    Messages,
}

/// What one SSE `data:` payload means for the stream it belongs to.
#[derive(Debug, PartialEq, Eq)]
enum Frame {
    /// A non-empty content token (the TTFT moment on its first occurrence).
    Content,
    /// The end of the stream: `[DONE]` (OpenAI) or `message_stop` (Anthropic).
    Done,
    Other,
}

fn classify(endpoint: Endpoint, data: &str) -> Result<Frame, ErrorKind> {
    if endpoint != Endpoint::Messages && data == "[DONE]" {
        return Ok(Frame::Done);
    }
    let value: Value = serde_json::from_str(data).map_err(|_| ErrorKind::Body)?;
    if endpoint == Endpoint::Messages {
        let kind = value
            .get("type")
            .and_then(Value::as_str)
            .ok_or(ErrorKind::Body)?;
        return Ok(match kind {
            "message_stop" => Frame::Done,
            "error" => return Err(ErrorKind::Body),
            "content_block_delta"
                if value
                    .pointer("/delta/text")
                    .and_then(Value::as_str)
                    .is_some_and(|text| !text.is_empty()) =>
            {
                Frame::Content
            }
            _ => Frame::Other,
        });
    }
    let choices = value
        .get("choices")
        .and_then(Value::as_array)
        .ok_or(ErrorKind::Body)?;
    let content = choices.iter().any(|choice| {
        choice
            .pointer("/delta/content")
            .or_else(|| choice.get("text"))
            .and_then(Value::as_str)
            .is_some_and(|text| !text.is_empty())
    });
    Ok(if content {
        Frame::Content
    } else {
        Frame::Other
    })
}

#[derive(Parser)]
struct Options {
    /// Endpoint URL; repeat the flag to spread streams round-robin over several
    /// gateways (a server root, a `/v1` base or a complete endpoint each).
    #[arg(long, required = true)]
    url: Vec<String>,
    #[arg(long, default_value = "mock")]
    model: String,
    #[arg(long)]
    api_key: Option<String>,
    #[arg(long, default_value_t = 1, value_parser = clap::value_parser!(u32).range(1..))]
    concurrency: u32,
    /// Source addresses for outgoing connections (repeatable). One client is
    /// built per address and slots are spread across them.
    #[arg(long)]
    source_ip: Vec<IpAddr>,
    /// Open streams linearly from zero to `--concurrency` over this many
    /// seconds. Zero opens them all at once.
    #[arg(long, default_value_t = 0)]
    ramp_secs: u64,
    /// Keep `--concurrency` streams open for this many seconds after the ramp;
    /// a stream that ends is re-opened while the window lasts. In-flight
    /// streams drain afterwards.
    #[arg(long, conflicts_with_all = ["duration_secs", "requests"])]
    hold_secs: Option<u64>,
    /// Limit when requests start; in-flight requests drain. Conflicts with
    /// `--hold-secs`.
    #[arg(long, conflicts_with = "requests", required_unless_present_any = ["requests", "hold_secs"], value_parser = clap::value_parser!(u64).range(1..))]
    duration_secs: Option<u64>,
    /// Stop after this many attempts. Conflicts with `--hold-secs`.
    #[arg(long, conflicts_with_all = ["duration_secs", "hold_secs"], required_unless_present_any = ["duration_secs", "hold_secs"], value_parser = clap::value_parser!(u64).range(1..))]
    requests: Option<u64>,
    #[arg(long, value_enum, default_value = "chat")]
    endpoint: Endpoint,
    /// Per-request timeout in seconds, covering headers and the whole streamed
    /// body. Long streams need a value above their duration.
    #[arg(long, default_value_t = 600, value_parser = clap::value_parser!(u64).range(1..))]
    timeout_secs: u64,
    /// While streams are held, open short probe streams at this rate from their
    /// own client and report their TTFT as `steady_ttft` (0 disables).
    #[arg(long, default_value_t = 10, value_parser = clap::value_parser!(u32).range(0..=100))]
    probe_rps: u32,
    #[arg(long)]
    out: Option<PathBuf>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Phase {
    Ramp,
    Steady,
}

impl Phase {
    const COUNT: usize = 2;
    const ALL: [Self; Self::COUNT] = [Self::Ramp, Self::Steady];

    fn index(self) -> usize {
        match self {
            Self::Ramp => 0,
            Self::Steady => 1,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ErrorKind {
    Connect,
    Status,
    Timeout,
    Body,
    Other,
}

impl ErrorKind {
    const ALL: [Self; 5] = [
        Self::Connect,
        Self::Status,
        Self::Timeout,
        Self::Body,
        Self::Other,
    ];

    fn index(self) -> usize {
        match self {
            Self::Connect => 0,
            Self::Status => 1,
            Self::Timeout => 2,
            Self::Body => 3,
            Self::Other => 4,
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Connect => "connect",
            Self::Status => "status",
            Self::Timeout => "timeout",
            Self::Body => "body",
            Self::Other => "other",
        }
    }
}

/// Offset after the run start at which `slot` opens its first stream.
fn slot_start_offset(concurrency: u32, ramp: Duration, slot: u32) -> Duration {
    if concurrency <= 1 || ramp.is_zero() {
        return Duration::ZERO;
    }
    ramp.mul_f64(f64::from(slot) / f64::from(concurrency - 1))
}

/// Phase a stream started at `elapsed` is accounted to.
fn phase_at(elapsed: Duration, ramp: Duration) -> Phase {
    if elapsed < ramp {
        Phase::Ramp
    } else {
        Phase::Steady
    }
}

/// Whether a new stream may start at `elapsed`; streams already open drain
/// after the hold window ends.
fn may_start(elapsed: Duration, ramp: Duration, hold: Option<Duration>) -> bool {
    hold.is_none_or(|hold| elapsed < ramp + hold)
}

/// Incremental SSE decoder: HTTP frames need not align with lines or events.
#[derive(Default)]
struct Decoder {
    pending: Vec<u8>,
    data: String,
}

impl Decoder {
    fn feed(&mut self, bytes: &[u8]) -> Result<Vec<String>, String> {
        self.pending.extend_from_slice(bytes);
        let mut events = Vec::new();
        let mut consumed = 0;
        while let Some(offset) = self.pending[consumed..]
            .iter()
            .position(|&byte| byte == b'\n')
        {
            let end = consumed + offset;
            let line = std::str::from_utf8(&self.pending[consumed..end])
                .map_err(|e| e.to_string())?
                .trim_end_matches('\r');
            consumed = end + 1;
            if line.is_empty() {
                if !self.data.is_empty() {
                    events.push(std::mem::take(&mut self.data));
                }
            } else if let Some(data) = line.strip_prefix("data:") {
                if !self.data.is_empty() {
                    self.data.push('\n');
                }
                self.data.push_str(data.strip_prefix(' ').unwrap_or(data));
            }
        }
        self.pending.drain(..consumed);
        if self.pending.len() + self.data.len() > 4 * 1024 * 1024 {
            return Err("SSE event exceeds 4 MiB".into());
        }
        Ok(events)
    }
}

fn send_error(error: &reqwest::Error) -> ErrorKind {
    if error.is_timeout() {
        ErrorKind::Timeout
    } else if error.is_connect() {
        ErrorKind::Connect
    } else {
        ErrorKind::Other
    }
}

fn is_event_stream(response: &reqwest::Response) -> bool {
    response
        .headers()
        .get("content-type")
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| value.starts_with("text/event-stream"))
}

async fn request(
    client: &reqwest::Client,
    endpoint: Endpoint,
    url: &str,
    body: &Value,
    key: Option<&str>,
    stats: &Stats,
    phase: Phase,
) -> Result<(u64, u64), ErrorKind> {
    let start = Instant::now();
    // In flight from before the connection attempt; `open` (and therefore the
    // reported peak) only once the gateway answered 2xx text/event-stream.
    let _in_flight = stats.in_flight_begin();
    let mut builder = client.post(url).json(body);
    if let Some(key) = key {
        builder = builder.bearer_auth(key);
    }
    let response = builder.send().await.map_err(|error| send_error(&error))?;
    if !response.status().is_success() {
        return Err(ErrorKind::Status);
    }
    if !is_event_stream(&response) {
        return Err(ErrorKind::Body);
    }
    let _open = stats.open_begin(phase);
    let mut stream = response.bytes_stream();
    let mut decoder = Decoder::default();
    let mut ttft = None;
    let mut done = None;
    while let Some(frame) = stream.next().await {
        let frame = frame.map_err(|_| ErrorKind::Body)?;
        let events = decoder.feed(&frame).map_err(|_| ErrorKind::Body)?;
        for data in events {
            if done.is_some() {
                return Err(ErrorKind::Body);
            }
            match classify(endpoint, &data)? {
                Frame::Done => done = Some(micros(start.elapsed())),
                Frame::Content if ttft.is_none() => ttft = Some(micros(start.elapsed())),
                Frame::Content | Frame::Other => {}
            }
        }
    }
    // Consume the HTTP body through EOF so the connection is returned to the pool.
    match (ttft, done) {
        (Some(ttft), Some(total)) => Ok((ttft, total)),
        _ => Err(ErrorKind::Body),
    }
}

/// One short probe stream: send, wait for the first content token, then drop
/// the response so it does not consume a held slot for the whole stream.
/// Only the TTFT is recorded; the probe exists to measure latency at full
/// concurrency, not throughput.
async fn probe_request(
    client: &reqwest::Client,
    endpoint: Endpoint,
    url: &str,
    body: &Value,
    key: Option<&str>,
) -> Result<u64, ErrorKind> {
    let start = Instant::now();
    let mut builder = client.post(url).json(body);
    if let Some(key) = key {
        builder = builder.bearer_auth(key);
    }
    let response = builder.send().await.map_err(|error| send_error(&error))?;
    if !response.status().is_success() {
        return Err(ErrorKind::Status);
    }
    if !is_event_stream(&response) {
        return Err(ErrorKind::Body);
    }
    let mut stream = response.bytes_stream();
    let mut decoder = Decoder::default();
    while let Some(frame) = stream.next().await {
        let frame = frame.map_err(|_| ErrorKind::Body)?;
        for data in decoder.feed(&frame).map_err(|_| ErrorKind::Body)? {
            match classify(endpoint, &data)? {
                Frame::Done => return Err(ErrorKind::Body),
                Frame::Content => return Ok(micros(start.elapsed())),
                Frame::Other => {}
            }
        }
    }
    Err(ErrorKind::Body)
}

fn micros(duration: Duration) -> u64 {
    duration.as_micros().min(u128::from(u64::MAX)) as u64
}

fn percentiles(histogram: &Histogram<u64>) -> Value {
    if histogram.is_empty() {
        return json!({"p50":0.0,"p90":0.0,"p99":0.0,"max":0.0});
    }
    json!({"p50":histogram.value_at_quantile(0.50) as f64 / 1000.0,
        "p90":histogram.value_at_quantile(0.90) as f64 / 1000.0,
        "p99":histogram.value_at_quantile(0.99) as f64 / 1000.0,
        "max":histogram.max() as f64 / 1000.0})
}

struct Histograms {
    ttft: Histogram<u64>,
    total: Histogram<u64>,
}

impl Histograms {
    fn new() -> Self {
        Self {
            ttft: Histogram::new(3).unwrap(),
            total: Histogram::new(3).unwrap(),
        }
    }
}

/// One HDR-histogram shard; slots map onto a fixed shard by index, so tens of
/// thousands of tasks never own a histogram each. Merged at the end.
struct Shard {
    phases: [Mutex<Histograms>; Phase::COUNT],
}

impl Shard {
    fn new() -> Self {
        Self {
            phases: std::array::from_fn(|_| Mutex::new(Histograms::new())),
        }
    }

    fn record(&self, phase: Phase, ttft: u64, total: u64) {
        let mut histograms = self.phases[phase.index()]
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        histograms
            .ttft
            .record(ttft)
            .expect("auto-resizing histogram");
        histograms
            .total
            .record(total)
            .expect("auto-resizing histogram");
    }
}

struct PhaseCounts {
    requests: AtomicU64,
    errors: [AtomicU64; 5],
    peak_open: AtomicU32,
}

impl PhaseCounts {
    fn new() -> Self {
        Self {
            requests: AtomicU64::new(0),
            errors: std::array::from_fn(|_| AtomicU64::new(0)),
            peak_open: AtomicU32::new(0),
        }
    }

    fn errors(&self) -> u64 {
        self.errors
            .iter()
            .map(|error| error.load(Ordering::Relaxed))
            .sum()
    }

    fn errors_json(&self) -> Value {
        let mut errors = serde_json::Map::new();
        for kind in ErrorKind::ALL {
            errors.insert(
                kind.name().into(),
                json!(self.errors[kind.index()].load(Ordering::Relaxed)),
            );
        }
        Value::Object(errors)
    }
}

struct Stats {
    phases: [PhaseCounts; Phase::COUNT],
    open: AtomicU32,
    peak_open: AtomicU32,
    in_flight: AtomicU32,
    peak_in_flight: AtomicU32,
    retries: AtomicU64,
    drain_open: AtomicU32,
    probe_requests: AtomicU64,
    probe_errors: [AtomicU64; 5],
    probe_ttft: Mutex<Histogram<u64>>,
    shards: Vec<Shard>,
}

impl Stats {
    fn new(shards: usize) -> Self {
        Self {
            phases: std::array::from_fn(|_| PhaseCounts::new()),
            open: AtomicU32::new(0),
            peak_open: AtomicU32::new(0),
            in_flight: AtomicU32::new(0),
            peak_in_flight: AtomicU32::new(0),
            retries: AtomicU64::new(0),
            drain_open: AtomicU32::new(0),
            probe_requests: AtomicU64::new(0),
            probe_errors: std::array::from_fn(|_| AtomicU64::new(0)),
            probe_ttft: Mutex::new(Histogram::new(3).unwrap()),
            shards: (0..shards.max(1)).map(|_| Shard::new()).collect(),
        }
    }

    /// Count an attempt before its connection is made. This is the old
    /// "peak_open_streams" number; it says nothing about how many streams the
    /// gateway actually holds.
    fn in_flight_begin(&self) -> InFlight<'_> {
        let in_flight = self.in_flight.fetch_add(1, Ordering::Relaxed) + 1;
        self.peak_in_flight.fetch_max(in_flight, Ordering::Relaxed);
        InFlight { stats: self }
    }

    /// Count a stream once the 2xx `text/event-stream` headers arrived.
    fn open_begin(&self, phase: Phase) -> OpenStream<'_> {
        let open = self.open.fetch_add(1, Ordering::Relaxed) + 1;
        self.peak_open.fetch_max(open, Ordering::Relaxed);
        self.phases[phase.index()]
            .peak_open
            .fetch_max(open, Ordering::Relaxed);
        OpenStream { stats: self }
    }

    fn record(&self, slot: usize, phase: Phase, ttft: u64, total: u64) {
        self.shards[slot % self.shards.len()].record(phase, ttft, total);
    }

    fn error(&self, phase: Phase, kind: ErrorKind) {
        self.phases[phase.index()].errors[kind.index()].fetch_add(1, Ordering::Relaxed);
    }

    fn retry(&self) {
        self.retries.fetch_add(1, Ordering::Relaxed);
    }

    fn probe_ok(&self, ttft: u64) {
        self.probe_requests.fetch_add(1, Ordering::Relaxed);
        self.probe_ttft
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .record(ttft)
            .expect("auto-resizing histogram");
    }

    fn probe_error(&self, kind: ErrorKind) {
        self.probe_errors[kind.index()].fetch_add(1, Ordering::Relaxed);
    }

    fn probe_errors(&self) -> u64 {
        self.probe_errors
            .iter()
            .map(|error| error.load(Ordering::Relaxed))
            .sum()
    }

    fn probe_percentiles(&self) -> Value {
        percentiles(
            &self
                .probe_ttft
                .lock()
                .unwrap_or_else(|error| error.into_inner()),
        )
    }

    fn started(&self, phase: Phase) {
        self.phases[phase.index()]
            .requests
            .fetch_add(1, Ordering::Relaxed);
    }

    fn merge(&self, phases: &[Phase]) -> Histograms {
        let mut merged = Histograms::new();
        for shard in &self.shards {
            for &phase in phases {
                let histograms = shard.phases[phase.index()]
                    .lock()
                    .unwrap_or_else(|error| error.into_inner());
                merged
                    .ttft
                    .add(&histograms.ttft)
                    .expect("same histogram shape");
                merged
                    .total
                    .add(&histograms.total)
                    .expect("same histogram shape");
            }
        }
        merged
    }
}

struct InFlight<'a> {
    stats: &'a Stats,
}

impl Drop for InFlight<'_> {
    fn drop(&mut self) {
        self.stats.in_flight.fetch_sub(1, Ordering::Relaxed);
    }
}

struct OpenStream<'a> {
    stats: &'a Stats,
}

impl Drop for OpenStream<'_> {
    fn drop(&mut self) {
        self.stats.open.fetch_sub(1, Ordering::Relaxed);
    }
}

struct Ctx {
    endpoint: Endpoint,
    urls: Vec<String>,
    body: Value,
    api_key: Option<String>,
    clients: Vec<reqwest::Client>,
    probe_client: reqwest::Client,
    concurrency: u32,
    stats: Arc<Stats>,
    sequence: AtomicU64,
    start: Instant,
    ramp: Duration,
    hold: Option<Duration>,
    deadline: Option<Instant>,
    request_limit: Option<u64>,
}

struct Report {
    requests: u64,
    errors: u64,
    elapsed: Duration,
    ramp: Duration,
    hold: Option<Duration>,
    probe_rps: u32,
    drain_open: u32,
    stats: Arc<Stats>,
}

/// 100 ms ± 20 ms, deterministic per slot and attempt so a retry storm cannot
/// synchronize every slot on the same instant.
fn backoff_ms(slot: u32, attempt: u64) -> u64 {
    80 + (u64::from(slot)
        .wrapping_mul(7)
        .wrapping_add(attempt.wrapping_mul(13)))
        % 41
}

async fn slot_loop(slot: u32, ctx: Arc<Ctx>) {
    let start_at = ctx.start + slot_start_offset(ctx.concurrency, ctx.ramp, slot);
    let now = Instant::now();
    if start_at > now {
        tokio::time::sleep(start_at - now).await;
    }
    let mut attempt = 0u64;
    loop {
        let now = Instant::now();
        if ctx.deadline.is_some_and(|deadline| now >= deadline) {
            break;
        }
        if !may_start(now - ctx.start, ctx.ramp, ctx.hold) {
            break;
        }
        let sequence = ctx.sequence.fetch_add(1, Ordering::Relaxed);
        if ctx.request_limit.is_some_and(|limit| sequence >= limit) {
            break;
        }
        let phase = phase_at(now - ctx.start, ctx.ramp);
        let url = &ctx.urls[sequence as usize % ctx.urls.len()];
        let client = &ctx.clients[slot as usize % ctx.clients.len()];
        ctx.stats.started(phase);
        let result = request(
            client,
            ctx.endpoint,
            url,
            &ctx.body,
            ctx.api_key.as_deref(),
            &ctx.stats,
            phase,
        )
        .await;
        match result {
            Ok((ttft, total)) => ctx.stats.record(slot as usize, phase, ttft, total),
            Err(kind) => {
                ctx.stats.error(phase, kind);
                // A slot that fails at once would otherwise spin against an
                // already struggling gateway at 50k retries in a tight loop.
                if ctx.hold.is_some() {
                    let now = Instant::now();
                    let retry = ctx.deadline.is_none_or(|deadline| now < deadline)
                        && may_start(now - ctx.start, ctx.ramp, ctx.hold);
                    if retry {
                        tokio::time::sleep(Duration::from_millis(backoff_ms(slot, attempt))).await;
                        ctx.stats.retry();
                    }
                }
            }
        }
        attempt += 1;
    }
}

/// Probe streams run on their own client and exist only during the hold, when
/// the requested concurrency is fully established. Each probe reads the first
/// content token and drops the response, so its TTFT measures queueing and
/// prefill at full load instead of depending on the long-stream duration.
async fn probe_loop(ctx: Arc<Ctx>, rps: u32) {
    let Some(hold) = ctx.hold else {
        return;
    };
    if rps == 0 || hold.is_zero() {
        return;
    }
    let start = ctx.start + ctx.ramp;
    let end = start + hold;
    let now = Instant::now();
    if start > now {
        tokio::time::sleep(start - now).await;
    }
    let interval = Duration::from_secs_f64(1.0 / f64::from(rps));
    let mut ticker = tokio::time::interval(interval);
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut tasks = tokio::task::JoinSet::new();
    let mut index = 0u64;
    loop {
        ticker.tick().await;
        if Instant::now() >= end {
            break;
        }
        while tasks.try_join_next().is_some() {}
        let url = ctx.urls[index as usize % ctx.urls.len()].clone();
        let client = ctx.probe_client.clone();
        let body = ctx.body.clone();
        let key = ctx.api_key.clone();
        let stats = ctx.stats.clone();
        let endpoint = ctx.endpoint;
        tasks.spawn(async move {
            match probe_request(&client, endpoint, &url, &body, key.as_deref()).await {
                Ok(ttft) => stats.probe_ok(ttft),
                Err(kind) => stats.probe_error(kind),
            }
        });
        index += 1;
    }
    tasks.abort_all();
    while tasks.join_next().await.is_some() {}
}

fn endpoint_url(raw: &str, suffix: &str) -> String {
    let base = raw.trim_end_matches('/');
    if base.ends_with("/completions") || base.ends_with("/messages") {
        base.to_owned()
    } else if base.ends_with("/v1") {
        format!("{base}{suffix}")
    } else {
        format!("{base}/v1{suffix}")
    }
}

fn build_client(
    local_address: Option<IpAddr>,
    concurrency: u32,
    timeout: Duration,
) -> reqwest::Result<reqwest::Client> {
    let mut builder = reqwest::Client::builder()
        .tcp_nodelay(true)
        .pool_max_idle_per_host(concurrency as usize)
        .timeout(timeout);
    if let Some(address) = local_address {
        builder = builder.local_address(address);
    }
    builder.build()
}

async fn run(options: Arc<Options>) -> Result<Report, Box<dyn std::error::Error>> {
    let suffix = match options.endpoint {
        Endpoint::Chat => "/chat/completions",
        Endpoint::Completions => "/completions",
        Endpoint::Messages => "/messages",
    };
    let urls: Vec<String> = options
        .url
        .iter()
        .map(|url| endpoint_url(url, suffix))
        .collect();
    let body = match options.endpoint {
        Endpoint::Chat => {
            json!({"model":options.model,"stream":true,"messages":[{"role":"user","content":"hi"}]})
        }
        Endpoint::Completions => json!({"model":options.model,"stream":true,"prompt":"hi"}),
        Endpoint::Messages => json!({
            "model":options.model,
            "stream":true,
            "max_tokens":16,
            "messages":[{"role":"user","content":"hi"}]
        }),
    };
    let timeout = Duration::from_secs(options.timeout_secs);
    let clients = if options.source_ip.is_empty() {
        vec![build_client(None, options.concurrency, timeout)?]
    } else {
        options
            .source_ip
            .iter()
            .map(|address| build_client(Some(*address), options.concurrency, timeout))
            .collect::<Result<Vec<_>, _>>()?
    };
    let probe_client = build_client(None, 2, timeout)?;
    let shards = std::thread::available_parallelism()
        .map_or(1, usize::from)
        .min(options.concurrency as usize);
    let start = Instant::now();
    let ramp = Duration::from_secs(options.ramp_secs);
    let ctx = Arc::new(Ctx {
        endpoint: options.endpoint,
        urls,
        body,
        api_key: options.api_key.clone(),
        clients,
        probe_client,
        concurrency: options.concurrency,
        stats: Arc::new(Stats::new(shards)),
        sequence: AtomicU64::new(0),
        start,
        ramp,
        hold: options.hold_secs.map(Duration::from_secs),
        deadline: options
            .duration_secs
            .map(|seconds| start + Duration::from_secs(seconds)),
        request_limit: options.requests,
    });
    let monitor = tokio::spawn({
        let ctx = ctx.clone();
        async move {
            let mut tick = tokio::time::interval(Duration::from_millis(20));
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                tick.tick().await;
                let open = ctx.stats.open.load(Ordering::Relaxed);
                let in_flight = ctx.stats.in_flight.load(Ordering::Relaxed);
                let phase = phase_at(
                    Instant::now().saturating_duration_since(ctx.start),
                    ctx.ramp,
                );
                ctx.stats.phases[phase.index()]
                    .peak_open
                    .fetch_max(open, Ordering::Relaxed);
                ctx.stats.peak_open.fetch_max(open, Ordering::Relaxed);
                ctx.stats
                    .peak_in_flight
                    .fetch_max(in_flight, Ordering::Relaxed);
            }
        }
    });
    // The moment the hold ends, in-flight streams (started during the ramp)
    // are the drain phase's population; sample their established count once.
    let drain_capture = tokio::spawn({
        let ctx = ctx.clone();
        async move {
            if let Some(hold) = ctx.hold {
                let at = ctx.start + ctx.ramp + hold;
                let now = Instant::now();
                if at > now {
                    tokio::time::sleep(at - now).await;
                }
                let open = ctx.stats.open.load(Ordering::Relaxed);
                ctx.stats.drain_open.store(open, Ordering::Relaxed);
            }
        }
    });
    let probe = if options.hold_secs.is_some() && options.probe_rps > 0 {
        Some(tokio::spawn(probe_loop(ctx.clone(), options.probe_rps)))
    } else {
        None
    };
    let mut tasks = tokio::task::JoinSet::new();
    for slot in 0..options.concurrency {
        let ctx = ctx.clone();
        tasks.spawn(async move { slot_loop(slot, ctx).await });
    }
    while let Some(result) = tasks.join_next().await {
        result?;
    }
    if let Some(handle) = probe {
        handle.abort();
        let _ = handle.await;
    }
    let _ = drain_capture.await;
    monitor.abort();
    let elapsed = start.elapsed();
    let requests = Phase::ALL
        .iter()
        .map(|phase| {
            ctx.stats.phases[phase.index()]
                .requests
                .load(Ordering::Relaxed)
        })
        .sum();
    let errors = Phase::ALL
        .iter()
        .map(|phase| ctx.stats.phases[phase.index()].errors())
        .sum();
    Ok(Report {
        requests,
        errors,
        elapsed,
        ramp,
        hold: ctx.hold,
        probe_rps: options.probe_rps,
        drain_open: ctx.stats.drain_open.load(Ordering::Relaxed),
        stats: ctx.stats.clone(),
    })
}

fn ratio(count: u64, duration: Duration) -> f64 {
    if duration.is_zero() {
        0.0
    } else {
        count as f64 / duration.as_secs_f64()
    }
}

fn phase_json(report: &Report, phase: Phase, duration: Duration) -> Value {
    let counts = &report.stats.phases[phase.index()];
    let requests = counts.requests.load(Ordering::Relaxed);
    let histograms = report.stats.merge(&[phase]);
    json!({
        "requests": requests,
        "errors": counts.errors(),
        "rps": ratio(requests, duration),
        "errors_by_kind": counts.errors_json(),
        "ttft_ms": percentiles(&histograms.ttft),
        "total_ms": percentiles(&histograms.total),
        "peak_open_streams": counts.peak_open.load(Ordering::Relaxed),
        "duration_secs": duration.as_secs_f64(),
    })
}

fn empty_histograms() -> Value {
    json!({"p50":0.0,"p90":0.0,"p99":0.0,"max":0.0})
}

fn steady_duration(report: &Report) -> Duration {
    let after_ramp = report.elapsed.saturating_sub(report.ramp);
    report.hold.map_or(after_ramp, |hold| after_ramp.min(hold))
}

fn drain_duration(report: &Report) -> Duration {
    report.hold.map_or(Duration::ZERO, |hold| {
        report.elapsed.saturating_sub(report.ramp + hold)
    })
}

/// The drain phase starts when the hold ends: no new streams are admitted and
/// the streams opened during the ramp finish. Its population is the
/// established count captured at the hold boundary.
fn drain_json(report: &Report, duration: Duration) -> Value {
    json!({
        "requests": 0,
        "errors": 0,
        "rps": 0.0,
        "errors_by_kind": {"connect":0,"status":0,"timeout":0,"body":0,"other":0},
        "ttft_ms": empty_histograms(),
        "total_ms": empty_histograms(),
        "peak_open_streams": report.drain_open,
        "open_at_start": report.drain_open,
        "duration_secs": duration.as_secs_f64(),
    })
}

fn report_json(report: &Report) -> Value {
    let ramp_time = report.ramp.min(report.elapsed);
    let steady_time = steady_duration(report);
    let drain_time = drain_duration(report);
    let all = report.stats.merge(&Phase::ALL);
    let probe_requests = report.stats.probe_requests.load(Ordering::Relaxed);
    let probe_errors = report.stats.probe_errors();
    json!({
        "requests": report.requests,
        "errors": report.errors,
        "rps": ratio(report.requests, report.elapsed),
        "ok_rps": ratio(report.requests.saturating_sub(report.errors), report.elapsed),
        "retries": report.stats.retries.load(Ordering::Relaxed),
        "ttft_ms": percentiles(&all.ttft),
        "total_ms": percentiles(&all.total),
        "errors_by_kind": {
            "connect": Phase::ALL.iter().map(|p| report.stats.phases[p.index()].errors[ErrorKind::Connect.index()].load(Ordering::Relaxed)).sum::<u64>(),
            "status": Phase::ALL.iter().map(|p| report.stats.phases[p.index()].errors[ErrorKind::Status.index()].load(Ordering::Relaxed)).sum::<u64>(),
            "timeout": Phase::ALL.iter().map(|p| report.stats.phases[p.index()].errors[ErrorKind::Timeout.index()].load(Ordering::Relaxed)).sum::<u64>(),
            "body": Phase::ALL.iter().map(|p| report.stats.phases[p.index()].errors[ErrorKind::Body.index()].load(Ordering::Relaxed)).sum::<u64>(),
            "other": Phase::ALL.iter().map(|p| report.stats.phases[p.index()].errors[ErrorKind::Other.index()].load(Ordering::Relaxed)).sum::<u64>(),
        },
        "peak_open_streams": report.stats.peak_open.load(Ordering::Relaxed),
        "peak_in_flight": report.stats.peak_in_flight.load(Ordering::Relaxed),
        "probe_rps": report.probe_rps,
        "steady_ttft": {
            "requests": probe_requests,
            "errors": probe_errors,
            "rps": ratio(probe_requests, steady_time),
            "ttft_ms": report.stats.probe_percentiles(),
            "duration_secs": steady_time.as_secs_f64(),
        },
        "phases": {
            "ramp": phase_json(report, Phase::Ramp, ramp_time),
            "steady": phase_json(report, Phase::Steady, steady_time),
            "drain": drain_json(report, drain_time),
        },
    })
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let options = Arc::new(Options::parse());
    let report = run(options.clone()).await?;
    let output = serde_json::to_string_pretty(&report_json(&report))?;
    if let Some(path) = &options.out {
        std::fs::write(path, format!("{output}\n"))?;
    } else {
        println!("{output}");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ramp_offsets_are_linear_and_cover_the_window() {
        let ramp = Duration::from_secs(20);
        assert_eq!(slot_start_offset(1, ramp, 0), Duration::ZERO);
        assert_eq!(slot_start_offset(4, Duration::ZERO, 3), Duration::ZERO);
        assert_eq!(slot_start_offset(5, ramp, 0), Duration::ZERO);
        assert_eq!(slot_start_offset(5, ramp, 2), Duration::from_secs(10));
        assert_eq!(slot_start_offset(5, ramp, 4), ramp);
        for slot in 1..1_000 {
            assert!(
                slot_start_offset(1_000, ramp, slot - 1) <= slot_start_offset(1_000, ramp, slot)
            );
        }
    }

    #[test]
    fn phases_and_hold_window_boundaries() {
        let ramp = Duration::from_secs(20);
        let hold = Some(Duration::from_secs(30));
        assert_eq!(phase_at(Duration::ZERO, ramp), Phase::Ramp);
        assert_eq!(phase_at(Duration::from_secs(19), ramp), Phase::Ramp);
        assert_eq!(phase_at(ramp, ramp), Phase::Steady);
        assert!(may_start(Duration::from_secs(49), ramp, hold));
        assert!(!may_start(Duration::from_secs(50), ramp, hold));
        assert!(!may_start(
            Duration::ZERO,
            Duration::ZERO,
            Some(Duration::ZERO)
        ));
        assert!(may_start(Duration::from_secs(3_600), Duration::ZERO, None));
    }

    #[test]
    fn fragmented_crlf_and_multiline_events() {
        let mut decoder = Decoder::default();
        assert!(decoder.feed(b": comment\r\ndata: hel").unwrap().is_empty());
        assert_eq!(
            decoder
                .feed(b"lo\r\ndata: world\r\n\r\ndata: [DONE]\n\n")
                .unwrap(),
            vec!["hello\nworld", "[DONE]"]
        );
    }

    #[test]
    fn urls_accept_roots_v1_bases_and_endpoints() {
        assert_eq!(
            endpoint_url("http://127.0.0.1:4100", "/chat/completions"),
            "http://127.0.0.1:4100/v1/chat/completions"
        );
        assert_eq!(
            endpoint_url("http://127.0.0.1:4100/v1/", "/chat/completions"),
            "http://127.0.0.1:4100/v1/chat/completions"
        );
        assert_eq!(
            endpoint_url("http://127.0.0.1:9000/v1/completions", "/chat/completions"),
            "http://127.0.0.1:9000/v1/completions"
        );
    }

    #[tokio::test]
    async fn rejects_http_errors_malformed_events_and_missing_done() {
        use bytes::Bytes;
        use http_body_util::Full;
        use hyper::{service::service_fn, Response};
        use hyper_util::rt::TokioIo;
        use std::convert::Infallible;

        for (status, data, kind) in [
            (500, "data: [DONE]\n\n", ErrorKind::Status),
            (200, "data: not-json\n\n", ErrorKind::Body),
            (
                200,
                "data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\n",
                ErrorKind::Body,
            ),
            (200, "data: [DONE]\n\n", ErrorKind::Body),
        ] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let url = format!("http://{}", listener.local_addr().unwrap());
            let server = tokio::spawn(async move {
                let (socket, _) = listener.accept().await.unwrap();
                let service = service_fn(move |_| async move {
                    Ok::<_, Infallible>(
                        Response::builder()
                            .status(status)
                            .header("content-type", "text/event-stream")
                            .body(Full::new(Bytes::from_static(data.as_bytes())))
                            .unwrap(),
                    )
                });
                let _ = hyper::server::conn::http1::Builder::new()
                    .serve_connection(TokioIo::new(socket), service)
                    .await;
            });
            assert_eq!(
                request(
                    &reqwest::Client::new(),
                    Endpoint::Chat,
                    &url,
                    &json!({}),
                    None,
                    &Stats::new(1),
                    Phase::Ramp,
                )
                .await,
                Err(kind)
            );
            server.abort();
        }
    }

    #[test]
    fn classifies_chat_and_messages_frames() {
        assert_eq!(classify(Endpoint::Chat, "[DONE]"), Ok(Frame::Done));
        assert_eq!(
            classify(
                Endpoint::Chat,
                r#"{"choices":[{"delta":{"content":"hi"}}]}"#
            ),
            Ok(Frame::Content)
        );
        assert_eq!(
            classify(
                Endpoint::Chat,
                r#"{"choices":[{"delta":{"role":"assistant"}}]}"#
            ),
            Ok(Frame::Other)
        );
        assert_eq!(
            classify(Endpoint::Chat, r#"{"type":"ping"}"#),
            Err(ErrorKind::Body)
        );
        assert_eq!(
            classify(
                Endpoint::Messages,
                r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}"#
            ),
            Ok(Frame::Content)
        );
        assert_eq!(
            classify(
                Endpoint::Messages,
                r#"{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":""}}"#
            ),
            Ok(Frame::Other)
        );
        assert_eq!(
            classify(Endpoint::Messages, r#"{"type":"ping"}"#),
            Ok(Frame::Other)
        );
        assert_eq!(
            classify(Endpoint::Messages, r#"{"type":"message_stop"}"#),
            Ok(Frame::Done)
        );
        assert_eq!(
            classify(Endpoint::Messages, r#"{"type":"error","error":{}}"#),
            Err(ErrorKind::Body)
        );
        assert_eq!(classify(Endpoint::Messages, "[DONE]"), Err(ErrorKind::Body));
        assert_eq!(
            endpoint_url("http://127.0.0.1:4100", "/messages"),
            "http://127.0.0.1:4100/v1/messages"
        );
        assert_eq!(
            endpoint_url("http://127.0.0.1:4100/v1/messages", "/messages"),
            "http://127.0.0.1:4100/v1/messages"
        );
    }

    #[tokio::test]
    async fn measures_mock_messages_stream() {
        use clap::Parser;
        let options = mock_upstream::Options::parse_from([
            "mock",
            "--latency-ms",
            "0",
            "--stream-chunks",
            "2",
            "--chunk-interval-ms",
            "10",
        ]);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/v1/messages", listener.local_addr().unwrap());
        let server = tokio::spawn(mock_upstream::serve(
            listener,
            mock_upstream::App::new(options),
        ));
        let body = json!({
            "model":"mock",
            "stream":true,
            "max_tokens":16,
            "messages":[{"role":"user","content":"hi"}]
        });
        let (ttft, total) = request(
            &reqwest::Client::new(),
            Endpoint::Messages,
            &url,
            &body,
            None,
            &Stats::new(1),
            Phase::Ramp,
        )
        .await
        .unwrap();
        assert!(total > ttft);
        server.abort();
    }

    #[tokio::test]
    async fn measures_mock_and_reuses_connection() {
        use clap::Parser;
        let options = mock_upstream::Options::parse_from([
            "mock",
            "--latency-ms",
            "0",
            "--stream-chunks",
            "2",
            "--chunk-interval-ms",
            "10",
        ]);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!(
            "http://{}/v1/chat/completions",
            listener.local_addr().unwrap()
        );
        let server = tokio::spawn(mock_upstream::serve(
            listener,
            mock_upstream::App::new(options),
        ));
        let client = reqwest::Client::new();
        let body = json!({"stream":true,"model":"mock"});
        let stats = Stats::new(1);
        for _ in 0..2 {
            let (ttft, total) = request(
                &client,
                Endpoint::Chat,
                &url,
                &body,
                None,
                &stats,
                Phase::Ramp,
            )
            .await
            .unwrap();
            assert!(total > ttft);
        }
        server.abort();
    }

    #[tokio::test]
    async fn hold_mode_reopens_finished_streams() {
        let options = mock_upstream::Options::parse_from([
            "mock",
            "--latency-ms",
            "0",
            "--stream-chunks",
            "2",
            "--chunk-interval-ms",
            "5",
        ]);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(mock_upstream::serve(
            listener,
            mock_upstream::App::new(options),
        ));
        let options = Options::parse_from([
            "sse-bench",
            "--url",
            &url,
            "--concurrency",
            "2",
            "--hold-secs",
            "1",
            "--timeout-secs",
            "5",
        ]);
        let report = run(Arc::new(options)).await.unwrap();
        server.abort();
        assert_eq!(report.errors, 0);
        assert!(report.requests > 4, "only {} requests", report.requests);
        assert!(report.elapsed >= Duration::from_secs(1));
        assert!(report.stats.peak_open.load(Ordering::Relaxed) <= 2);
        // Streams finished before the hold ends are re-opened in steady phase.
        assert!(
            report.stats.phases[Phase::Steady.index()]
                .requests
                .load(Ordering::Relaxed)
                > 2
        );
    }

    #[tokio::test]
    async fn established_streams_count_only_after_headers() {
        use bytes::Bytes;
        use http_body_util::Full;
        use hyper::{service::service_fn, Response};
        use hyper_util::rt::TokioIo;
        use std::convert::Infallible;

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move {
            let (socket, _) = listener.accept().await.unwrap();
            let service = service_fn(move |_| async move {
                tokio::time::sleep(Duration::from_millis(150)).await;
                Ok::<_, Infallible>(
                    Response::builder()
                        .status(200)
                        .header("content-type", "text/event-stream")
                        .body(Full::new(Bytes::from_static(
                            b"data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\n\ndata: [DONE]\n\n",
                        )))
                        .unwrap(),
                )
            });
            let _ = hyper::server::conn::http1::Builder::new()
                .serve_connection(TokioIo::new(socket), service)
                .await;
        });
        let stats = Arc::new(Stats::new(1));
        let handle = tokio::spawn({
            let stats = stats.clone();
            let url = url.clone();
            async move {
                request(
                    &reqwest::Client::new(),
                    Endpoint::Chat,
                    &url,
                    &json!({}),
                    None,
                    &stats,
                    Phase::Ramp,
                )
                .await
            }
        });
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert_eq!(stats.open.load(Ordering::Relaxed), 0);
        assert_eq!(stats.peak_open.load(Ordering::Relaxed), 0);
        assert_eq!(stats.in_flight.load(Ordering::Relaxed), 1);
        assert_eq!(stats.peak_in_flight.load(Ordering::Relaxed), 1);
        let result = tokio::time::timeout(Duration::from_secs(5), handle)
            .await
            .unwrap()
            .unwrap();
        assert!(result.is_ok());
        assert_eq!(stats.open.load(Ordering::Relaxed), 0);
        assert_eq!(stats.peak_open.load(Ordering::Relaxed), 1);
        server.abort();
    }

    #[tokio::test]
    async fn hold_probe_measures_ttft_and_drain_is_separate() {
        use clap::Parser;
        let options = mock_upstream::Options::parse_from([
            "mock",
            "--latency-ms",
            "0",
            "--stream-chunks",
            "1000",
            "--chunk-interval-ms",
            "5",
            "--stream-duration-ms",
            "1500",
        ]);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(mock_upstream::serve(
            listener,
            mock_upstream::App::new(options),
        ));
        let options = Options::parse_from([
            "sse-bench",
            "--url",
            &url,
            "--concurrency",
            "2",
            "--ramp-secs",
            "1",
            "--hold-secs",
            "1",
            "--timeout-secs",
            "5",
            "--probe-rps",
            "20",
        ]);
        let report = run(Arc::new(options)).await.unwrap();
        server.abort();
        assert_eq!(report.errors, 0);
        assert!(
            report.stats.probe_requests.load(Ordering::Relaxed) > 0,
            "no probe streams"
        );
        assert_eq!(report.stats.probe_errors(), 0);
        let json = report_json(&report);
        assert!(json["steady_ttft"]["requests"].as_u64().unwrap() > 0);
        assert!(json["steady_ttft"]["ttft_ms"]["p99"].as_f64().unwrap() > 0.0);
        assert!(json["phases"]["steady"]["duration_secs"].as_f64().unwrap() <= 1.001);
        assert!(json["phases"]["drain"]["duration_secs"].as_f64().unwrap() > 0.0);
        assert_eq!(json["peak_open_streams"].as_u64().unwrap(), 2);
        assert!(json["peak_in_flight"].as_u64().unwrap() >= 2);
        assert_eq!(report.drain_open, 2);
    }

    #[test]
    fn error_backoff_is_around_100ms_and_jittered() {
        let values: Vec<u64> = (0..20).map(|slot| backoff_ms(slot, 3)).collect();
        assert!(values.iter().all(|value| (80..=120).contains(value)));
        assert!(values.windows(2).any(|pair| pair[0] != pair[1]));
    }
}
