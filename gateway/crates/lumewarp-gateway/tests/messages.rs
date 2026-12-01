//! `POST /v1/messages` end to end: vLLM passthrough, OpenAI translation,
//! mixed-kind fallback, authentication and Anthropic-shaped errors, through the
//! real gateway binary in control-plane mode with a scripted upstream.

mod common;
#[path = "common/usage_cp.rs"]
mod usage_cp;

use std::{
    collections::VecDeque,
    convert::Infallible,
    io::{BufRead, BufReader},
    net::SocketAddr,
    path::PathBuf,
    pin::Pin,
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
    task::{Context, Poll},
    time::Duration,
};

use bytes::Bytes;
use common::{bounded, bytes, client, Prometheus, TestClient};
use http_body_util::{combinators::UnsyncBoxBody, BodyExt, Full};
use hyper::{
    body::{Body, Frame, Incoming},
    service::service_fn,
    Request, Response,
};
use hyper_util::rt::TokioIo;
use lumewarp_proto::{
    config::v1::{
        ApiKey, EffectivePolicy, GuardrailMode, GuardrailOnError, GuardrailPolicy, KeyStatus,
        Model, ModelType, PluginRef, Price, RateLimit, RateLimitScope, RetryPolicy, Router,
        RouterMember, Snapshot, StreamUsageMode, Team, Upstream as UpstreamConfig, UpstreamKind,
    },
    usage::v1::RequestOutcome,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use tokio::{net::TcpListener, sync::mpsc, task::JoinHandle};
use usage_cp::FakeCp;

const ZONE: &str = "messages-test";
const TOKEN_ENV: &str = "LUMEWARP_MESSAGES_TEST_TOKEN";
const UPSTREAM_KEY_ENV: &str = "LUMEWARP_MESSAGES_UPSTREAM_KEY";
const KEY: &str = "lw-messages-key";
const LIMITED_KEY: &str = "lw-messages-limited";
const BUDGET_KEY: &str = "lw-messages-budget";

const PRICE: Price = Price {
    input_nano_usd_per_mtok: 1_000_000_000,
    output_nano_usd_per_mtok: 2_000_000_000,
    nano_usd_per_audio_second: 0,
    nano_usd_per_request: 0,
};

const ANTHROPIC_JSON: &[u8] = br#"{"type":"message","id":"msg_1","role":"assistant","model":"actual-native","content":[{"type":"text","text":"hi"}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":10,"cache_read_input_tokens":4,"cache_creation_input_tokens":1,"output_tokens":7}}"#;

const CHAT_JSON: &[u8] = br#"{"id":"c","object":"chat.completion","model":"actual-chat","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":9,"completion_tokens":3,"total_tokens":12,"prompt_tokens_details":{"cached_tokens":2}}}"#;

// ---------------------------------------------------------------------------
// Scripted upstream
// ---------------------------------------------------------------------------

type Frames = mpsc::Receiver<Result<Bytes, std::io::Error>>;

struct Script {
    status: u16,
    headers: Vec<(&'static str, &'static str)>,
    frames: Frames,
}

struct FrameBody(Frames);
impl Body for FrameBody {
    type Data = Bytes;
    type Error = std::io::Error;
    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, std::io::Error>>> {
        self.0
            .poll_recv(cx)
            .map(|frame| frame.map(|frame| frame.map(Frame::data)))
    }
}

struct Received {
    path: String,
    headers: hyper::HeaderMap,
    body: Bytes,
}

struct Upstream {
    addr: SocketAddr,
    scripts: Arc<Mutex<VecDeque<Script>>>,
    received: mpsc::UnboundedReceiver<Received>,
    task: JoinHandle<()>,
}

impl Upstream {
    async fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let scripts: Arc<Mutex<VecDeque<Script>>> = Arc::default();
        let (tx, received) = mpsc::unbounded_channel();
        let queue = scripts.clone();
        let task = tokio::spawn(async move {
            loop {
                let (socket, _) = listener.accept().await.unwrap();
                let (queue, tx) = (queue.clone(), tx.clone());
                tokio::spawn(async move {
                    let service = service_fn(move |request: Request<Incoming>| {
                        let (queue, tx) = (queue.clone(), tx.clone());
                        async move {
                            let path = request
                                .uri()
                                .path_and_query()
                                .map(|value| value.to_string())
                                .unwrap_or_default();
                            let headers = request.headers().clone();
                            let body = request.into_body().collect().await.unwrap().to_bytes();
                            let script = queue
                                .lock()
                                .unwrap()
                                .pop_front()
                                .expect("a scripted upstream response");
                            let _ = tx.send(Received {
                                path,
                                headers,
                                body,
                            });
                            let mut response = Response::builder().status(script.status);
                            for (name, value) in script.headers {
                                response = response.header(name, value);
                            }
                            Ok::<_, Infallible>(
                                response
                                    .body(UnsyncBoxBody::new(FrameBody(script.frames)))
                                    .expect("valid scripted response"),
                            )
                        }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(socket), service)
                        .await;
                });
            }
        });
        Self {
            addr,
            scripts,
            received,
            task,
        }
    }

    fn respond(&self, status: u16, content_type: &'static str, frames: &[&[u8]]) {
        self.respond_with(status, vec![("content-type", content_type)], frames);
    }

    fn respond_with(
        &self,
        status: u16,
        headers: Vec<(&'static str, &'static str)>,
        frames: &[&[u8]],
    ) {
        let (tx, rx) = mpsc::channel(frames.len().max(1));
        for frame in frames {
            tx.try_send(Ok(Bytes::copy_from_slice(frame))).unwrap();
        }
        self.scripts.lock().unwrap().push_back(Script {
            status,
            headers,
            frames: rx,
        });
    }

    /// A response whose body stays open until the returned sender is dropped.
    fn respond_open(
        &self,
        status: u16,
        content_type: &'static str,
    ) -> mpsc::Sender<Result<Bytes, std::io::Error>> {
        let (tx, rx) = mpsc::channel(8);
        self.scripts.lock().unwrap().push_back(Script {
            status,
            headers: vec![("content-type", content_type)],
            frames: rx,
        });
        tx
    }

    async fn received(&mut self) -> Received {
        bounded(self.received.recv())
            .await
            .expect("upstream request")
    }

    fn assert_idle(&mut self) {
        assert!(
            self.received.try_recv().is_err(),
            "the request must not reach the upstream"
        );
    }
}

impl Drop for Upstream {
    fn drop(&mut self) {
        self.task.abort();
    }
}

// ---------------------------------------------------------------------------
// Snapshot
// ---------------------------------------------------------------------------

fn hash(secret: &str) -> Vec<u8> {
    Sha256::digest(secret.as_bytes()).to_vec()
}

fn key(id: &str, secret: &str, status: KeyStatus, scopes: Vec<RateLimitScope>) -> ApiKey {
    ApiKey {
        key_id: id.into(),
        key_hash: hash(secret),
        team_id: "t1".into(),
        status: status as i32,
        policy: Some(EffectivePolicy {
            allow_all_models: true,
            rate_limit_scopes: scopes,
            ..Default::default()
        }),
        ..Default::default()
    }
}

fn snapshot(upstream: SocketAddr, guardrails: Vec<GuardrailPolicy>, key_ids: &[&str]) -> Snapshot {
    let config = |name: &str, kind: UpstreamKind| UpstreamConfig {
        name: name.into(),
        kind: kind as i32,
        base_url: format!("http://{upstream}/v1"),
        api_key_ref: UPSTREAM_KEY_ENV.into(),
        timeout_ms: 5000,
        stream_usage_mode: StreamUsageMode::Unspecified as i32,
        ..Default::default()
    };
    let model = |name: &str, upstream: &str, upstream_model: &str| Model {
        r#type: ModelType::Llm as i32,
        name: name.into(),
        upstream: upstream.into(),
        upstream_model: upstream_model.into(),
        price: Some(PRICE),
        ..Default::default()
    };
    let router = |name: &str, member: &str| Router {
        name: name.into(),
        members: vec![RouterMember {
            model: member.into(),
            weight: 1,
            ..Default::default()
        }],
        strategy: "weighted".into(),
        ..Default::default()
    };
    Snapshot {
        version: 3,
        zone: ZONE.into(),
        upstreams: vec![
            config("vllm", UpstreamKind::Vllm),
            config("openai", UpstreamKind::Openai),
        ],
        models: vec![
            model("native", "vllm", "actual-native"),
            model("translated", "openai", "actual-chat"),
        ],
        routers: vec![
            router("public", "native"),
            router("translated-router", "translated"),
            Router {
                name: "mixed".into(),
                members: vec![RouterMember {
                    model: "native".into(),
                    weight: 1,
                    ..Default::default()
                }],
                fallbacks: vec!["translated".into()],
                retry: Some(RetryPolicy {
                    max_attempts: 2,
                    ..Default::default()
                }),
                strategy: "weighted".into(),
                ..Default::default()
            },
        ],
        aliases: vec![],
        api_keys: vec![
            key("k1", KEY, KeyStatus::Active, Vec::new()),
            key(
                "k2",
                LIMITED_KEY,
                KeyStatus::Active,
                vec![RateLimitScope {
                    id: "key:k2".into(),
                    limit: Some(RateLimit {
                        requests_per_minute: 1,
                        tokens_per_minute: 0,
                    }),
                }],
            ),
            key("k3", BUDGET_KEY, KeyStatus::BudgetExceeded, Vec::new()),
        ]
        .into_iter()
        .map(|mut key| {
            if let Some(policy) = key.policy.as_mut() {
                policy.guardrail_ids = key_ids.iter().map(|id| (*id).to_owned()).collect();
            }
            key
        })
        .collect(),
        teams: vec![Team {
            id: "t1".into(),
            name: "Team one".into(),
        }],
        guardrails,
        required_capabilities: vec![
            "strategy:weighted".into(),
            "retry".into(),
            "fallbacks".into(),
        ],
        created_at_unix_ms: 1,
        ..Default::default()
    }
}

// ---------------------------------------------------------------------------
// Gateway process
// ---------------------------------------------------------------------------

static NEXT_DIR: AtomicU64 = AtomicU64::new(0);

struct Gateway {
    child: Child,
    addr: SocketAddr,
    admin: SocketAddr,
    http: TestClient,
    dir: PathBuf,
}

impl Gateway {
    async fn start(control_plane: SocketAddr, envs: &[(&str, &str)]) -> Self {
        let dir = std::env::temp_dir().join(format!(
            "lumewarp-messages-test-{}-{}",
            std::process::id(),
            NEXT_DIR.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let addr: SocketAddr = "127.0.0.1:0".parse().unwrap();
        let admin_addr: SocketAddr = "127.0.0.2:0".parse().unwrap();
        let local = dir.join("local.yaml");
        std::fs::write(
            &local,
            format!("server:\n  listen: '{addr}'\n  admin_listen: '{admin_addr}'\n"),
        )
        .unwrap();
        let mut command = Command::new(env!("CARGO_BIN_EXE_lumewarp"));
        command
            .args(["--control-plane", &format!("http://{control_plane}")])
            .args(["--gateway-token-env", TOKEN_ENV])
            .arg("--state-dir")
            .arg(dir.join("state"))
            .args(["--zone", ZONE])
            .arg("--local-config")
            .arg(&local)
            .env(TOKEN_ENV, "gw-secret")
            .env(UPSTREAM_KEY_ENV, "upstream-secret")
            .env_remove("OTEL_EXPORTER_OTLP_ENDPOINT")
            .env(
                "RUST_LOG",
                "lumewarp::config_stream=info,lumewarp::server=info",
            )
            .env("NO_COLOR", "1");
        for &(name, value) in envs {
            command.env(name, value);
        }
        let mut child = command
            .stdout(Stdio::piped())
            .stderr(Stdio::from(
                std::fs::File::create(dir.join("stderr.log")).unwrap(),
            ))
            .spawn()
            .unwrap();
        let stdout = child.stdout.take().unwrap();
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        std::thread::spawn(move || {
            let mut ready_tx = Some(ready_tx);
            let (mut applied, mut listening) = (false, false);
            let mut addresses = None;
            for line in BufReader::new(stdout).lines() {
                let Ok(line) = line else { break };
                applied |= line.contains("config applied");
                listening |= line.contains("lumewarp gateway listening");
                if line.contains("lumewarp gateway listening") {
                    let addr = line
                        .split_whitespace()
                        .find_map(|part| part.strip_prefix("listen="))
                        .unwrap()
                        .parse::<SocketAddr>()
                        .unwrap();
                    let admin = line
                        .split_whitespace()
                        .find_map(|part| part.strip_prefix("admin_listen="))
                        .unwrap()
                        .parse::<SocketAddr>()
                        .unwrap();
                    addresses = Some((addr, admin));
                }
                if applied && listening {
                    if let Some(tx) = ready_tx.take() {
                        let _ = tx.send(addresses.unwrap());
                    }
                }
            }
        });
        let mut gateway = Self {
            child,
            addr,
            admin: admin_addr,
            http: client(),
            dir,
        };
        let (addr, admin) = tokio::time::timeout(Duration::from_secs(10), ready_rx)
            .await
            .unwrap_or_else(|_| panic!("gateway config not applied: {}", gateway.logs()))
            .expect("gateway exited before config was applied");
        gateway.addr = addr;
        gateway.admin = admin;
        gateway
    }

    async fn request(
        &self,
        path: &str,
        body: &str,
        headers: &[(&str, &str)],
    ) -> Response<Incoming> {
        let mut request = Request::builder()
            .method("POST")
            .uri(format!("http://{}{path}", self.addr))
            .header("content-type", "application/json");
        for &(name, value) in headers {
            request = request.header(name, value);
        }
        let request = request
            .body(Full::new(Bytes::from(body.to_owned())))
            .unwrap();
        bounded(self.http.request(request))
            .await
            .expect("gateway response")
    }

    async fn post(&self, path: &str, secret: &str, body: &str) -> Response<Incoming> {
        self.request(
            path,
            body,
            &[("authorization", &format!("Bearer {secret}"))],
        )
        .await
    }

    async fn metrics(&self) -> Prometheus {
        let request = Request::builder()
            .uri(format!("http://{}/metrics", self.admin))
            .body(Full::new(Bytes::new()))
            .unwrap();
        let response = bounded(self.http.request(request)).await.unwrap();
        Prometheus::parse(std::str::from_utf8(&bytes(response).await).unwrap())
    }

    fn logs(&self) -> String {
        std::fs::read_to_string(self.dir.join("stderr.log")).unwrap_or_default()
    }
}

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

async fn setup() -> (FakeCp, Upstream, Gateway) {
    let upstream = Upstream::start().await;
    let cp = FakeCp::start(snapshot(upstream.addr, Vec::new(), &[])).await;
    let gateway = Gateway::start(cp.addr, &[]).await;
    (cp, upstream, gateway)
}

fn json(body: &[u8]) -> Value {
    serde_json::from_slice(body).expect("JSON")
}

fn events(body: &[u8]) -> Vec<String> {
    String::from_utf8_lossy(body)
        .split("\n\n")
        .filter_map(|event| {
            event
                .lines()
                .find_map(|line| line.strip_prefix("event: "))
                .map(str::to_owned)
        })
        .collect()
}

// ---------------------------------------------------------------------------
// Passthrough (vLLM)
// ---------------------------------------------------------------------------

#[tokio::test]
async fn passthrough_non_stream_keeps_the_body_and_meters_cache_tokens() {
    let (mut cp, mut upstream, gateway) = setup().await;
    upstream.respond(200, "application/json", &[ANTHROPIC_JSON]);
    let response = gateway
        .request(
            "/v1/messages?beta=true",
            r#"{"model":"public","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}"#,
            &[
                ("authorization", "Bearer lw-messages-key"),
                ("anthropic-version", "2023-06-01"),
                ("anthropic-beta", "some-beta"),
            ],
        )
        .await;
    assert_eq!(response.status(), 200);
    let body = json(&bytes(response).await);
    assert_eq!(body["model"], "public");
    assert_eq!(body["content"][0]["text"], "hi");

    let received = upstream.received().await;
    assert_eq!(received.path, "/v1/messages?beta=true");
    assert_eq!(received.headers["authorization"], "Bearer upstream-secret");
    assert_eq!(received.headers["anthropic-version"], "2023-06-01");
    assert_eq!(received.headers["anthropic-beta"], "some-beta");
    assert!(!received.headers.contains_key("x-api-key"));
    let sent = json(&received.body);
    assert_eq!(sent["model"], "actual-native");
    assert_eq!(sent["max_tokens"], 32);
    assert_eq!(sent["messages"][0]["content"], "hi");
    assert!(sent.get("stream_options").is_none());
    assert!(sent.get("reasoning_effort").is_none());

    let event = cp.event().await;
    assert_eq!(event.endpoint, "messages");
    assert_eq!(event.requested, "public");
    assert_eq!(event.model, "native");
    assert_eq!(event.upstream, "vllm");
    assert_eq!((event.prompt_tokens, event.completion_tokens), (15, 7));
    assert!(!event.stream);
    assert_eq!(event.outcome(), RequestOutcome::Completed);
    assert_eq!(
        gateway.metrics().await.sum(
            "lumewarp_messages_requests_total",
            &[("mode", "passthrough")]
        ),
        1.0
    );
    drop(cp);
}

#[tokio::test]
async fn passthrough_stream_forwards_events_and_meters_usage() {
    let (mut cp, mut upstream, gateway) = setup().await;
    let frames: &[&[u8]] = &[
        b"event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"actual-native\",\"content\":[],\"stop_reason\":null,\"usage\":{\"input_tokens\":10,\"cache_read_input_tokens\":2,\"cache_creation_input_tokens\":1,\"output_tokens\":1}}}\n\n",
        b"event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
        b"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\n",
        b"event: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\n",
        b"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":5}}\n\n",
        b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
    ];
    upstream.respond(200, "text/event-stream", frames);
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"public","max_tokens":32,"messages":[{"role":"user","content":"hi"}],"stream":true}"#,
        )
        .await;
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    let body = bytes(response).await;
    let mut expected = Vec::new();
    for frame in frames {
        expected.extend_from_slice(frame);
    }
    let expected = String::from_utf8(expected)
        .unwrap()
        .replace("\"model\":\"actual-native\"", "\"model\":\"public\"");
    assert_eq!(String::from_utf8_lossy(&body), expected);
    assert_eq!(
        events(&body),
        [
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop"
        ]
    );

    let received = upstream.received().await;
    let sent = json(&received.body);
    assert_eq!(sent["model"], "actual-native");
    assert_eq!(sent["stream"], true);
    assert!(sent.get("stream_options").is_none());

    let event = cp.event().await;
    assert_eq!(event.endpoint, "messages");
    assert_eq!((event.prompt_tokens, event.completion_tokens), (13, 5));
    assert!(event.stream);
    drop(cp);
}

