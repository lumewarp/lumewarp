use std::{
    borrow::Cow,
    error::Error,
    fmt,
    future::Future,
    ops::Range,
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
    time::{Duration, Instant, SystemTime},
};

use bytes::{Bytes, BytesMut};
use http_body_util::{combinators::UnsyncBoxBody, BodyExt, Full, Limited};
use hyper::{
    body::{Body, Frame, Incoming, SizeHint},
    header::{self, HeaderName},
    HeaderMap, Request, Response, StatusCode, Uri,
};
use hyper_rustls::{HttpsConnector, HttpsConnectorBuilder};
use hyper_util::{
    client::legacy::{connect::HttpConnector, Client},
    rt::TokioExecutor,
};
use lumewarp_proto::{
    config::v1::{CircuitBreaker, ModelType, StreamUsageMode, UpstreamKind},
    usage::v1::{RequestOutcome, UsageState},
};
use serde::Deserialize;
use serde_json::value::RawValue;
use tokio::time::Sleep;
use tracing::Instrument;

use crate::{
    auth::{self, Caller},
    error,
    health::Breaker,
    metrics::{Observation, RequestMetrics, UpstreamError, ATTEMPT_OUTCOMES},
    ratelimit::clock,
    rewrite::{strip_representation_fields, ModelRewriter, RewriteBody},
    router::{InFlight, Model, RoutingTable, Skipped},
    telemetry,
    usage::{
        bounded_requested, Captured, PendingCapture, RequestCtx, SseFilter, Tee, UsageCapture,
    },
};

pub type BoxError = Box<dyn Error + Send + Sync>;
pub type ProxyBody = UnsyncBoxBody<Bytes, BoxError>;
pub type UpstreamClient = Client<HttpsConnector<HttpConnector>, crate::request_body::RequestBody>;
const MAX_BODY: usize = 32 * 1024 * 1024;

pub fn client() -> UpstreamClient {
    let mut http = HttpConnector::new();
    http.set_nodelay(true);
    http.enforce_http(false);
    http.set_keepalive(Some(Duration::from_secs(60)));
    let connector = HttpsConnectorBuilder::new()
        .with_webpki_roots()
        .https_or_http()
        .enable_http1()
        .wrap_connector(http);
    Client::builder(TokioExecutor::new()).build(connector)
}

pub fn full_body(bytes: Bytes) -> ProxyBody {
    Full::new(bytes)
        .map_err(|never| match never {})
        .boxed_unsync()
}

/// An upstream response kept while a later attempt runs, with the
/// reservation (model, metrics handles, in-flight slot) and the translated
/// tool names it belongs to.
struct KeptResponse {
    response: Response<Incoming>,
    fallback: bool,
    inject: bool,
    guard: InFlight,
    tool_names: Option<crate::anthropic::request::ToolNames>,
}

/// How one `/v1/messages` attempt reaches its upstream.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum MessagesMode {
    /// vLLM's native Anthropic endpoint: the body and the response pass
    /// through, with only `model` spliced and the output bound checked.
    Passthrough,
    /// An OpenAI-compatible upstream: the request is translated to chat
    /// completions and the response (including SSE) back.
    Translate,
}

impl MessagesMode {
    fn label(self) -> &'static str {
        match self {
            Self::Passthrough => "passthrough",
            Self::Translate => "translate",
        }
    }
}

/// Anthropic requires a positive integer `max_tokens`. Read apart from
/// [`RequestFields`] so a duplicate or odd `max_tokens` on another endpoint is
/// still ignored as before.
fn messages_max_tokens(body: &[u8]) -> Result<(), &'static str> {
    #[derive(Deserialize)]
    struct Fields<'a> {
        #[serde(default, borrow, deserialize_with = "raw_value")]
        max_tokens: Option<&'a RawValue>,
    }
    let fields: Fields<'_> =
        serde_json::from_slice(body).map_err(|_| "Invalid JSON request object")?;
    let Some(raw) = fields.max_tokens else {
        return Err("Expected a positive integer max_tokens");
    };
    serde_json::from_str::<u64>(raw.get())
        .ok()
        .filter(|tokens| *tokens > 0)
        .map(|_| ())
        .ok_or("Expected a positive integer max_tokens")
}

/// Translation replaces an Anthropic request with a chat request: the
/// Anthropic-only headers have no meaning upstream and are not forwarded.
fn strip_anthropic_headers(headers: &mut HeaderMap) {
    loop {
        let name = headers
            .keys()
            .find(|name| name.as_str().starts_with("anthropic-"))
            .cloned();
        let Some(name) = name else { break };
        headers.remove(name);
    }
}

/// Reads an upstream body for conversion or error wrapping. Bounded like a
/// request body; the caller answers 502 when it cannot be read.
/// Reads a whole upstream body for translation, bounded by `MAX_BODY` and by
/// the stream idle timeout between frames, as a forwarded body would be.
async fn collect_body(
    body: Incoming,
    idle: Duration,
    span: tracing::Span,
) -> Result<Bytes, BoxError> {
    Ok(Limited::new(IdleBody::new(body, idle, span), MAX_BODY)
        .collect()
        .await?
        .to_bytes())
}

/// An upstream OpenAI error on the translated path, rendered in Anthropic's
/// envelope with its status and headers (including `Retry-After`).
fn anthropic_upstream_error(
    mut parts: hyper::http::response::Parts,
    raw: &[u8],
) -> Response<ProxyBody> {
    parts.headers.remove(header::CONTENT_ENCODING);
    parts.headers.insert(
        header::CONTENT_TYPE,
        "application/json".parse().expect("static"),
    );
    let body = crate::anthropic::error::from_openai_error(parts.status, raw);
    Response::from_parts(parts, full_body(body))
}

fn captured_state(captured: Captured) -> (UsageState, Option<crate::usage::Tokens>) {
    match captured {
        Captured::Reported(tokens) => (UsageState::Reported, Some(tokens)),
        Captured::Invalid => (UsageState::Invalid, None),
        Captured::Missing => (UsageState::Missing, None),
    }
}

/// A translated chat-completions stream rendered as Anthropic SSE events.
/// Every upstream frame is transcoded and flushed immediately; an upstream
/// error or the gateway's idle timeout ends the stream with an Anthropic
/// `event: error` instead of the raw failure.
struct TranscodedBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    body: MeteredBody<B>,
    transcoder: crate::anthropic::stream::Transcoder,
    done: bool,
}

impl<B> TranscodedBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    /// The client saw an Anthropic `error` event even though the upstream
    /// answered 200: record the request as an upstream error, not a success.
    fn note_failure(&mut self) {
        if !self.transcoder.failed() {
            return;
        }
        if let Some(capture) = self.body.capture.as_mut() {
            capture.status = StatusCode::BAD_GATEWAY.as_u16();
            if capture.error_code.is_empty() {
                capture.error_code = "upstream_error";
            }
        }
    }
}

impl<B> Body for TranscodedBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    type Data = Bytes;
    type Error = BoxError;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        if self.done {
            return Poll::Ready(None);
        }
        loop {
            match Pin::new(&mut self.body).poll_frame(cx) {
                Poll::Pending => return Poll::Pending,
                Poll::Ready(Some(Ok(frame))) => match frame.into_data() {
                    Ok(data) => {
                        let out = self.transcoder.push(&data);
                        self.note_failure();
                        if out.is_empty() {
                            continue;
                        }
                        return Poll::Ready(Some(Ok(Frame::data(out))));
                    }
                    // Anthropic SSE has no trailers.
                    Err(_) => continue,
                },
                Poll::Ready(Some(Err(err))) => {
                    self.done = true;
                    let failure = if err.is::<StreamIdleTimeoutError>() {
                        crate::anthropic::stream::StreamFailure::Timeout(
                            "upstream stream idle timeout".into(),
                        )
                    } else {
                        crate::anthropic::stream::StreamFailure::Api(
                            "upstream stream failed".into(),
                        )
                    };
                    let out = self.transcoder.finish(Some(failure));
                    self.note_failure();
                    return if out.is_empty() {
                        Poll::Ready(None)
                    } else {
                        Poll::Ready(Some(Ok(Frame::data(out))))
                    };
                }
                Poll::Ready(None) => {
                    self.done = true;
                    let out = self.transcoder.finish(None);
                    self.note_failure();
                    return if out.is_empty() {
                        Poll::Ready(None)
                    } else {
                        Poll::Ready(Some(Ok(Frame::data(out))))
                    };
                }
            }
        }
    }

    fn is_end_stream(&self) -> bool {
        self.done
    }
}

#[derive(Deserialize)]
pub struct RequestFields<'a> {
    #[serde(borrow)]
    model: &'a RawValue,
    #[serde(default, borrow)]
    stream: Option<&'a RawValue>,
    #[serde(default, borrow, deserialize_with = "raw_value")]
    stream_options: Option<&'a RawValue>,
}

/// The top-level `session_id` of a JSON body when it is a string, read only
/// for an affinity router whose request named no session header. Parsed apart
/// from [`RequestFields`] so that any problem with it (another type, a
/// duplicate key) is simply no session: the body is passed through untouched
/// and a router without affinity never looks at the field.
pub fn body_session_id(body: &[u8]) -> Option<Cow<'_, str>> {
    #[derive(Deserialize)]
    struct SessionField<'a> {
        #[serde(default, borrow)]
        session_id: Option<&'a RawValue>,
    }
    let raw = serde_json::from_slice::<SessionField>(body)
        .ok()?
        .session_id?;
    match serde_json::from_str::<&str>(raw.get()) {
        Ok(text) => Some(Cow::Borrowed(text)),
        Err(_) => serde_json::from_str::<String>(raw.get())
            .ok()
            .map(Cow::Owned),
    }
}

/// Keeps an explicit JSON `null` as `Some(raw null)`: plain `Option`
/// deserialization would turn it into `None` and a splice would then add a
/// duplicate key.
fn raw_value<'de: 'a, 'a, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<&'a RawValue>, D::Error> {
    <&RawValue>::deserialize(deserializer).map(Some)
}