// ---------------------------------------------------------------------------
// Translation (OpenAI)
// ---------------------------------------------------------------------------

#[tokio::test]
async fn translate_non_stream_builds_a_chat_request_and_returns_anthropic() {
    let (mut cp, mut upstream, gateway) = setup().await;
    upstream.respond(200, "application/json", &[CHAT_JSON]);
    let response = gateway
        .request(
            "/v1/messages?beta=true",
            r#"{"model":"translated-router","max_tokens":64,"system":"be nice","messages":[{"role":"user","content":"hi"}],"tools":[{"name":"get_weather","description":"d","input_schema":{"type":"object"}}],"top_k":5,"metadata":{"user_id":"u"},"stream":false}"#,
            &[
                ("authorization", "Bearer lw-messages-key"),
                ("anthropic-version", "2023-06-01"),
                ("anthropic-beta", "some-beta"),
            ],
        )
        .await;
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "application/json");
    let body = json(&bytes(response).await);
    assert_eq!(body["type"], "message");
    assert_eq!(body["model"], "translated-router");
    assert_eq!(body["content"][0]["type"], "text");
    assert_eq!(body["content"][0]["text"], "hi");
    assert_eq!(body["stop_reason"], "end_turn");
    assert_eq!(body["usage"]["input_tokens"], 7);
    assert_eq!(body["usage"]["cache_read_input_tokens"], 2);
    assert_eq!(body["usage"]["output_tokens"], 3);

    let received = upstream.received().await;
    assert_eq!(received.path, "/v1/chat/completions");
    assert_eq!(received.headers["authorization"], "Bearer upstream-secret");
    assert!(!received.headers.contains_key("anthropic-version"));
    assert!(!received.headers.contains_key("anthropic-beta"));
    assert!(!received.headers.contains_key("x-api-key"));
    let sent = json(&received.body);
    assert_eq!(sent["model"], "actual-chat");
    assert_eq!(sent["messages"][0]["role"], "system");
    assert_eq!(sent["messages"][0]["content"], "be nice");
    assert_eq!(sent["messages"][1]["role"], "user");
    assert_eq!(sent["tools"][0]["function"]["name"], "get_weather");
    assert_eq!(sent["tools"][0]["function"]["parameters"]["type"], "object");
    // OpenAI's reasoning models refuse `max_tokens`.
    assert_eq!(sent["max_completion_tokens"], 64);
    assert!(sent.get("max_tokens").is_none());

    let event = cp.event().await;
    assert_eq!(event.endpoint, "messages");
    assert_eq!(event.requested, "translated-router");
    assert_eq!(event.model, "translated");
    assert_eq!(event.upstream, "openai");
    assert_eq!((event.prompt_tokens, event.completion_tokens), (9, 3));
    let metrics = gateway.metrics().await;
    assert_eq!(
        metrics.sum("lumewarp_messages_requests_total", &[("mode", "translate")]),
        1.0
    );
    assert_eq!(
        metrics.sum(
            "lumewarp_messages_dropped_fields_total",
            &[("field", "top_k")]
        ),
        1.0
    );
    assert_eq!(
        metrics.sum(
            "lumewarp_messages_dropped_fields_total",
            &[("field", "metadata")]
        ),
        1.0
    );
    drop(cp);
}