/// Where the client's `stream_options.include_usage` stands, with the raw
/// tokens a splice replaces.
#[derive(Debug)]
pub enum IncludeUsage<'a> {
    /// No `stream_options`, or `"stream_options": null` (the raw `null`).
    NoOptions(Option<&'a RawValue>),
    /// A `stream_options` object without `include_usage`.
    NoField(&'a RawValue),
    /// The client asked for usage.
    True,
    /// `include_usage` is `false` or `null` (the raw value).
    Off(&'a RawValue),
}

impl IncludeUsage<'_> {
    pub fn requested(&self) -> bool {
        matches!(self, Self::True)
    }
}

impl<'a> RequestFields<'a> {
    pub fn parse(body: &'a [u8]) -> Result<Self, &'static str> {
        // Derived struct deserializers also accept positional JSON arrays. Only
        // objects are valid OpenAI requests, and splicing must preserve that shape.
        if body.iter().copied().find(|b| !b.is_ascii_whitespace()) != Some(b'{') {
            return Err("Expected a JSON request object");
        }
        serde_json::from_slice(body).map_err(|err| {
            // Classify only known static field errors; never expose serde's message,
            // which may include arbitrary client input.
            let message = err.to_string();
            if message.starts_with("missing field `model`")
                || message.starts_with("duplicate field `model`")
            {
                "Expected exactly one string model field"
            } else if message.starts_with("duplicate field `stream`") {
                "Expected at most one boolean or null stream field"
            } else if message.starts_with("duplicate field `stream_options`") {
                "Expected at most one stream_options field"
            } else {
                "Invalid JSON request object"
            }
        })
    }

    pub fn model(&self) -> Result<Cow<'a, str>, serde_json::Error> {
        match serde_json::from_str::<&str>(self.model.get()) {
            Ok(model) => Ok(Cow::Borrowed(model)),
            Err(_) => serde_json::from_str::<String>(self.model.get()).map(Cow::Owned),
        }
    }

    pub fn stream(&self) -> Result<bool, serde_json::Error> {
        self.stream
            .map(|raw| serde_json::from_str::<Option<bool>>(raw.get()))
            .transpose()
            .map(|value| value.flatten().unwrap_or(false))
    }

    /// Locates `stream_options.include_usage` without re-serializing; other
    /// `stream_options` fields are ignored and preserved.
    pub fn include_usage(&self) -> Result<IncludeUsage<'a>, &'static str> {
        #[derive(Deserialize)]
        struct StreamOptions<'a> {
            #[serde(default, borrow, deserialize_with = "raw_value")]
            include_usage: Option<&'a RawValue>,
        }
        let Some(raw) = self.stream_options else {
            return Ok(IncludeUsage::NoOptions(None));
        };
        let text: &'a str = raw.get();
        if text == "null" {
            return Ok(IncludeUsage::NoOptions(Some(raw)));
        }
        if !text.starts_with('{') {
            return Err("Expected stream_options to be an object or null");
        }
        let options: StreamOptions<'a> = serde_json::from_str(text)
            .map_err(|_| "Expected at most one boolean or null stream_options.include_usage")?;
        let Some(value) = options.include_usage else {
            return Ok(IncludeUsage::NoField(raw));
        };
        match serde_json::from_str::<Option<bool>>(value.get()) {
            Ok(Some(true)) => Ok(IncludeUsage::True),
            Ok(_) => Ok(IncludeUsage::Off(value)),
            Err(_) => Err("Expected a boolean or null stream_options.include_usage"),
        }
    }

    /// Replaces the model token and, with `force_usage`, makes
    /// `stream_options.include_usage` true; every other byte is preserved.
    pub fn rewrite(
        &self,
        body: &[u8],
        upstream_model_json: &[u8],
        force_usage: Option<&IncludeUsage<'_>>,
    ) -> Bytes {
        // RawValue borrows the exact original token, including string escapes.
        let span = |raw: &RawValue| {
            let start = raw.get().as_ptr() as usize - body.as_ptr() as usize;
            start..start + raw.get().len()
        };
        let mut edits: [Option<(Range<usize>, &[u8])>; 2] =
            [Some((span(self.model), upstream_model_json)), None];
        edits[1] = match force_usage {
            None | Some(IncludeUsage::True) => None,
            Some(IncludeUsage::NoOptions(None)) => {
                let open = body
                    .iter()
                    .position(|&b| b == b'{')
                    .expect("validated object");
                Some((
                    open + 1..open + 1,
                    br#""stream_options":{"include_usage":true},"#,
                ))
            }
            Some(IncludeUsage::NoOptions(Some(null))) => {
                Some((span(null), br#"{"include_usage":true}"#))
            }
            Some(IncludeUsage::NoField(options)) => {
                let at = span(options).start + 1;
                let empty = options.get()[1..].trim_start().starts_with('}');
                let insert: &[u8] = if empty {
                    br#""include_usage":true"#
                } else {
                    br#""include_usage":true,"#
                };
                Some((at..at, insert))
            }
            Some(IncludeUsage::Off(value)) => Some((span(value), b"true")),
        };
        if let [Some(a), Some(b)] = &edits {
            if b.0.start < a.0.start {
                edits.swap(0, 1);
            }
        }
        let added: usize = edits.iter().flatten().map(|(_, new)| new.len()).sum();
        let mut output = Vec::with_capacity(body.len() + added);
        let mut at = 0;
        for (range, new) in edits.iter().flatten() {
            output.extend_from_slice(&body[at..range.start]);
            output.extend_from_slice(new);
            at = range.end;
        }
        output.extend_from_slice(&body[at..]);
        Bytes::from(output)
    }
}

/// Reports a request rejected after its model field was parsed (403 / 404 /
/// 429 / 503) under the name it called, with whatever provenance that name has.
/// Only keyed callers are reported: anonymous rejections would be unattributable.
#[allow(clippy::too_many_arguments)]
fn report_rejection(
    routing_table: &RoutingTable,
    caller: &Caller,
    request: RequestCtx,
    handles: Arc<RequestMetrics>,
    requested: &str,
    endpoint: usize,
    stream: bool,
    status: StatusCode,
    code: &'static str,
    guardrail: Option<&crate::guardrail::Decision>,
) {
    if matches!(caller, Caller::Key(_)) && routing_table.runtime.usage.enabled() {
        let called = routing_table.lookup(requested);
        UsageCapture {
            runtime: routing_table.runtime.clone(),
            caller: caller.clone(),
            request,
            handles,
            requested: bounded_requested(requested).as_ref().into(),
            alias: called.and_then(|c| c.alias.clone()),
            router: called.and_then(|c| c.router.clone()),
            model: None,
            fallback: false,
            attempts: 0,
            config_version: routing_table.version,
            endpoint,
            stream,
            status: status.as_u16(),
            error_code: code,
            guardrail_action: guardrail.map_or("", |d| d.action),
            guardrail_name: guardrail.map_or_else(|| Arc::from(""), |d| d.guardrail.clone()),
            ttft_ms: 0,
        }
        .finalize(RequestOutcome::Rejected, UsageState::Missing, None);
    }
}

#[allow(clippy::too_many_arguments)]
pub async fn forward(
    routing_table: &RoutingTable,
    client: &UpstreamClient,
    req: Request<Incoming>,
    observation: &mut Observation,
    endpoint: usize,
    caller: Caller,
    request: RequestCtx,
    body_read_timeout: Duration,
) -> Response<ProxyBody> {
    let (mut parts, incoming) = req.into_parts();
    if parts
        .headers
        .get(header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<u64>().ok())
        .is_some_and(|length| length > MAX_BODY as u64)
    {
        return error::json_for(
            endpoint,
            StatusCode::PAYLOAD_TOO_LARGE,
            "request_too_large",
            "Request body exceeds 32 MiB",
        );
    }
    observation.reading_body();
    let collected = tokio::time::timeout(
        body_read_timeout,
        Limited::new(incoming, MAX_BODY).collect(),
    )
    .await;
    observation.body_read_complete();
    let body = match collected {
        Ok(Ok(body)) => body.to_bytes(),
        Err(_) => {
            return error::json_for(
                endpoint,
                StatusCode::REQUEST_TIMEOUT,
                "request_timeout",
                "Request body read timed out",
            )
        }
        Ok(Err(err)) => {
            return if err.is::<http_body_util::LengthLimitError>() {
                error::json_for(
                    endpoint,
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "request_too_large",
                    "Request body exceeds 32 MiB",
                )
            } else {
                error::json_for(
                    endpoint,
                    StatusCode::BAD_REQUEST,
                    "invalid_request",
                    "Could not read request body",
                )
            };
        }
    };
    let multipart =
        if crate::endpoint::ENDPOINTS[endpoint].body == crate::endpoint::BodyKind::Multipart {
            match crate::multipart::Fields::from_headers(&body, &parts.headers) {
                Ok(fields) => Some(fields),
                Err(message) => {
                    return error::json_for(
                        endpoint,
                        StatusCode::BAD_REQUEST,
                        "invalid_request",
                        message,
                    )
                }
            }
        } else {
            None
        };
    if let Some(fields) = &multipart {
        parts.headers.insert(
            header::CONTENT_TYPE,
            fields
                .content_type
                .parse()
                .expect("validated multipart boundary"),
        );
    }
    let json_fields = if multipart.is_none() {
        Some(RequestFields::parse(&body))
    } else {
        None
    };
    let fields = match json_fields.transpose() {
        Ok(fields) => fields,
        Err(message) => {
            return error::json_for(
                endpoint,
                StatusCode::BAD_REQUEST,
                "invalid_request",
                message,
            )
        }
    };
    let stream = if let Some(fields) = &multipart {
        fields.stream
    } else {
        match fields.as_ref().expect("JSON").stream() {
            Ok(stream) => stream,
            Err(_) => {
                return error::json_for(
                    endpoint,
                    StatusCode::BAD_REQUEST,
                    "invalid_request",
                    "Expected a boolean or null stream field",
                )
            }
        }
    };
    let model = if let Some(fields) = &multipart {
        std::borrow::Cow::Borrowed(fields.model)
    } else {
        match fields.as_ref().expect("JSON").model() {
            Ok(model) => model,
            Err(_) => {
                return error::json_for(
                    endpoint,
                    StatusCode::BAD_REQUEST,
                    "invalid_request",
                    "Expected a string model",
                )
            }
        }
    };
    let include_usage = match fields.as_ref().map(|f| f.include_usage()).transpose() {
        Ok(value) => value.unwrap_or(IncludeUsage::True),
        Err(message) => {
            return error::json_for(
                endpoint,
                StatusCode::BAD_REQUEST,
                "invalid_request",
                message,
            )
        }
    };
    // Anthropic requires a positive integer, and the translator would otherwise
    // reject it only after routing. Checked here, before grants and limits.
    if crate::endpoint::is_messages(endpoint) {
        if let Err(message) = messages_max_tokens(body.as_ref()) {
            return error::json_for(
                endpoint,
                StatusCode::BAD_REQUEST,
                "invalid_request",
                message,
            );
        }
    }
    observation.requested(&model);
    // Before the name lookup, so denied callers cannot probe which names exist.
    if let Err(err) = auth::check_model(&caller, &model) {
        // Only for the trace: the response stays the same whether the name exists.
        if let Some(called) = routing_table.lookup(&model) {
            observation.provenance(called.alias.as_deref(), called.router.as_deref());
        }
        let handles = routing_table.rejected_model(&caller, &model, endpoint);
        observation.routed(handles.clone(), stream);
        report_rejection(
            routing_table,
            &caller,
            request,
            handles,
            &model,
            endpoint,
            stream,
            err.status(),
            err.code(),
            None,
        );
        return error::json_for(endpoint, err.status(), err.code(), err.message());
    }
    let Some(called) = routing_table.lookup(model.as_ref()) else {
        let handles = routing_table.unknown(&caller, endpoint);
        observation.routed(handles.clone(), stream);
        report_rejection(
            routing_table,
            &caller,
            request,
            handles,
            &model,
            endpoint,
            stream,
            StatusCode::NOT_FOUND,
            "model_not_found",
            None,
        );
        return error::json_for(
            endpoint,
            StatusCode::NOT_FOUND,
            "model_not_found",
            "Model not found",
        );
    };
    observation.provenance(called.alias.as_deref(), called.router.as_deref());
    if called.model_type != crate::endpoint::ENDPOINTS[endpoint].model_type {
        let handles = routing_table.rejected_model(&caller, &model, endpoint);
        observation.routed(handles.clone(), stream);
        routing_table
            .runtime
            .metrics
            .request_rejected(&called.name, "model_type_mismatch");
        report_rejection(
            routing_table,
            &caller,
            request,
            handles,
            &model,
            endpoint,
            stream,
            StatusCode::BAD_REQUEST,
            "model_type_mismatch",
            None,
        );
        return error::json_for(
            endpoint,
            StatusCode::BAD_REQUEST,
            "model_type_mismatch",
            &format!(
                "Model {:?} does not serve {}",
                crate::usage::bounded_requested(&model),
                crate::endpoint::ENDPOINTS[endpoint].path
            ),
        );
    }
    let router = &*called.target;
    // Only an affinity router reads a session id: `x-lumewarp-session-id`, then
    // another `x-session-id` or `x-<name>-session-id` header, then the JSON body field. Keep this before any
    // `parts.headers.remove`: removal reorders `HeaderMap::keys`, which the scan
    // relies on for request order.
    let session = router.affinity.as_ref().and_then(|_| {
        crate::affinity::session_hash(&parts.headers, || {
            fields.is_some().then(|| body_session_id(&body)).flatten()
        })
    });
    // The control plane's remaining budget minus what this gateway spent
    // since: holds while the control plane is unreachable (`budget.rs`).
    if let Caller::Key(key) = &caller {
        if let Some(scope) = crate::budget::exceeded(&key.budget) {
            let handles = routing_table.rejected_model(&caller, &model, endpoint);
            observation.routed(handles.clone(), stream);
            observation
                .span
                .record("lumewarp.budget_scope_kind", scope.kind());
            routing_table.runtime.metrics.budget_rejected(scope.kind());
            let err = auth::AuthError::InsufficientQuota;
            report_rejection(
                routing_table,
                &caller,
                request,
                handles,
                &model,
                endpoint,
                stream,
                err.status(),
                err.code(),
                None,
            );
            return error::json_for(endpoint, err.status(), err.code(), err.message());
        }
    }
    if let Err(limited) = routing_table.runtime.limiters.admit(&caller) {
        let handles = routing_table.rejected_model(&caller, &model, endpoint);
        observation.routed(handles.clone(), stream);
        report_rejection(
            routing_table,
            &caller,
            request,
            handles,
            &model,
            endpoint,
            stream,
            StatusCode::TOO_MANY_REQUESTS,
            "rate_limit_exceeded",
            None,
        );
        routing_table.runtime.metrics.rate_limited(limited.scope);
        return error::rate_limited_for(endpoint, limited.retry_after_secs);
    }
    // Pre-request guardrails (G1), after the request counted against rpm and
    // before any token is charged or spent: a denied request keeps its rpm
    // count, spends no budget and reaches no upstream. LLM model types only;
    // the called name, stream and include_usage stay those of the original
    // body (a rewrite that changed model/stream is refused by `guardrail`).
    let mut guardrail_decision = None;
    // The body a guardrail replaced; `body` stays the original so the fields
    // parsed from it (model/stream/include_usage/affinity) keep their spans.
    let mut rewritten_body: Option<Bytes> = None;
    if called.model_type == ModelType::Llm {
        let key_guardrails: &[Arc<crate::guardrail::Compiled>] = match &caller {
            Caller::Key(key) => &key.guardrails,
            Caller::Anonymous => &[],
        };
        if !(key_guardrails.is_empty() && called.guardrails.is_empty()) {
            let (team_id, key_id) = match &caller {
                Caller::Key(key) => (key.team_id.to_string(), key.key_id.to_string()),
                Caller::Anonymous => (String::new(), String::new()),
            };
            let info = lumewarp_plugin_host::llm_middleware::RequestInfo {
                requested: called.name.to_string(),
                served_model: None,
                team_id,
                key_id,
                endpoint: crate::metrics::API_ENDPOINTS[endpoint].to_string(),
                stream,
            };
            match crate::guardrail::run(
                key_guardrails,
                &called.guardrails,
                &info,
                include_usage.requested(),
                body.clone(),
            )
            .await
            {
                crate::guardrail::Verdict::Allow {
                    body: new_body,
                    decision,
                } => {
                    if let Some(decision) = &decision {
                        observation
                            .span
                            .record("lumewarp.guardrail", decision.guardrail.as_ref());
                        observation
                            .span
                            .record("lumewarp.guardrail_action", decision.action);
                        if decision.action == "rewritten" {
                            rewritten_body = Some(new_body);
                        }
                    }
                    guardrail_decision = decision;
                }
                crate::guardrail::Verdict::Deny {
                    message,
                    category,
                    decision,
                } => {
                    let handles = routing_table.rejected_model(&caller, &model, endpoint);
                    observation.routed(handles.clone(), stream);
                    observation
                        .span
                        .record("lumewarp.guardrail", decision.guardrail.as_ref());
                    observation
                        .span
                        .record("lumewarp.guardrail_action", decision.action);
                    observation
                        .span
                        .record("lumewarp.guardrail_category", category.as_ref());
                    routing_table
                        .runtime
                        .metrics
                        .request_rejected(&called.name, "content_policy_violation");
                    report_rejection(
                        routing_table,
                        &caller,
                        request,
                        handles,
                        &model,
                        endpoint,
                        stream,
                        StatusCode::BAD_REQUEST,
                        "content_policy_violation",
                        Some(&decision),
                    );
                    return error::json_for(
                        endpoint,
                        StatusCode::BAD_REQUEST,
                        "content_policy_violation",
                        &message,
                    );
                }
                crate::guardrail::Verdict::Unavailable { decision } => {
                    routing_table
                        .runtime
                        .metrics
                        .request_rejected(&called.name, "guardrail_unavailable");
                    let handles = routing_table.rejected_model(&caller, &model, endpoint);
                    observation.routed(handles.clone(), stream);
                    observation
                        .span
                        .record("lumewarp.guardrail", decision.guardrail.as_ref());
                    observation
                        .span
                        .record("lumewarp.guardrail_action", decision.action);
                    report_rejection(
                        routing_table,
                        &caller,
                        request,
                        handles,
                        &model,
                        endpoint,
                        stream,
                        StatusCode::SERVICE_UNAVAILABLE,
                        "guardrail_unavailable",
                        Some(&decision),
                    );
                    return error::json_for(
                        endpoint,
                        StatusCode::SERVICE_UNAVAILABLE,
                        "guardrail_unavailable",
                        "A guardrail could not be applied",
                    );
                }
            }
        }
    }
    // A rewritten body is parsed once: its model token and include_usage spans
    // point into the rewritten bytes, never into the original `body`.
    let guarded = rewritten_body.as_ref().map(|new_body| {
        let fields = RequestFields::parse(new_body).expect("the guardrail validated the rewrite");
        let usage = fields
            .include_usage()
            .expect("the guardrail validated the rewrite");
        (new_body, fields, usage)
    });
    // A guardrail rewrite can change max_tokens; the rewritten Anthropic body
    // must satisfy the same rule as the original.
    if crate::endpoint::is_messages(endpoint) {
        if let Some(new_body) = &rewritten_body {
            if let Err(message) = messages_max_tokens(new_body.as_ref()) {
                return error::json_for(
                    endpoint,
                    StatusCode::BAD_REQUEST,
                    "invalid_request",
                    message,
                );
            }
        }
    }
    // Only requests that may retry fund the global retry budget; routers
    // without a retry policy never touch its shared state.
    if router.retry.is_some() {
        routing_table.runtime.retry_budget.request();
    }
    let mut skipped = Skipped::default();
    let Some((mut guard, initial_fallback, split)) = routing_table
        .acquire_initial(
            called,
            endpoint,
            &caller,
            &parts.headers,
            session,
            &mut skipped,
        )
        .await
    else {
        let handles = routing_table.rejected_model(&caller, &model, endpoint);
        observation.routed(handles.clone(), stream);
        // Only on this failure path: no candidate was left, and the reason is
        // a missing credential on every one of them, not a recovery trial.
        let (code, message) = if router.credential_blocked() {
            (
                "upstream_credential_missing",
                "The upstream credential of this model is not available on this gateway",
            )
        } else {
            (
                "upstream_unavailable",
                "Upstream recovery trial already in progress",
            )
        };
        report_rejection(
            routing_table,
            &caller,
            request,
            handles,
            &model,
            endpoint,
            stream,
            StatusCode::SERVICE_UNAVAILABLE,
            code,
            None,
        );
        return error::json_for(endpoint, StatusCode::SERVICE_UNAVAILABLE, code, message);
    };
    if let Some(counter) = initial_fallback {
        counter.inc();
    }
    observation.routed(guard.metrics.clone(), stream);
    strip_request_headers(&mut parts.headers);
    parts.headers.remove(header::AUTHORIZATION);
    parts.extensions.clear();
    parts.version = hyper::Version::HTTP_11;
    let max_attempts = router.retry.as_ref().map_or(1, |p| {
        if p.max_attempts == 0 {
            2
        } else {
            p.max_attempts
        }
    });
    // Preserve headers only for retry-enabled routers. The ordinary single-send
    // path moves the original map and adds no replay allocation.
    let replay = (max_attempts > 1).then(|| parts.clone());
    // Resolved before a usage capture exists: an unusable request URI is a
    // client error, never a cancelled (499) usage event.
    let mut first_uri = match upstream_uri(&guard.model, &parts.uri) {
        Ok(uri) => Some(uri),
        Err(_) => {
            return error::json_for(
                endpoint,
                StatusCode::BAD_REQUEST,
                "invalid_request",
                "Invalid request URI",
            )
        }
    };
    let original_uri = parts.uri.clone();
    let mut next_parts = Some(parts);
    let deadline = router
        .retry
        .as_ref()
        .filter(|p| p.total_timeout_ms > 0)
        .map(|p| tokio::time::Instant::now() + Duration::from_millis(p.total_timeout_ms.into()));
    let mut pending = PendingCapture::new(UsageCapture {
        runtime: routing_table.runtime.clone(),
        caller: caller.clone(),
        request,
        handles: guard.metrics.clone(),
        requested: called.name.clone(),
        alias: called.alias.clone(),
        router: called.router.clone(),
        model: Some(guard.model.clone()),
        fallback: initial_fallback.is_some(),
        attempts: 0,
        config_version: routing_table.version,
        endpoint,
        stream,
        status: 499,
        error_code: "",
        guardrail_action: guardrail_decision.as_ref().map_or("", |d| d.action),
        guardrail_name: guardrail_decision
            .as_ref()
            .map_or_else(|| Arc::<str>::from(""), |d| d.guardrail.clone()),
        ttft_ms: 0,
    });
    let mut tried = [0; 5];
    // The latest upstream response kept while a later attempt runs, with the
    // reservation and translated tool names it belongs to.
    let mut last_response: Option<KeptResponse> = None;
    let mut used_fallback = initial_fallback.is_some();
    let mut current_fallback = initial_fallback;
    let mut attempt = 0usize;
    let (response, fallback_response, inject, attempt_span, tool_names) = loop {
        attempt += 1;
        pending.attempts(attempt as u32);
        tried[attempt - 1] = guard.model.label;
        let model = &guard.model;
        let inject = stream
            && crate::endpoint::ENDPOINTS[endpoint].supports_stream_options()
            && model.stream_usage_mode == StreamUsageMode::IncludeUsage
            && !include_usage.requested();
        // The mode can change between attempts: a mixed-kind router may fall
        // back from a vLLM member to an OpenAI-compatible one.
        let messages_mode = crate::endpoint::is_messages(endpoint).then(|| {
            if model.kind == UpstreamKind::Vllm {
                MessagesMode::Passthrough
            } else {
                MessagesMode::Translate
            }
        });
        let mut tool_names = None;
        let rewritten = if let Some(fields) = &multipart {
            fields.rewrite(&body, &model.upstream_model)
        } else {
            let prepared = if messages_mode == Some(MessagesMode::Passthrough) {
                // Only the model is spliced: no stream_options injection, no
                // default body and no reasoning defaults on an Anthropic body.
                let spliced = match &guarded {
                    Some((new_body, new_fields, _)) => {
                        new_fields.rewrite(new_body, &model.upstream_model_json, None)
                    }
                    None => fields.as_ref().expect("JSON").rewrite(
                        &body,
                        &model.upstream_model_json,
                        None,
                    ),
                };
                if let Some(transform) = &model.transform {
                    if let Err(rejected) = transform.check_messages(&spliced) {
                        pending.discard();
                        routing_table
                            .runtime
                            .metrics
                            .request_rejected(&model.name, rejected.reason);
                        return error::json_for(
                            endpoint,
                            StatusCode::BAD_REQUEST,
                            rejected.reason,
                            &rejected.message,
                        );
                    }
                }
                spliced
            } else if messages_mode == Some(MessagesMode::Translate) {
                let effective = guarded
                    .as_ref()
                    .map_or_else(|| body.as_ref(), |(new_body, _, _)| new_body.as_ref());
                // OpenAI's reasoning models refuse `max_tokens`; every OpenAI
                // chat model accepts `max_completion_tokens`.
                let limit = if model.kind == UpstreamKind::Openai {
                    crate::anthropic::request::OutputLimit::MaxCompletionTokens
                } else {
                    crate::anthropic::request::OutputLimit::MaxTokens
                };
                let translated = match crate::anthropic::request::to_chat(
                    effective,
                    &model.upstream_model_json,
                    limit,
                ) {
                    Ok(translated) => translated,
                    Err(invalid) => {
                        // No upstream call and no retry: the client's body
                        // cannot be expressed as chat completions.
                        pending.discard();
                        return error::json_for(
                            endpoint,
                            StatusCode::BAD_REQUEST,
                            "invalid_request",
                            &invalid.message,
                        );
                    }
                };
                for field in &translated.dropped {
                    routing_table.runtime.metrics.messages_dropped(field);
                }
                tool_names = Some(translated.tool_names);
                translated.body
            } else {
                match &guarded {
                    // A guardrail replaced the body: splice into the rewritten bytes
                    // with spans taken from them.
                    Some((new_body, new_fields, new_usage)) => new_fields.rewrite(
                        new_body,
                        &model.upstream_model_json,
                        inject.then_some(new_usage),
                    ),
                    None => fields.as_ref().expect("JSON").rewrite(
                        &body,
                        &model.upstream_model_json,
                        inject.then_some(&include_usage),
                    ),
                }
            };
            // A translated body is a chat body from here on: the router's reasoning
            // default and the member's transform run exactly as on
            // /v1/chat/completions. A passthrough Anthropic body is left alone,
            // and a passthrough model never gets default_body/reasoning.
            let prepared = if messages_mode == Some(MessagesMode::Passthrough)
                || model.model_type == ModelType::Passthrough
            {
                prepared
            } else {
                let transform_endpoint = if messages_mode.is_some() {
                    crate::endpoint::endpoint_index("/v1/chat/completions")
                } else {
                    endpoint
                };
                // The called router's default level goes in before the member's own
                // transform, so a mapped member maps it, strip removes it and
                // passthrough forwards it. The client's own value always wins.
                let rewritten = match router.reasoning_default_level.as_deref() {
                    Some(level)
                        if crate::endpoint::ENDPOINTS[endpoint].model_type == ModelType::Llm =>
                    {
                        match crate::transform::inject_reasoning_default(
                            prepared,
                            transform_endpoint,
                            level,
                        ) {
                            Ok(body) => body,
                            Err(rejected) => {
                                pending.discard();
                                routing_table
                                    .runtime
                                    .metrics
                                    .request_rejected(&model.name, rejected.reason);
                                return error::json_for(
                                    endpoint,
                                    StatusCode::BAD_REQUEST,
                                    rejected.reason,
                                    &rejected.message,
                                );
                            }
                        }
                    }
                    _ => prepared,
                };
                // Per attempt: the model serving it decides its own body rules.
                match &model.transform {
                    None => rewritten,
                    Some(transform) => {
                        match transform.apply_endpoint(rewritten, transform_endpoint) {
                            Ok(body) => body,
                            Err(rejected) => {
                                pending.discard();
                                routing_table
                                    .runtime
                                    .metrics
                                    .request_rejected(&model.name, rejected.reason);
                                return error::json_for(
                                    endpoint,
                                    StatusCode::BAD_REQUEST,
                                    rejected.reason,
                                    &rejected.message,
                                );
                            }
                        }
                    }
                }
            };
            crate::request_body::RequestBody::from(prepared)
        };
        let mut parts = next_parts
            .take()
            .unwrap_or_else(|| replay.as_ref().expect("retry template").clone());
        // Taken on every iteration so a translate first attempt never leaves a
        // stale precomputed URI for a later fallback.
        let precomputed = first_uri.take();
        let uri = if messages_mode == Some(MessagesMode::Translate) {
            // The compiled messages slot already points at chat/completions;
            // the query belongs to the Anthropic path only.
            Ok(model.endpoints[endpoint].clone())
        } else {
            match precomputed {
                Some(uri) => Ok(uri),
                None => upstream_uri(model, &original_uri),
            }
        };
        parts.uri = match uri {
            Ok(uri) => uri,
            Err(_) => {
                pending.discard();
                return error::json_for(
                    endpoint,
                    StatusCode::BAD_REQUEST,
                    "invalid_request",
                    "Invalid request URI",
                );
            }
        };
        if messages_mode == Some(MessagesMode::Translate) {
            strip_anthropic_headers(&mut parts.headers);
        }
        // A failed upstream-auth plugin call is an attempt that never reached
        // the upstream: it may retry or fall back like a connect error, it is
        // recorded in usage as a 502, and it gives the model no breaker
        // verdict or latency sample (the plugin, not the model, failed).
        let mut auth_failed = false;
        if let Some(auth) = &model.auth {
            // The exact bytes this attempt sends, copied only when the plugin
            // declared that it reads the body.
            let auth_body = auth.needs_body().then(|| rewritten.to_bytes());
            if let Err(failure) = crate::upstream_auth::authorize_llm(
                auth,
                &parts.uri,
                &parts.method,
                auth_body.as_deref().unwrap_or_default(),
                &mut parts.headers,
            )
            .await
            {
                // The plugin's own text stays in the log; the client learns
                // only that outbound authentication failed.
                tracing::warn!(
                    upstream = %auth.upstream,
                    plugin = %auth.plugin.name,
                    kind = failure.label(),
                    "LLM upstream auth failed"
                );
                auth_failed = true;
            }
        }
        if let Some(value) = &model.authorization {
            parts.headers.insert(header::AUTHORIZATION, value.clone());
        }
        parts.headers.insert(header::HOST, model.host.clone());
        // A compressed body can be neither rewritten nor metered. Per attempt:
        // the retry template keeps the client's header for a fast-path model.
        if needs_rewrite(&called.name, model) || messages_mode == Some(MessagesMode::Translate) {
            parts.headers.remove(header::ACCEPT_ENCODING);
        }
        let span = if observation.otel {
            tracing::info_span!(parent: &observation.span, "upstream_attempt",
                model = %model.name, upstream = &*model.upstream,
                upstream_model = &*model.upstream_model, attempt,
                fallback = used_fallback, outcome = tracing::field::Empty,
                upstream_status = tracing::field::Empty)
        } else {
            tracing::Span::none()
        };
        if let Some(mode) = messages_mode {
            span.record("lumewarp.messages.mode", mode.label());
        }
        if observation.otel {
            let _entered = span.enter();
            telemetry::inject(&mut parts.headers);
        }
        let upstream_request = Request::from_parts(parts, rewritten);
        // `capped`: the router's total_timeout, not the model's own
        // timeout, bounds this attempt.
        let (timeout, capped) = match deadline {
            Some(end) => {
                let left = end.saturating_duration_since(tokio::time::Instant::now());
                if left < model.timeout {
                    (left, true)
                } else {
                    (model.timeout, false)
                }
            }
            None => (model.timeout, false),
        };
        observation
            .upstream_started
            .get_or_insert_with(Instant::now);
        // Only models behind a LOWEST_LATENCY router pay for a clock read.
        let attempt_started = model.track_latency.then(Instant::now);
        observation.served(model, attempt, used_fallback);
        let result = if auth_failed {
            drop(upstream_request);
            None
        } else {
            // Counted per attempt that reaches dispatch; a translation that
            // failed before this point has no mode to report.
            if let Some(mode) = messages_mode {
                routing_table.runtime.metrics.messages_attempt(mode.label());
            }
            Some(
                tokio::time::timeout(timeout, client.request(upstream_request))
                    .instrument(span.clone())
                    .await,
            )
        };
        let (response, outcome, retryable, error_status) = match result {
            // Nothing was sent; `outcome` is unused for an auth failure.
            None => (None, 2, true, StatusCode::BAD_GATEWAY),
            Some(result) => match result {
                Ok(Ok(response)) => {
                    let status = response.status();
                    span.record("upstream_status", status.as_u16());
                    let retryable = retry_status(router.retry.as_ref(), status.as_u16());
                    if matches!(status.as_u16(), 429 | 503) {
                        if let Some(delay) = response
                            .headers()
                            .get(header::RETRY_AFTER)
                            .and_then(|v| v.to_str().ok())
                            .and_then(|v| retry_after(v, SystemTime::now()))
                        {
                            guard.model.breaker.retry_after.fetch_max(
                                clock::mono_ms()
                                    .saturating_add(cooldown_ms(delay, guard.model.circuit)),
                                std::sync::atomic::Ordering::Relaxed,
                            );
                        }
                    }
                    let outcome = if status.is_success() {
                        0
                    } else if retryable {
                        1
                    } else {
                        5
                    };
                    (
                        Some(response),
                        outcome,
                        retryable && !stream,
                        StatusCode::BAD_GATEWAY,
                    )
                }
                Ok(Err(err)) => {
                    guard.metrics.upstream_error(if err.is_connect() {
                        UpstreamError::Connect
                    } else {
                        UpstreamError::Protocol
                    });
                    (None, 2, true, StatusCode::BAD_GATEWAY)
                }
                Err(_) => {
                    guard.metrics.upstream_error(UpstreamError::Timeout);
                    (None, 3, true, StatusCode::GATEWAY_TIMEOUT)
                }
            },
        };
        if auth_failed {
            span.record("outcome", "auth_failed");
        } else {
            guard.metrics.attempts[outcome].inc();
            span.record("outcome", ATTEMPT_OUTCOMES[outcome]);
        }
        // An attempt cut short by the router's total_timeout says nothing
        // about the model: no breaker verdict, no latency sample (it
        // still counts as outcome="timeout" in the attempts metric).
        let cut_short = (outcome == 3 && capped) || auth_failed;
        let failed = matches!(outcome, 2 | 3)
            || (outcome == 1
                && response
                    .as_ref()
                    .is_some_and(|r| r.status().is_server_error() || r.status().as_u16() == 429));
        if let Some(started) = attempt_started.filter(|_| !cut_short) {
            // Successes feed the EWMA; breaker-worthy failures add a penalty;
            // client errors (4xx other than 429) say nothing about latency.
            if outcome == 0 {
                guard.model.latency.success(started.elapsed());
            } else if failed {
                guard.model.latency.failure(started.elapsed());
            }
        }
        // Left unfinished, a cut-short half-open trial is abandoned on drop.
        if !cut_short {
            guard.complete(failed);
        }
        if retryable
            && attempt < max_attempts as usize
            && deadline.is_none_or(|end| tokio::time::Instant::now() < end)
        {
            let headers = &replay.as_ref().expect("retries keep a template").headers;
            if let Some((next, fallback)) = routing_table
                .retry(
                    called,
                    endpoint,
                    &caller,
                    headers,
                    &tried[..attempt],
                    split,
                    session,
                    &mut skipped,
                )
                .await
            {
                if routing_table.runtime.retry_budget.take() {
                    if let Some(counter) = fallback {
                        if !current_fallback.is_some_and(|previous| std::ptr::eq(previous, counter))
                        {
                            counter.inc();
                        }
                    }
                    current_fallback = fallback;
                    let previous = std::mem::replace(&mut guard, next);
                    match response {
                        // Keep the response with its own reservation: it may
                        // still be the final answer. Replacing an older kept
                        // response releases that one's slot.
                        Some(response) => {
                            last_response = Some(KeptResponse {
                                response,
                                fallback: used_fallback,
                                inject,
                                guard: previous,
                                tool_names: tool_names.take(),
                            })
                        }
                        // Releases the abandoned attempt's in-flight slot.
                        None => drop(previous),
                    }
                    used_fallback = fallback.is_some();
                    observation.routed(guard.metrics.clone(), stream);
                    let mut capture = pending.take();
                    capture.handles = guard.metrics.clone();
                    capture.model = Some(guard.model.clone());
                    capture.fallback = used_fallback;
                    pending = PendingCapture::new(capture);
                    continue;
                }
                router.budget_exhausted.inc();
            }
        }
        if let Some(response) = response {
            break (response, used_fallback, inject, span, tool_names);
        }
        match last_response.take() {
            Some(KeptResponse {
                response,
                fallback,
                inject,
                guard: kept,
                tool_names: kept_tool_names,
            }) => {
                // The earlier attempt's response is the answer: account it to
                // that attempt's model and release this failed one.
                guard = kept;
                observation.routed(guard.metrics.clone(), stream);
                let mut capture = pending.take();
                capture.handles = guard.metrics.clone();
                capture.model = Some(guard.model.clone());
                capture.fallback = fallback;
                pending = PendingCapture::new(capture);
                break (response, fallback, inject, span, kept_tool_names);
            }
            None => {
                let mut capture = pending.take();
                capture.status = error_status.as_u16();
                capture.error_code = if auth_failed {
                    "upstream_auth_failed"
                } else if error_status == StatusCode::GATEWAY_TIMEOUT {
                    "upstream_timeout"
                } else {
                    "upstream_error"
                };
                guard.metrics.observe_attempts(attempt);
                capture.finalize(RequestOutcome::UpstreamError, UsageState::Missing, None);
                return if auth_failed {
                    error::json_for(
                        endpoint,
                        StatusCode::BAD_GATEWAY,
                        "upstream_auth_failed",
                        "Upstream authentication failed",
                    )
                } else if error_status == StatusCode::GATEWAY_TIMEOUT {
                    error::json_for(
                        endpoint,
                        error_status,
                        "upstream_timeout",
                        "Upstream response timed out",
                    )
                } else {
                    error::json_for(
                        endpoint,
                        error_status,
                        "upstream_error",
                        "Upstream connection failed",
                    )
                };
            }
        }
    };
    guard.metrics.observe_attempts(attempt);
    observation.headers_received = Some(Instant::now());
    observation.served(&guard.model, attempt, fallback_response);
    let (mut parts, body) = response.into_parts();
    strip_response_headers(&mut parts.headers);
    let messages_mode = crate::endpoint::is_messages(endpoint).then(|| {
        if guard.model.kind == UpstreamKind::Vllm {
            MessagesMode::Passthrough
        } else {
            MessagesMode::Translate
        }
    });
    if messages_mode == Some(MessagesMode::Translate) {
        // `pending` stays armed while a body is read whole below, so a client
        // that disconnects meanwhile is still recorded (as cancelled).
        let mode_tool_names = tool_names.expect("a translated attempt carries its tool names");
        let status = parts.status;
        if !status.is_success() {
            // The upstream's OpenAI error, wrapped in Anthropic's envelope with
            // the same status and headers (`Retry-After` included).
            let raw = if content_encoded(&parts.headers) {
                Bytes::from_static(b"upstream error")
            } else {
                collect_body(
                    body,
                    routing_table.runtime.stream_idle_timeout(),
                    attempt_span.clone(),
                )
                .await
                .unwrap_or_else(|_| Bytes::from_static(b"upstream error"))
            };
            drop(guard);
            let mut capture = pending.take();
            capture.status = status.as_u16();
            let outcome = if status.is_server_error() {
                RequestOutcome::UpstreamError
            } else {
                RequestOutcome::Completed
            };
            capture.finalize(outcome, UsageState::Missing, None);
            return anthropic_upstream_error(parts, &raw);
        }
        if content_encoded(&parts.headers) {
            drop(guard);
            let mut capture = pending.take();
            capture.status = StatusCode::BAD_GATEWAY.as_u16();
            capture.error_code = "upstream_error";
            capture.finalize(RequestOutcome::UpstreamError, UsageState::Invalid, None);
            return error::json_for(
                endpoint,
                StatusCode::BAD_GATEWAY,
                "upstream_error",
                "The upstream compressed a response that must be translated",
            );
        }
        if stream {
            let mut capture = pending.take();
            capture.status = status.as_u16();
            parts.headers.insert(
                header::CONTENT_TYPE,
                "text/event-stream".parse().expect("static header value"),
            );
            let inner = MeteredBody {
                body: IdleBody::new(
                    body,
                    routing_table.runtime.stream_idle_timeout(),
                    attempt_span,
                ),
                guard: Some(guard),
                // Chat bytes: the transcoder consumes them and emits only
                // Anthropic events, so the meter never strips here.
                meter: Meter::Sse(SseFilter::new(false)),
                capture: Some(capture),
                end: None,
                held: None,
                first_frame: None,
            };
            let body = TranscodedBody {
                body: inner,
                transcoder: crate::anthropic::stream::Transcoder::new(
                    &called.name,
                    mode_tool_names,
                ),
                done: false,
            };
            return Response::from_parts(parts, body.boxed_unsync());
        }
        // Non-stream: the chat JSON must be read whole and translated. The
        // meter reads the upstream chat bytes exactly as on chat completions.
        let raw = match collect_body(
            body,
            routing_table.runtime.stream_idle_timeout(),
            attempt_span,
        )
        .await
        {
            Ok(raw) => raw,
            Err(err) => {
                guard.metrics.upstream_error(UpstreamError::Stream);
                drop(guard);
                let mut capture = pending.take();
                capture.status = StatusCode::BAD_GATEWAY.as_u16();
                capture.error_code = if err.is::<StreamIdleTimeoutError>() {
                    "stream_idle_timeout"
                } else {
                    "upstream_error"
                };
                capture.finalize(RequestOutcome::UpstreamError, UsageState::Missing, None);
                return error::json_for(
                    endpoint,
                    StatusCode::BAD_GATEWAY,
                    "upstream_error",
                    "Could not read the upstream response",
                );
            }
        };
        drop(guard);
        let mut capture = pending.take();
        capture.status = status.as_u16();
        let mut tee = Tee::default();
        tee.push(&raw);
        let (state, tokens) = captured_state(tee.finish());
        let converted =
            match crate::anthropic::response::from_chat(&raw, &called.name, &mode_tool_names) {
                Ok(converted) => converted,
                Err(malformed) => {
                    capture.status = StatusCode::BAD_GATEWAY.as_u16();
                    capture.error_code = "upstream_error";
                    capture.finalize(RequestOutcome::UpstreamError, UsageState::Missing, None);
                    return error::json_for(
                        endpoint,
                        StatusCode::BAD_GATEWAY,
                        "upstream_error",
                        &malformed.to_string(),
                    );
                }
            };
        capture.finalize(RequestOutcome::Completed, state, tokens);
        parts.headers.insert(
            header::CONTENT_TYPE,
            "application/json".parse().expect("static header value"),
        );
        return Response::from_parts(parts, full_body(converted));
    }
    let mut capture = pending.take();
    capture.status = parts.status.as_u16();
    let meter = Meter::select(
        &parts,
        stream,
        inject,
        include_usage.requested(),
        endpoint,
        messages_mode == Some(MessagesMode::Passthrough),
    );
    let rewriter = if parts.status.is_success() && needs_rewrite(&called.name, &guard.model) {
        match rewrite_format(&parts.headers, stream) {
            None => None,
            Some(_) if content_encoded(&parts.headers) => {
                routing_table
                    .runtime
                    .metrics
                    .response_rewrite_compressed(&guard.model.name);
                None
            }
            Some(format) => {
                strip_representation_fields(&mut parts.headers);
                let rewriter = ModelRewriter::new(
                    Bytes::from(serde_json::to_vec(&*called.name).expect("name serializes")),
                    format == BodyFormat::Sse,
                )
                .nested_response(
                    crate::endpoint::ENDPOINTS[endpoint].label == "responses"
                        && format == BodyFormat::Sse,
                );
                // `nested_message` and `nested_response` select the same
                // mode, so only the messages endpoint may call the former.
                let rewriter = if crate::endpoint::is_messages(endpoint) {
                    rewriter.nested_message(true)
                } else {
                    rewriter
                };
                Some(rewriter)
            }
        }
    } else {
        None
    };
    // The meter reads the upstream's bytes, before the rewrite; forwarded bytes
    // go through the SSE filter first, which only ever drops whole events.
    let body = MeteredBody {
        body: IdleBody::new(
            body,
            routing_table.runtime.stream_idle_timeout(),
            attempt_span,
        ),
        guard: Some(guard),
        meter,
        capture: Some(capture),
        end: None,
        held: None,
        first_frame: None,
    };
    let body = match rewriter {
        Some(rewriter) => RewriteBody::new(body, rewriter).boxed_unsync(),
        None => body.boxed_unsync(),
    };
    Response::from_parts(parts, body)
}

/// Whether a response from `model` must have its `model` rewritten for a client
/// that called `called`. The fast path, when the names match, never scans and
/// keeps `Content-Length` and the client's `Accept-Encoding`.
fn needs_rewrite(called: &str, model: &Model) -> bool {
    called != &*model.upstream_model
}

/// Whether any content coding other than `identity` applies, across every
/// `Content-Encoding` field and every item of their lists.
fn content_encoded(headers: &HeaderMap) -> bool {
    headers
        .get_all(header::CONTENT_ENCODING)
        .iter()
        .flat_map(|value| value.as_bytes().split(|&byte| byte == b','))
        .map(<[u8]>::trim_ascii)
        .any(|coding| !coding.is_empty() && !coding.eq_ignore_ascii_case(b"identity"))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum BodyFormat {
    Json,
    Sse,
}

/// How to scan a response for its `model`; `None` leaves it opaque. Only a
/// declared JSON or SSE media type is scanned, whatever the request's `stream`
/// flag. Compatible servers do not all declare one, so without `Content-Type`
/// the flag decides. Conflicting `Content-Type` fields are opaque.
fn rewrite_format(headers: &HeaderMap, stream: bool) -> Option<BodyFormat> {
    let mut fields = headers.get_all(header::CONTENT_TYPE).iter();
    let Some(field) = fields.next() else {
        return Some(if stream {
            BodyFormat::Sse
        } else {
            BodyFormat::Json
        });
    };
    if fields.next().is_some() {
        return None;
    }
    let value = field.as_bytes();
    let media_type = value
        .split(|&byte| byte == b';')
        .next()
        .unwrap_or(value)
        .trim_ascii();
    if media_type.eq_ignore_ascii_case(b"text/event-stream") {
        return Some(BodyFormat::Sse);
    }
    if media_type.eq_ignore_ascii_case(b"application/json") {
        return Some(BodyFormat::Json);
    }
    const PREFIX: &[u8] = b"application/";
    const SUFFIX: &[u8] = b"+json";
    let structured = media_type.len() > PREFIX.len() + SUFFIX.len()
        && media_type[..PREFIX.len()].eq_ignore_ascii_case(PREFIX)
        && media_type[media_type.len() - SUFFIX.len()..].eq_ignore_ascii_case(SUFFIX);
    structured.then_some(BodyFormat::Json)
}

fn retry_status(policy: Option<&lumewarp_proto::config::v1::RetryPolicy>, status: u16) -> bool {
    match policy {
        Some(p) if !p.retry_on_status.is_empty() => p.retry_on_status.contains(&u32::from(status)),
        _ => matches!(status, 429 | 502 | 503 | 504),
    }
}

/// Longest `Retry-After` cooldown honoured.
const MAX_COOLDOWN_MS: u64 = 60_000;

/// A model's `Retry-After` cooldown in ms: at most 60 s, and never
/// longer than its breaker's open interval when one is configured.
fn cooldown_ms(delay: Duration, circuit: Option<CircuitBreaker>) -> u64 {
    let ms = u64::try_from(delay.as_millis())
        .unwrap_or(u64::MAX)
        .min(MAX_COOLDOWN_MS);
    circuit.map_or(ms, |config| ms.min(Breaker::open_ms(&config)))
}

fn retry_after(value: &str, now: SystemTime) -> Option<Duration> {
    let value = value.trim();
    if !value.is_empty() && value.bytes().all(|b| b.is_ascii_digit()) {
        return value.parse().ok().map(Duration::from_secs);
    }
    httpdate::parse_http_date(value)
        .ok()
        .map(|at| at.duration_since(now).unwrap_or_default())
}

#[cfg(test)]
mod resilience_tests {
    use super::*;
    use lumewarp_proto::config::v1::RetryPolicy;

    #[test]
    fn retry_status_defaults_and_explicit_override() {
        for status in [429, 502, 503, 504] {
            assert!(retry_status(None, status));
        }
        for status in [200, 400, 500] {
            assert!(!retry_status(None, status));
        }
        let policy = RetryPolicy {
            retry_on_status: vec![500],
            ..Default::default()
        };
        assert!(retry_status(Some(&policy), 500));
        assert!(!retry_status(Some(&policy), 503));
    }

    #[test]
    fn retry_after_seconds_dates_and_invalid_values() {
        let now = SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000);
        assert_eq!(retry_after(" 30 ", now), Some(Duration::from_secs(30)));
        assert_eq!(
            retry_after(&httpdate::fmt_http_date(now + Duration::from_secs(10)), now),
            Some(Duration::from_secs(10))
        );
        assert_eq!(
            retry_after(&httpdate::fmt_http_date(now - Duration::from_secs(1)), now),
            Some(Duration::ZERO)
        );
        for value in ["", "-1", "1.5", "tomorrow", "18446744073709551616"] {
            assert_eq!(retry_after(value, now), None);
        }
    }

    #[test]
    fn retry_after_cooldown_is_clamped() {
        let s = Duration::from_secs;
        assert_eq!(cooldown_ms(s(10), None), 10_000);
        assert_eq!(cooldown_ms(s(3600), None), MAX_COOLDOWN_MS);
        assert_eq!(cooldown_ms(Duration::MAX, None), MAX_COOLDOWN_MS);
        let breaker = |open_ms| {
            Some(CircuitBreaker {
                failure_threshold: 1,
                open_ms,
            })
        };
        assert_eq!(cooldown_ms(s(120), breaker(5_000)), 5_000);
        assert_eq!(cooldown_ms(s(2), breaker(5_000)), 2_000);
        // open_ms 0 is the 30 s default.
        assert_eq!(cooldown_ms(s(120), breaker(0)), 30_000);
    }
}

fn upstream_uri(model: &Model, request: &Uri) -> Result<Uri, hyper::http::Error> {
    let index = crate::endpoint::endpoint_index(request.path());
    let endpoint = &model.endpoints[index];
    let Some(query) = request.query() else {
        return Ok(endpoint.clone());
    };
    let mut parts = endpoint.clone().into_parts();
    parts.path_and_query = Some(format!("{}?{query}", endpoint.path()).parse()?);
    Ok(Uri::from_parts(parts)?)
}

fn strip_headers(headers: &mut HeaderMap) {
    // Connection may nominate additional hop-by-hop fields, not just standard ones.
    if headers.contains_key(header::CONNECTION) {
        let nominated: Vec<HeaderName> = headers
            .get_all(header::CONNECTION)
            .iter()
            .filter_map(|v| v.to_str().ok())
            .flat_map(|v| v.split(','))
            .filter_map(|name| HeaderName::from_bytes(name.trim().as_bytes()).ok())
            .collect();
        for name in nominated {
            headers.remove(name);
        }
    }
    for name in [
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
    ] {
        headers.remove(name);
    }
    // The common path has neither Connection nominations nor proxy-* fields and
    // allocates nothing. Uncommon custom proxy headers are removed one at a time.
    loop {
        let name = headers
            .keys()
            .find(|name| name.as_str().starts_with("proxy-"))
            .cloned();
        let Some(name) = name else { break };
        headers.remove(name);
    }
}

fn strip_request_headers(headers: &mut HeaderMap) {
    strip_headers(headers);
    // `x-api-key` is an inbound credential only; it never reaches an upstream.
    for name in [
        "expect",
        "openai-organization",
        "openai-project",
        "x-api-key",
    ] {
        headers.remove(name);
    }
}

fn strip_response_headers(headers: &mut HeaderMap) {
    strip_headers(headers);
    for name in ["set-cookie", "openai-organization", "openai-project"] {
        headers.remove(name);
    }
}

/// How a response body is metered.
enum Meter {
    /// Nothing to read: error status, or a passthrough stream the client did
    /// not ask usage for. Reported MISSING.
    Off,
    Sse(SseFilter),
    Json(Tee),
    /// Content-encoded body; not decompressed. Reported INVALID.
    Encoded,
}

impl Meter {
    fn select(
        parts: &hyper::http::response::Parts,
        stream: bool,
        inject: bool,
        requested: bool,
        endpoint: usize,
        messages_passthrough: bool,
    ) -> Self {
        if !parts.status.is_success() {
            return Self::Off;
        }
        // Before choosing a parser: compressed bytes are never parsed or
        // filtered, whatever the content type.
        if content_encoded(&parts.headers) {
            return Self::Encoded;
        }
        // vLLM's native Messages response: usage sits in `message_start` and
        // `message_delta`, and every event is forwarded untouched.
        if messages_passthrough {
            return match rewrite_format(&parts.headers, stream) {
                Some(BodyFormat::Json) => Self::Json(Tee::default()),
                Some(BodyFormat::Sse) => Self::Sse(SseFilter::anthropic()),
                None if !stream => Self::Json(Tee::default()),
                None => Self::Sse(SseFilter::anthropic()),
            };
        }
        // The same reading of the body as the rewrite.
        match rewrite_format(&parts.headers, stream) {
            Some(BodyFormat::Json) => Self::Json(Tee::default()),
            Some(BodyFormat::Sse)
                if inject
                    || requested
                    || !stream
                    || !crate::endpoint::ENDPOINTS[endpoint].supports_stream_options() =>
            {
                Self::Sse(SseFilter::new(inject))
            }
            Some(BodyFormat::Sse) => Self::Off,
            // Opaque: only ever observed. Tokens are still read if they are
            // there, but the filter does not strip, so bytes and length stay.
            None if crate::endpoint::ENDPOINTS[endpoint].body
                == crate::endpoint::BodyKind::Multipart =>
            {
                Self::Off
            }
            None if !stream => Self::Json(Tee::default()),
            None if inject || requested => Self::Sse(SseFilter::new(false)),
            None => Self::Off,
        }
    }

    fn holds_bytes(&self) -> bool {
        matches!(self, Self::Sse(filter) if filter.holds_bytes())
    }

    fn rewrites(&self) -> bool {
        matches!(self, Self::Sse(filter) if filter.strips())
    }
}

/// Response extension carrying the process-wide stream idle deadline to the MCP
/// relay, which builds its body without a `Runtime` borrow.
#[derive(Clone, Copy, Debug)]
pub struct StreamIdleTimeout(pub Duration);

/// The body error a [`IdleBody`] or [`MeteredBody`] returns on expiry.
#[derive(Debug)]
pub struct StreamIdleTimeoutError;

impl fmt::Display for StreamIdleTimeoutError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("upstream stream idle timeout")
    }
}