#[tokio::test]
async fn translate_stream_emits_the_anthropic_event_sequence() {
    let (mut cp, mut upstream, gateway) = setup().await;
    let frames: &[&[u8]] = &[
        b"data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hi\"},\"finish_reason\":null}],\"usage\":null}\n\n",
        b"data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":null}\n\n",
        b"data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"choices\":[],\"usage\":{\"prompt_tokens\":9,\"completion_tokens\":3,\"total_tokens\":12}}\n\n",
        b"data: [DONE]\n\n",
    ];
    upstream.respond(200, "text/event-stream", frames);
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"translated-router","max_tokens":64,"messages":[{"role":"user","content":"hi"}],"stream":true}"#,
        )
        .await;
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    let body = bytes(response).await;
    let names = events(&body);
    assert_eq!(
        names,
        [
            "message_start",
            "ping",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop"
        ],
        "{}",
        String::from_utf8_lossy(&body)
    );
    let text = String::from_utf8_lossy(&body);
    assert!(text.contains("\"model\":\"translated-router\""), "{text}");
    assert!(!text.contains("chat.completion.chunk"), "{text}");

    let received = upstream.received().await;
    let sent = json(&received.body);
    assert_eq!(sent["stream_options"]["include_usage"], true);

    let event = cp.event().await;
    assert_eq!(event.endpoint, "messages");
    assert_eq!((event.prompt_tokens, event.completion_tokens), (9, 3));
    assert!(event.stream);
    drop(cp);
}

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

#[tokio::test]
async fn translated_upstream_error_is_wrapped_with_the_same_status() {
    let (mut cp, upstream, gateway) = setup().await;
    upstream.respond_with(
        429,
        vec![("content-type", "application/json"), ("retry-after", "7")],
        &[b"{\"error\":{\"message\":\"upstream busy\",\"type\":\"rate_limit\"}}"],
    );
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"translated-router","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
        )
        .await;
    assert_eq!(response.status(), 429);
    assert_eq!(response.headers()["retry-after"], "7");
    assert_eq!(response.headers()["content-type"], "application/json");
    let body = json(&bytes(response).await);
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "rate_limit_error");
    assert_eq!(body["error"]["message"], "upstream busy");
    assert!(body["error"].get("lumewarp_code").is_none());

    let event = cp.event().await;
    assert_eq!(event.status, 429);
    assert_eq!(event.error_code, "upstream_429");
    drop(cp);
}

#[tokio::test]
async fn passthrough_upstream_error_body_is_forwarded_untouched() {
    let (mut cp, upstream, gateway) = setup().await;
    let raw = br#"{"type":"error","error":{"type":"invalid_request_error","message":"keep this exact text"}}"#;
    upstream.respond(400, "application/json", &[raw]);
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"public","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
        )
        .await;
    assert_eq!(response.status(), 400);
    assert_eq!(bytes(response).await.as_ref(), raw);

    let event = cp.event().await;
    assert_eq!(event.status, 400);
    assert_eq!(event.error_code, "upstream_400");
    drop(cp);
}