impl Error for StreamIdleTimeoutError {}

/// Bounds the gap between upstream frames. The timer exists only when enabled
/// and restarts at the first poll after each frame, so time the downstream
/// spends not polling (a slow client, backpressure) never counts as upstream
/// silence; a timeout yields one error frame, then EOF.
pub struct IdleBody<B> {
    inner: B,
    timeout: Duration,
    deadline: Option<Pin<Box<Sleep>>>,
    span: tracing::Span,
    timed_out: bool,
    /// A frame was handed out: restart the deadline at the next poll.
    restart: bool,
}

impl<B> IdleBody<B> {
    pub fn new(inner: B, timeout: Duration, span: tracing::Span) -> Self {
        Self {
            inner,
            timeout,
            deadline: (!timeout.is_zero()).then(|| Box::pin(tokio::time::sleep(timeout))),
            span,
            timed_out: false,
            restart: true,
        }
    }

    fn reset(&mut self) {
        if let Some(deadline) = self.deadline.as_mut() {
            deadline
                .as_mut()
                .reset(tokio::time::Instant::now() + self.timeout);
        }
    }

    fn expire(&mut self) -> BoxError {
        self.timed_out = true;
        tracing::warn!(
            parent: &self.span,
            error_code = "stream_idle_timeout",
            "upstream stream idle timeout"
        );
        Box::new(StreamIdleTimeoutError)
    }
}