#[tokio::test]
async fn an_untranslatable_body_is_400_and_never_reaches_the_upstream() {
    let (cp, mut upstream, gateway) = setup().await;
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"translated-router","max_tokens":16,"messages":[{"role":"user","content":[{"type":"document","source":{}}]}]}"#,
        )
        .await;
    assert_eq!(response.status(), 400);
    let body = json(&bytes(response).await);
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "invalid_request_error");
    assert_eq!(body["error"]["lumewarp_code"], "invalid_request");
    assert!(
        body["error"]["message"]
            .as_str()
            .unwrap()
            .contains("document"),
        "{}",
        body["error"]["message"]
    );
    upstream.assert_idle();
    drop(cp);
}

#[tokio::test]
async fn a_non_positive_max_tokens_is_400() {
    let (_cp, mut upstream, gateway) = setup().await;
    for body in [
        r#"{"model":"public","messages":[{"role":"user","content":"hi"}]}"#,
        r#"{"model":"public","max_tokens":0,"messages":[{"role":"user","content":"hi"}]}"#,
        r#"{"model":"public","max_tokens":1.5,"messages":[{"role":"user","content":"hi"}]}"#,
    ] {
        let response = gateway.post("/v1/messages", KEY, body).await;
        assert_eq!(response.status(), 400);
        let value = json(&bytes(response).await);
        assert_eq!(value["error"]["lumewarp_code"], "invalid_request");
        assert!(
            value["error"]["message"]
                .as_str()
                .unwrap()
                .contains("max_tokens"),
            "{value}"
        );
    }
    upstream.assert_idle();
}

#[tokio::test]
async fn count_tokens_is_404_in_the_anthropic_envelope() {
    let (_cp, mut upstream, gateway) = setup().await;
    let response = gateway
        .post(
            "/v1/messages/count_tokens",
            KEY,
            r#"{"model":"public","messages":[{"role":"user","content":"hi"}]}"#,
        )
        .await;
    assert_eq!(response.status(), 404);
    let body = json(&bytes(response).await);
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "not_found_error");
    assert_eq!(body["error"]["lumewarp_code"], "not_found");
    upstream.assert_idle();
}

// ---------------------------------------------------------------------------
// Mixed kinds, auth and limits
// ---------------------------------------------------------------------------

#[tokio::test]
async fn mixed_kind_fallback_translates_after_the_vllm_member_fails() {
    let (mut cp, mut upstream, gateway) = setup().await;
    upstream.respond(503, "application/json", &[b"{\"error\":\"retry\"}"]);
    upstream.respond(200, "application/json", &[CHAT_JSON]);
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"mixed","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
        )
        .await;
    assert_eq!(response.status(), 200);
    let body = json(&bytes(response).await);
    assert_eq!(body["type"], "message");
    assert_eq!(body["model"], "mixed");
    assert_eq!(body["content"][0]["text"], "hi");

    let first = upstream.received().await;
    assert_eq!(first.path, "/v1/messages");
    let second = upstream.received().await;
    assert_eq!(second.path, "/v1/chat/completions");
    assert_eq!(json(&second.body)["model"], "actual-chat");

    let event = cp.event().await;
    assert_eq!(event.endpoint, "messages");
    assert_eq!(event.model, "translated");
    assert!(event.fallback);
    assert_eq!(event.attempts, 2);
    drop(cp);
}