impl<B> Body for IdleBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    type Data = Bytes;
    type Error = BoxError;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        if self.timed_out {
            return Poll::Ready(None);
        }
        if std::mem::take(&mut self.restart) {
            self.reset();
        }
        match Pin::new(&mut self.inner).poll_frame(cx) {
            Poll::Pending => {
                if let Some(deadline) = self.deadline.as_mut() {
                    if deadline.as_mut().poll(cx).is_ready() {
                        let error = self.expire();
                        return Poll::Ready(Some(Err(error)));
                    }
                }
                Poll::Pending
            }
            Poll::Ready(Some(Ok(frame))) => {
                self.restart = true;
                Poll::Ready(Some(Ok(frame)))
            }
            Poll::Ready(Some(Err(error))) => Poll::Ready(Some(Err(error.into()))),
            Poll::Ready(None) => Poll::Ready(None),
        }
    }

    fn is_end_stream(&self) -> bool {
        self.timed_out || self.inner.is_end_stream()
    }

    fn size_hint(&self) -> SizeHint {
        self.inner.size_hint()
    }
}

/// Upstream response body: meters usage while forwarding, holds the model
/// reservation until EOF / error / drop, and finalizes the usage capture
/// exactly once when dropped.
struct MeteredBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    body: IdleBody<B>,
    guard: Option<InFlight>,
    meter: Meter,
    capture: Option<UsageCapture>,
    /// Set when the upstream body ended (EOF or error).
    end: Option<RequestOutcome>,
    /// A trailers frame waiting behind flushed SSE bytes.
    held: Option<Frame<Bytes>>,
    /// When the first non-empty data frame of a successful stream was
    /// forwarded: the usage event's `ttft_ms`.
    first_frame: Option<Instant>,
}

impl<B> MeteredBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    fn release(&mut self) -> Option<InFlight> {
        self.guard.take()
    }

    fn meter(&mut self, data: Bytes) -> Bytes {
        match &mut self.meter {
            Meter::Sse(filter) => filter.push(data),
            Meter::Json(tee) => {
                tee.push(&data);
                data
            }
            Meter::Off | Meter::Encoded => data,
        }
    }

    /// Upstream EOF: returns bytes still held by the SSE filter.
    fn eof(&mut self) -> Bytes {
        self.end = Some(RequestOutcome::Completed);
        self.release();
        match &mut self.meter {
            Meter::Sse(filter) => filter.push_eof(),
            _ => Bytes::new(),
        }
    }

    fn finalize(&mut self) {
        let Some(capture) = self.capture.take() else {
            return;
        };
        let end = self.end.or_else(|| {
            // Never polled to EOF, but nothing was left (e.g. an empty body).
            (self.body.is_end_stream() && !self.meter.holds_bytes())
                .then_some(RequestOutcome::Completed)
        });
        let mut capture = capture;
        if let Some(at) = self.first_frame {
            capture.ttft_ms = u32::try_from(
                at.saturating_duration_since(capture.request.started)
                    .as_millis(),
            )
            .unwrap_or(u32::MAX);
        }
        let completed = end == Some(RequestOutcome::Completed);
        let outcome = match end {
            Some(RequestOutcome::Completed) if capture.status >= 500 => {
                RequestOutcome::UpstreamError
            }
            Some(outcome) => outcome,
            None => RequestOutcome::ClientCancelled,
        };
        let (captured, partial) = match std::mem::replace(&mut self.meter, Meter::Off) {
            Meter::Sse(filter) => (filter.captured(), !completed),
            Meter::Json(tee) if completed => (tee.finish(), false),
            Meter::Json(_) => (Captured::Missing, true),
            Meter::Encoded => (Captured::Invalid, false),
            Meter::Off => (Captured::Missing, false),
        };
        let (state, tokens) = match captured {
            Captured::Reported(tokens) => (UsageState::Reported, Some(tokens)),
            Captured::Invalid => (UsageState::Invalid, None),
            Captured::Missing if partial => (UsageState::Partial, None),
            Captured::Missing => (UsageState::Missing, None),
        };
        capture.finalize(outcome, state, tokens);
    }
}