#[tokio::test]
async fn x_api_key_is_accepted_alone_or_with_the_same_bearer_and_refused_otherwise() {
    let (_cp, mut upstream, gateway) = setup().await;
    upstream.respond(200, "application/json", &[ANTHROPIC_JSON]);
    let response = gateway
        .request(
            "/v1/messages",
            r#"{"model":"public","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
            &[("x-api-key", KEY)],
        )
        .await;
    assert_eq!(response.status(), 200);
    bytes(response).await;
    let received = upstream.received().await;
    assert!(!received.headers.contains_key("x-api-key"));
    assert_eq!(received.headers["authorization"], "Bearer upstream-secret");

    // Claude Code's apiKeyHelper sends the same secret in both headers.
    upstream.respond(200, "application/json", &[ANTHROPIC_JSON]);
    let both = format!("Bearer {KEY}");
    let response = gateway
        .request(
            "/v1/messages",
            r#"{"model":"public","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
            &[("authorization", both.as_str()), ("x-api-key", KEY)],
        )
        .await;
    assert_eq!(response.status(), 200);
    bytes(response).await;
    upstream.received().await;

    for headers in [
        vec![
            ("authorization", "Bearer some-other-key"),
            ("x-api-key", KEY),
        ],
        vec![("x-api-key", KEY), ("x-api-key", KEY)],
    ] {
        let response = gateway
            .request(
                "/v1/messages",
                r#"{"model":"public","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
                &headers,
            )
            .await;
        assert_eq!(response.status(), 401);
        let body = json(&bytes(response).await);
        assert_eq!(body["type"], "error");
        assert_eq!(body["error"]["type"], "authentication_error");
        assert_eq!(body["error"]["lumewarp_code"], "invalid_api_key");
    }
    upstream.assert_idle();
}

#[tokio::test]
async fn rate_limit_and_budget_refusals_are_anthropic_errors() {
    let (mut cp, upstream, gateway) = setup().await;
    upstream.respond(200, "application/json", &[ANTHROPIC_JSON]);
    let body = r#"{"model":"public","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#;
    assert_eq!(
        gateway
            .post("/v1/messages", LIMITED_KEY, body)
            .await
            .status(),
        200
    );
    let limited = gateway.post("/v1/messages", LIMITED_KEY, body).await;
    assert_eq!(limited.status(), 429);
    assert!(
        limited.headers().get("retry-after").is_some(),
        "the rate-limit error keeps Retry-After"
    );
    let value = json(&bytes(limited).await);
    assert_eq!(value["type"], "error");
    assert_eq!(value["error"]["type"], "rate_limit_error");
    assert_eq!(value["error"]["lumewarp_code"], "rate_limit_exceeded");

    let budget = gateway.post("/v1/messages", BUDGET_KEY, body).await;
    assert_eq!(budget.status(), 429);
    let value = json(&bytes(budget).await);
    assert_eq!(value["error"]["type"], "rate_limit_error");
    assert_eq!(value["error"]["lumewarp_code"], "insufficient_quota");
    assert_eq!(cp.event().await.endpoint, "messages");
    drop(cp);
}