impl<B> Drop for MeteredBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    fn drop(&mut self) {
        self.finalize();
    }
}

impl<B> Body for MeteredBody<B>
where
    B: Body<Data = Bytes> + Unpin,
    B::Error: Into<BoxError>,
{
    type Data = Bytes;
    type Error = BoxError;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, BoxError>>> {
        let this = &mut *self;
        if let Some(frame) = this.held.take() {
            return Poll::Ready(Some(Ok(frame)));
        }
        if this.end.is_some() {
            return Poll::Ready(None);
        }
        loop {
            match Pin::new(&mut this.body).poll_frame(cx) {
                Poll::Pending => return Poll::Pending,
                Poll::Ready(None) => {
                    let tail = this.eof();
                    return if tail.is_empty() {
                        Poll::Ready(None)
                    } else {
                        Poll::Ready(Some(Ok(Frame::data(tail))))
                    };
                }
                Poll::Ready(Some(Err(err))) => {
                    this.end = Some(RequestOutcome::UpstreamError);
                    if err.is::<StreamIdleTimeoutError>() {
                        if let Some(capture) = this.capture.as_mut() {
                            capture.error_code = "stream_idle_timeout";
                        }
                    }
                    if let Some(guard) = this.release() {
                        guard.metrics.upstream_error(UpstreamError::Stream);
                    } else if let Some(capture) = &this.capture {
                        // A body built without an in-flight guard (unit tests): the
                        // per-request handles are the same series the guard carries.
                        capture.handles.upstream_error(UpstreamError::Stream);
                    }
                    return Poll::Ready(Some(Err(err)));
                }
                Poll::Ready(Some(Ok(frame))) => match frame.into_data() {
                    Ok(data) => {
                        let mut data = this.meter(data);
                        if this.body.is_end_stream() {
                            let tail = this.eof();
                            if !tail.is_empty() {
                                data = if data.is_empty() {
                                    tail
                                } else {
                                    let mut joined =
                                        BytesMut::with_capacity(data.len() + tail.len());
                                    joined.extend_from_slice(&data);
                                    joined.extend_from_slice(&tail);
                                    joined.freeze()
                                };
                            }
                            if data.is_empty() {
                                return Poll::Ready(None);
                            }
                        } else if data.is_empty() {
                            // Held back or dropped: nothing to forward yet.
                            continue;
                        }
                        if this.first_frame.is_none()
                            && !data.is_empty()
                            && this
                                .capture
                                .as_ref()
                                .is_some_and(|capture| capture.stream && capture.status < 300)
                        {
                            this.first_frame = Some(Instant::now());
                        }
                        return Poll::Ready(Some(Ok(Frame::data(data))));
                    }
                    Err(frame) => {
                        if this.body.is_end_stream() {
                            let tail = this.eof();
                            if !tail.is_empty() {
                                this.held = Some(frame);
                                return Poll::Ready(Some(Ok(Frame::data(tail))));
                            }
                        }
                        return Poll::Ready(Some(Ok(frame)));
                    }
                },
            }
        }
    }

    fn is_end_stream(&self) -> bool {
        self.held.is_none()
            && (self.end.is_some() || (self.body.is_end_stream() && !self.meter.holds_bytes()))
    }

    fn size_hint(&self) -> SizeHint {
        if self.meter.rewrites() {
            // Stripping changes the length; only the upper bound would hold.
            SizeHint::default()
        } else if self.end.is_some() {
            SizeHint::with_exact(0)
        } else {
            self.body.size_hint()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::metrics::Metrics;
    use crate::runtime::Runtime;
    use crate::usage::UsageSink;

    /// One data frame, then silence: the shape of a stuck upstream SSE stream.
    struct Stalling {
        first: bool,
    }
    impl Body for Stalling {
        type Data = Bytes;
        type Error = std::io::Error;
        fn poll_frame(
            mut self: Pin<&mut Self>,
            _cx: &mut Context<'_>,
        ) -> Poll<Option<Result<Frame<Bytes>, std::io::Error>>> {
            if self.first {
                self.first = false;
                Poll::Ready(Some(Ok(Frame::data(Bytes::from_static(b"first")))))
            } else {
                Poll::Pending
            }
        }
    }

    #[tokio::test]
    async fn idle_timeout_ends_the_body_and_records_usage() {
        let (sink, mut events) = UsageSink::for_test();
        let runtime = Runtime::with_usage(Arc::new(Metrics::new()), sink);
        let endpoint = crate::endpoint::endpoint_index("/v1/chat/completions");
        let handles = runtime.metrics.handles("public", "d", endpoint, "");
        let capture = UsageCapture {
            guardrail_action: "",
            guardrail_name: Default::default(),
            runtime: runtime.clone(),
            caller: Caller::Anonymous,
            request: RequestCtx::new(Instant::now()),
            handles,
            requested: "public".into(),
            alias: None,
            router: None,
            model: None,
            fallback: false,
            attempts: 1,
            config_version: 1,
            endpoint,
            stream: true,
            status: 200,
            error_code: "",
            ttft_ms: 0,
        };
        let mut body = MeteredBody {
            body: IdleBody::new(
                Stalling { first: true },
                Duration::from_millis(20),
                tracing::Span::none(),
            ),
            guard: None,
            meter: Meter::Off,
            capture: Some(capture),
            end: None,
            held: None,
            first_frame: None,
        };

        assert_eq!(
            body.frame().await.unwrap().unwrap().into_data().unwrap(),
            Bytes::from_static(b"first")
        );
        let error = body.frame().await.unwrap().unwrap_err();
        assert!(error.is::<StreamIdleTimeoutError>());
        drop(body);

        let event = events.recv().await.expect("usage event");
        assert_eq!(event.error_code, "stream_idle_timeout");
        assert_eq!(event.outcome, RequestOutcome::UpstreamError as i32);
        assert_eq!(event.usage_state, UsageState::Missing as i32);
        let metrics = runtime.encode_metrics().unwrap();
        assert!(
            metrics.contains("lumewarp_upstream_errors_total{model=\"d\",kind=\"stream\"} 1"),
            "{metrics}"
        );
    }

    /// One frame, then a second one 10 ms after it is first asked for.
    struct SlowSecond {
        sent: u8,
        delay: Option<Pin<Box<Sleep>>>,
    }

    impl Body for SlowSecond {
        type Data = Bytes;
        type Error = std::io::Error;
        fn poll_frame(
            mut self: Pin<&mut Self>,
            cx: &mut Context<'_>,
        ) -> Poll<Option<Result<Frame<Bytes>, std::io::Error>>> {
            match self.sent {
                0 => {
                    self.sent = 1;
                    Poll::Ready(Some(Ok(Frame::data(Bytes::from_static(b"a")))))
                }
                1 => {
                    let delay = self.delay.get_or_insert_with(|| {
                        Box::pin(tokio::time::sleep(Duration::from_millis(10)))
                    });
                    if delay.as_mut().poll(cx).is_pending() {
                        return Poll::Pending;
                    }
                    self.sent = 2;
                    Poll::Ready(Some(Ok(Frame::data(Bytes::from_static(b"b")))))
                }
                _ => Poll::Ready(None),
            }
        }
    }

    #[tokio::test]
    async fn a_slow_reader_is_not_an_idle_upstream() {
        let mut body = IdleBody::new(
            SlowSecond {
                sent: 0,
                delay: None,
            },
            Duration::from_millis(50),
            tracing::Span::none(),
        );
        assert_eq!(
            body.frame().await.unwrap().unwrap().into_data().unwrap(),
            Bytes::from_static(b"a")
        );
        // The client stops reading for longer than the idle timeout.
        tokio::time::sleep(Duration::from_millis(150)).await;
        assert_eq!(
            body.frame().await.unwrap().unwrap().into_data().unwrap(),
            Bytes::from_static(b"b")
        );
        assert!(body.frame().await.is_none());
    }

    #[test]
    fn rewrite_preserves_order_and_nested_fields() {
        let body = br#"{ "tools":[{"model":"nested"}], "model" : "public", "extra_body": { "guided_json": {"x":1} }, "stream_options":{"include_usage":true}, "stream":true }"#;
        let fields = RequestFields::parse(body).unwrap();
        assert!(fields.stream().unwrap());
        assert_eq!(fields.model().unwrap(), "public");
        let expected = String::from_utf8(body.to_vec())
            .unwrap()
            .replace("\"public\"", "\"actual\"");
        assert_eq!(
            fields.rewrite(body, br#""actual""#, None),
            expected.as_bytes()
        );
    }

    #[test]
    fn body_session_id_is_read_and_left_in_the_body() {
        let body = br#"{"model":"public","session_id":"abc","extra":1}"#;
        assert_eq!(body_session_id(body).as_deref(), Some("abc"));
        // Only the model is spliced; the session id stays byte-identical.
        let fields = RequestFields::parse(body).unwrap();
        let rewritten =
            String::from_utf8(fields.rewrite(body, br#""actual""#, None).to_vec()).unwrap();
        assert_eq!(
            rewritten,
            r#"{"model":"actual","session_id":"abc","extra":1}"#
        );
        // A non-string value or a duplicate key is no session, never a rejected
        // request: the body still parses and passes through.
        for body in [
            br#"{"model":"public","session_id":7}"#.as_slice(),
            br#"{"model":"public","session_id":null}"#.as_slice(),
            br#"{"model":"public","session_id":{"a":1}}"#.as_slice(),
            br#"{"model":"public","session_id":"a","session_id":"b"}"#.as_slice(),
        ] {
            assert!(RequestFields::parse(body).is_ok());
            assert!(body_session_id(body).is_none());
        }
        // An escaped string is still a string.
        assert_eq!(
            body_session_id(br#"{"model":"public","session_id":"a\nb"}"#).as_deref(),
            Some("a\nb")
        );
    }

    fn forced(body: &[u8]) -> Result<String, &'static str> {
        let fields = RequestFields::parse(body)?;
        let include_usage = fields.include_usage()?;
        let rewritten = fields.rewrite(body, br#""up""#, Some(&include_usage));
        Ok(String::from_utf8(rewritten.to_vec()).unwrap())
    }

    #[test]
    fn forces_include_usage_by_splicing() {
        for (body, expected) in [
            (
                r#" { "model":"public", "stream":true }"#,
                r#" {"stream_options":{"include_usage":true}, "model":"up", "stream":true }"#,
            ),
            (
                r#"{"stream_options":null,"model":"public"}"#,
                r#"{"stream_options":{"include_usage":true},"model":"up"}"#,
            ),
            (
                r#"{"model":"public","stream_options":{ }}"#,
                r#"{"model":"up","stream_options":{"include_usage":true }}"#,
            ),
            (
                r#"{"model":"public","stream_options":{"continuous_usage_stats":true,"x":{"include_usage":false}}}"#,
                r#"{"model":"up","stream_options":{"include_usage":true,"continuous_usage_stats":true,"x":{"include_usage":false}}}"#,
            ),
            (
                r#"{"stream_options":{"include_usage" : false},"model":"public","extra_body":{"guided_json":{}}}"#,
                r#"{"stream_options":{"include_usage" : true},"model":"up","extra_body":{"guided_json":{}}}"#,
            ),
            (
                r#"{"model":"public","stream_options":{"include_usage":null}}"#,
                r#"{"model":"up","stream_options":{"include_usage":true}}"#,
            ),
            (
                r#"{"model":"public","stream_options":{"include_usage":true}}"#,
                r#"{"model":"up","stream_options":{"include_usage":true}}"#,
            ),
        ] {
            assert_eq!(forced(body.as_bytes()).unwrap(), expected, "{body}");
            let rewritten = forced(body.as_bytes()).unwrap();
            let value: serde_json::Value = serde_json::from_str(&rewritten).unwrap();
            assert_eq!(value["stream_options"]["include_usage"], true);
        }
        let fields =
            RequestFields::parse(br#"{"model":"m","stream_options":{"include_usage":true}}"#)
                .unwrap();
        assert!(fields.include_usage().unwrap().requested());
        let fields = RequestFields::parse(br#"{"model":"m"}"#).unwrap();
        assert!(!fields.include_usage().unwrap().requested());
    }

    #[test]
    fn rejects_invalid_stream_options() {
        for body in [
            r#"{"model":"m","stream_options":true}"#,
            r#"{"model":"m","stream_options":[]}"#,
            r#"{"model":"m","stream_options":{"include_usage":"yes"}}"#,
            r#"{"model":"m","stream_options":{"include_usage":1}}"#,
            r#"{"model":"m","stream_options":{"include_usage":true,"include_usage":false}}"#,
        ] {
            assert!(forced(body.as_bytes()).is_err(), "{body}");
        }
        assert_eq!(
            RequestFields::parse(br#"{"model":"m","stream_options":{},"stream_options":{}}"#).err(),
            Some("Expected at most one stream_options field")
        );
    }

    #[test]
    fn rewrite_unicode_and_escaped_names() {
        let body = br#"{"model":"\u6a21\u578b\"\\","other":"\u1234"}"#;
        let fields = RequestFields::parse(body).unwrap();
        assert_eq!(fields.model().unwrap(), "模型\"\\");
        let rewritten = fields.rewrite(body, &serde_json::to_vec("上游\"\\").unwrap(), None);
        assert_eq!(
            std::str::from_utf8(&rewritten).unwrap(),
            "{\"model\":\"上游\\\"\\\\\",\"other\":\"\\u1234\"}"
        );
    }

    #[test]
    fn rejects_missing_invalid_and_duplicate_model() {
        for body in [
            b"{}".as_slice(),
            b"[]",
            br#"["public",false]"#,
            b"{bad}",
            br#"{"model":"a","model":"b"}"#,
        ] {
            assert!(RequestFields::parse(body).is_err());
        }
        for body in [br#"{"model":null}"#.as_slice(), br#"{"model":123}"#] {
            assert!(RequestFields::parse(body).unwrap().model().is_err());
        }
    }

    #[test]
    fn precomputed_endpoints_preserve_prefix_and_query() {
        let (_, snapshot) = lumewarp_config::Config::parse(
            r#"
upstreams:
  - {name: u, kind: vllm, base_url: 'http://localhost:8123/prefix/v1/'}
models:
  - {type: llm, name: d, upstream: u, upstream_model: actual}
routers:
  - {name: public, members: [{model: d}]}
"#,
        )
        .unwrap();
        let routing_table = RoutingTable::compile(
            &snapshot,
            lumewarp_config::AuthMode::Open,
            &crate::runtime::Runtime::new(),
        )
        .unwrap();
        let guard = routing_table.acquire(&routing_table.names["public"], 0, &Caller::Anonymous);
        let model = &guard.model;
        assert_eq!(model.host, "localhost:8123");
        assert_eq!(model.upstream_model_json, br#""actual""#.as_slice());
        for suffix in ["/chat/completions", "/completions", "/embeddings"] {
            let request: Uri = format!("/v1{suffix}").parse().unwrap();
            assert_eq!(
                upstream_uri(model, &request).unwrap().to_string(),
                format!("http://localhost:8123/prefix/v1{suffix}")
            );
            let request: Uri = format!("/v1{suffix}?x=a%2Fb&x=two").parse().unwrap();
            assert_eq!(
                upstream_uri(model, &request).unwrap().to_string(),
                format!("http://localhost:8123/prefix/v1{suffix}?x=a%2Fb&x=two")
            );
        }
    }

    #[test]
    fn accepts_null_stream_and_classifies_bad_fields() {
        let fields = RequestFields::parse(br#"{"model":"public","stream":null}"#).unwrap();
        assert!(!fields.stream().unwrap());
        assert!(matches!(fields.model().unwrap(), Cow::Borrowed("public")));
        assert!(
            RequestFields::parse(br#"{"model":"public","stream":"true"}"#)
                .unwrap()
                .stream()
                .is_err()
        );
        assert!(RequestFields::parse(br#"{"model":"public","stream":{}}"#)
            .unwrap()
            .stream()
            .is_err());
        assert!(RequestFields::parse(br#"{"stream":true}"#)
            .err()
            .unwrap()
            .contains("model"));
        assert!(
            RequestFields::parse(br#"{"model":"public","stream":true,"stream":false}"#)
                .err()
                .unwrap()
                .contains("stream")
        );
    }

    #[test]
    fn strips_direction_specific_headers() {
        let mut headers = HeaderMap::new();
        for name in [
            "expect",
            "openai-organization",
            "openai-project",
            "set-cookie",
            "traceparent",
            "tracestate",
        ] {
            headers.insert(HeaderName::from_static(name), "opaque".parse().unwrap());
        }
        let mut request = headers.clone();
        strip_request_headers(&mut request);
        for name in ["expect", "openai-organization", "openai-project"] {
            assert!(!request.contains_key(name));
        }
        assert_eq!(request["traceparent"], "opaque");
        assert_eq!(request["tracestate"], "opaque");
        strip_response_headers(&mut headers);
        for name in ["set-cookie", "openai-organization", "openai-project"] {
            assert!(!headers.contains_key(name));
        }
        assert_eq!(headers["traceparent"], "opaque");
    }

    fn fields(pairs: &[(&'static str, &'static str)]) -> HeaderMap {
        let mut headers = HeaderMap::new();
        for &(name, value) in pairs {
            headers.append(name, value.parse().unwrap());
        }
        headers
    }

    #[test]
    fn content_encoded_reads_every_field_and_list_item() {
        for (values, encoded) in [
            (&[][..], false),
            (&["identity"][..], false),
            (&["IDENTITY"][..], false),
            (&["identity", "Identity"][..], false),
            (&[" identity ,identity"][..], false),
            (&[""][..], false),
            (&["gzip"][..], true),
            (&["GZip"][..], true),
            (&["identity", "gzip"][..], true),
            (&["gzip", "identity"][..], true),
            (&["identity, gzip"][..], true),
            (&["identity,\tbr"][..], true),
            (&[",,x-custom,"][..], true),
        ] {
            let pairs: Vec<_> = values.iter().map(|v| ("content-encoding", *v)).collect();
            assert_eq!(content_encoded(&fields(&pairs)), encoded, "{values:?}");
        }
    }

    #[test]
    fn rewrite_format_follows_the_declared_media_type() {
        use BodyFormat::{Json, Sse};
        for (value, expected) in [
            ("application/json", Some(Json)),
            ("Application/JSON; charset=utf-8", Some(Json)),
            (" application/json ;x=y", Some(Json)),
            ("application/vnd.api+json", Some(Json)),
            ("APPLICATION/PROBLEM+JSON;charset=utf-8", Some(Json)),
            ("text/event-stream", Some(Sse)),
            ("Text/Event-Stream; charset=utf-8", Some(Sse)),
            ("application/+json", None),
            ("application/jsonl", None),
            ("application/json-seq", None),
            ("application/x-ndjson", None),
            ("text/json", None),
            ("text/plain", None),
            ("text/event-streams", None),
            ("application/octet-stream", None),
            ("multipart/form-data; boundary=x", None),
            ("application/json, text/plain", None),
            ("", None),
        ] {
            for stream in [false, true] {
                assert_eq!(
                    rewrite_format(&fields(&[("content-type", value)]), stream),
                    expected,
                    "{value:?} stream={stream}"
                );
            }
        }
        // Undeclared: the request's flag decides.
        assert_eq!(rewrite_format(&HeaderMap::new(), false), Some(Json));
        assert_eq!(rewrite_format(&HeaderMap::new(), true), Some(Sse));
        // A second field makes it ambiguous, even when the first is JSON.
        let two = fields(&[
            ("content-type", "application/json"),
            ("content-type", "text/plain"),
        ]);
        assert_eq!(rewrite_format(&two, false), None);
    }

    #[test]
    fn response_header_checks_do_not_allocate() {
        let encoded = fields(&[
            ("content-encoding", "identity"),
            ("content-encoding", "identity, gzip"),
            ("content-type", "application/vnd.api+json; charset=utf-8"),
            ("content-md5", "x"),
            ("digest", "x"),
            ("content-digest", "x"),
            ("repr-digest", "x"),
            ("etag", "x"),
            ("x-other", "x"),
        ]);
        let mut stripped = encoded.clone();
        let empty = HeaderMap::new();
        let ((allocations, _), checks) = crate::test_alloc::count(|| {
            let checks = (
                content_encoded(&encoded),
                rewrite_format(&encoded, true),
                rewrite_format(&empty, true),
            );
            strip_representation_fields(&mut stripped);
            checks
        });
        assert_eq!(allocations, 0);
        assert_eq!(
            checks,
            (true, Some(BodyFormat::Json), Some(BodyFormat::Sse))
        );
        assert!(!stripped.contains_key("etag"));
        assert!(stripped.contains_key("x-other"));
    }

    #[test]
    fn strips_hop_headers_but_keeps_trace() {
        let mut headers = HeaderMap::new();
        headers.insert("connection", "x-private, keep-alive".parse().unwrap());
        headers.insert("x-private", "secret".parse().unwrap());
        headers.insert("proxy-authorization", "secret".parse().unwrap());
        headers.insert("content-length", "42".parse().unwrap());
        headers.insert("traceparent", "untouched".parse().unwrap());
        strip_headers(&mut headers);
        assert_eq!(headers.len(), 1);
        assert_eq!(headers["traceparent"], "untouched");
    }
}