// ---------------------------------------------------------------------------
// Guardrail
// ---------------------------------------------------------------------------

fn guardrail_plugin_dir() -> Option<PathBuf> {
    let path =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../target/plugins-test/llm-middleware");
    path.is_dir().then_some(path)
}

#[tokio::test]
async fn a_guardrail_receives_the_anthropic_body_and_its_rewrite_is_used() {
    let Some(plugins) = guardrail_plugin_dir() else {
        eprintln!(
            "SKIP: build the llm-middleware fixtures with bash gateway/plugins/build.sh --tests"
        );
        return;
    };
    let upstream = Upstream::start().await;
    let guardrails = vec![GuardrailPolicy {
        id: "g1".into(),
        name: "rewrite".into(),
        mode: GuardrailMode::Enforce as i32,
        plugin: Some(PluginRef {
            plugin: "misbehave_test".into(),
            params_json: r#"{"mode":"rewrite"}"#.into(),
            timeout_ms: 0,
        }),
        on_error: GuardrailOnError::FailClosed as i32,
        max_body_bytes: 0,
    }];
    let mut snapshot = snapshot(upstream.addr, guardrails, &["g1"]);
    snapshot.required_capabilities.push("guardrail".into());
    snapshot
        .required_capabilities
        .push("llm_middleware:misbehave_test".into());
    let mut cp = FakeCp::start(snapshot).await;
    let gateway = Gateway::start(
        cp.addr,
        &[("LUMEWARP_LLM_MIDDLEWARE_DIR", plugins.to_str().unwrap())],
    )
    .await;

    let mut upstream = upstream;
    upstream.respond(200, "application/json", &[ANTHROPIC_JSON]);
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"public","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#,
        )
        .await;
    assert_eq!(response.status(), 200);
    bytes(response).await;
    let received = upstream.received().await;
    let sent = json(&received.body);
    assert_eq!(sent["model"], "actual-native");
    assert_eq!(sent["max_tokens"], 16);
    assert_eq!(sent["messages"][0]["content"], "hi");
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "rewritten");
    assert_eq!(event.guardrail_name, "rewrite");
    assert_eq!(event.endpoint, "messages");
    drop(cp);
}

#[tokio::test]
async fn a_client_cancel_while_a_translated_body_is_read_is_still_recorded() {
    use tokio::io::AsyncWriteExt;
    let (mut cp, mut upstream, gateway) = setup().await;
    let held = upstream.respond_open(200, "application/json");
    held.send(Ok(Bytes::from_static(b"{\"id\":\"c\",")))
        .await
        .unwrap();
    let body = r#"{"model":"translated-router","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}"#;
    let mut socket = tokio::net::TcpStream::connect(gateway.addr).await.unwrap();
    socket
        .write_all(
            format!(
                "POST /v1/messages HTTP/1.1\r\nhost: gw\r\nx-api-key: {KEY}\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\r\n{body}",
                body.len()
            )
            .as_bytes(),
        )
        .await
        .unwrap();
    upstream.received().await;
    drop(socket);
    let event = cp.event().await;
    assert_eq!(event.endpoint, "messages");
    assert_eq!(event.status, 499);
    assert_eq!(event.outcome(), RequestOutcome::ClientCancelled);
    assert_eq!(event.upstream, "openai");
    drop(held);
}

#[tokio::test]
async fn an_upstream_error_inside_a_translated_stream_is_recorded_as_an_error() {
    let (mut cp, upstream, gateway) = setup().await;
    let frames: &[&[u8]] = &[
        b"data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":null}]}\n\n",
        b"data: {\"error\":{\"message\":\"boom\",\"type\":\"server_error\"}}\n\n",
    ];
    upstream.respond(200, "text/event-stream", frames);
    let response = gateway
        .post(
            "/v1/messages",
            KEY,
            r#"{"model":"translated-router","max_tokens":16,"messages":[{"role":"user","content":"hi"}],"stream":true}"#,
        )
        .await;
    assert_eq!(response.status(), 200);
    let body = bytes(response).await;
    assert_eq!(events(&body).last().map(String::as_str), Some("error"));
    let event = cp.event().await;
    assert_eq!(event.status, 502);
    assert_eq!(event.error_code, "upstream_error");
    assert_eq!(event.outcome(), RequestOutcome::UpstreamError);
}
