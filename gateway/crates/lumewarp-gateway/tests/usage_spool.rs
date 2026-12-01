//! Durable usage spool end to end: the gateway binary in control-plane mode
//! against the fake control plane, killed with SIGKILL while the spool holds an
//! unACKed event, then restarted.

mod common;
#[path = "common/usage_cp.rs"]
mod usage_cp;

use std::{
    convert::Infallible,
    io::{BufRead, BufReader},
    net::SocketAddr,
    path::Path,
    process::{Child, Command, Stdio},
    sync::atomic::Ordering,
    time::Duration,
};

use bytes::Bytes;
use common::{bounded, bytes, client, TestClient};
use http_body_util::{BodyExt, Full};
use hyper::{body::Incoming, service::service_fn, Request, Response};
use hyper_util::rt::TokioIo;
use lumewarp_proto::config::v1::{
    ApiKey, EffectivePolicy, KeyStatus, Model, Price, Router, RouterMember, Snapshot,
    StreamUsageMode, Team, Upstream as UpstreamConfig, UpstreamKind,
};
use sha2::{Digest, Sha256};
use tokio::net::TcpListener;
use usage_cp::FakeCp;

const ZONE: &str = "spool-test";
const TOKEN_ENV: &str = "LUMEWARP_SPOOL_TEST_TOKEN";
const KEY: &str = "lw-spool-key";
const CHAT_JSON: &[u8] = br#"{"id":"c","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}"#;
const PRICE: Price = Price {
    input_nano_usd_per_mtok: 1_000_000_000,
    output_nano_usd_per_mtok: 2_000_000_000,
    nano_usd_per_audio_second: 0,
    nano_usd_per_request: 0,
};

async fn upstream() -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        loop {
            let Ok((socket, _)) = listener.accept().await else {
                return;
            };
            tokio::spawn(async move {
                let service = service_fn(|request: Request<Incoming>| async move {
                    let _ = request.into_body().collect().await;
                    let mut response = Response::new(Full::new(Bytes::from_static(CHAT_JSON)));
                    response.headers_mut().insert(
                        "content-type",
                        "application/json".parse().expect("valid content type"),
                    );
                    Ok::<_, Infallible>(response)
                });
                let _ = hyper::server::conn::http1::Builder::new()
                    .serve_connection(TokioIo::new(socket), service)
                    .await;
            });
        }
    });
    addr
}

fn snapshot(upstream: SocketAddr) -> Snapshot {
    Snapshot {
        version: 1,
        zone: ZONE.into(),
        upstreams: vec![UpstreamConfig {
            name: "u".into(),
            kind: UpstreamKind::Vllm as i32,
            base_url: format!("http://{upstream}/v1"),
            timeout_ms: 5000,
            stream_usage_mode: StreamUsageMode::Unspecified as i32,
            ..Default::default()
        }],
        models: vec![Model {
            r#type: 1,
            name: "d".into(),
            upstream: "u".into(),
            upstream_model: "actual".into(),
            price: Some(PRICE),
            ..Default::default()
        }],
        routers: vec![Router {
            name: "public".into(),
            members: vec![RouterMember {
                model: "d".into(),
                weight: 1,
                ..Default::default()
            }],
            strategy: "weighted".into(),
            ..Default::default()
        }],
        api_keys: vec![ApiKey {
            key_id: "k1".into(),
            key_hash: Sha256::digest(KEY.as_bytes()).to_vec(),
            team_id: "t1".into(),
            status: KeyStatus::Active as i32,
            policy: Some(EffectivePolicy {
                allow_all_models: true,
                ..Default::default()
            }),
            ..Default::default()
        }],
        teams: vec![Team {
            id: "t1".into(),
            name: "Team one".into(),
        }],
        required_capabilities: vec!["strategy:weighted".into()],
        ..Default::default()
    }
}

struct Gateway {
    child: Option<Child>,
    addr: SocketAddr,
    admin: SocketAddr,
    http: TestClient,
}

impl Gateway {
    /// Starts the binary. `spool` = `None` exercises the default
    /// `<state-dir>/usage-spool`.
    async fn start(dir: &Path, control_plane: SocketAddr, spool: Option<&Path>) -> Self {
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
            .arg("--usage-spool-max-bytes")
            .arg((1u64 << 20).to_string())
            .env(TOKEN_ENV, "gw-secret")
            .env_remove("OTEL_EXPORTER_OTLP_ENDPOINT")
            .env(
                "RUST_LOG",
                "lumewarp::config_stream=info,lumewarp::server=info",
            )
            .env("NO_COLOR", "1")
            .stdout(Stdio::piped())
            .stderr(Stdio::from(
                std::fs::File::create(dir.join("stderr.log")).unwrap(),
            ));
        if let Some(spool) = spool {
            command.arg("--usage-spool-dir").arg(spool);
        }
        let mut child = command.spawn().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        std::thread::spawn(move || {
            let mut ready_tx = Some(ready_tx);
            let (mut applied, mut listening) = (false, false);
            let mut addresses = None;
            for line in BufReader::new(stdout).lines() {
                let Ok(line) = line else {
                    break;
                };
                applied |= line.contains("config applied");
                listening |= line.contains("lumewarp gateway listening");
                if line.contains("lumewarp gateway listening") {
                    let addr = line
                        .split_whitespace()
                        .find_map(|p| p.strip_prefix("listen="))
                        .unwrap()
                        .parse::<SocketAddr>()
                        .unwrap();
                    let admin = line
                        .split_whitespace()
                        .find_map(|p| p.strip_prefix("admin_listen="))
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
        let (addr, admin) = tokio::time::timeout(Duration::from_secs(10), ready_rx)
            .await
            .unwrap_or_else(|_| panic!("gateway did not become ready: {}", logs(dir)))
            .expect("gateway exited before it was ready");
        Self {
            child: Some(child),
            addr,
            admin,
            http: client(),
        }
    }

    async fn post(&self, path: &str, secret: &str, body: &str) -> Response<Incoming> {
        let request = Request::builder()
            .method("POST")
            .uri(format!("http://{}{path}", self.addr))
            .header("authorization", format!("Bearer {secret}"))
            .header("content-type", "application/json")
            .body(Full::new(Bytes::from(body.to_owned())))
            .unwrap();
        bounded(self.http.request(request))
            .await
            .expect("gateway response")
    }

    async fn metrics(&self) -> common::Prometheus {
        let request = Request::builder()
            .uri(format!("http://{}/metrics", self.admin))
            .body(Full::new(Bytes::new()))
            .unwrap();
        let response = bounded(self.http.request(request)).await.unwrap();
        common::Prometheus::parse(std::str::from_utf8(&bytes(response).await).unwrap())
    }

    fn kill(&mut self) {
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

impl Drop for Gateway {
    fn drop(&mut self) {
        self.kill();
    }
}

fn logs(dir: &Path) -> String {
    std::fs::read_to_string(dir.join("stderr.log")).unwrap_or_default()
}

fn spool_bytes(dir: &Path) -> u64 {
    std::fs::read_dir(dir)
        .map(|entries| {
            entries
                .filter_map(|entry| entry.ok())
                .filter(|entry| {
                    entry
                        .file_name()
                        .to_str()
                        .is_some_and(|name| name.starts_with("seg-"))
                })
                .map(|entry| entry.metadata().map_or(0, |meta| meta.len()))
                .sum()
        })
        .unwrap_or(0)
}

#[tokio::test]
async fn an_unacked_event_replays_after_a_crash() {
    let upstream = upstream().await;
    let snapshot = snapshot(upstream);
    let dir = tempfile::tempdir().unwrap();

    // The first control plane records nothing: every Report is UNAVAILABLE.
    let failing = FakeCp::start(snapshot.clone()).await;
    failing.state.fail.store(u32::MAX, Ordering::SeqCst);
    let mut gateway =
        Gateway::start(dir.path(), failing.addr, Some(&dir.path().join("spool"))).await;
    let response = gateway
        .post("/v1/chat/completions", KEY, r#"{"model":"public"}"#)
        .await;
    assert_eq!(response.status(), 200);
    let request_id = response
        .headers()
        .get("x-lumewarp-request-id")
        .expect("request id header")
        .to_str()
        .unwrap()
        .to_owned();
    let _ = bytes(response).await;

    let spool = dir.path().join("spool");
    tokio::time::timeout(Duration::from_secs(10), async {
        while spool_bytes(&spool) == 0 {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .expect("the event reaches the spool");
    // The writer fsyncs at least every 100 ms; give it time to publish.
    tokio::time::sleep(Duration::from_millis(250)).await;
    let metrics = gateway.metrics().await;
    assert!(
        metrics.value("lumewarp_usage_spool_bytes", &[]) > 0.0,
        "spool bytes gauge is zero"
    );
    gateway.kill();
    drop(failing);

    // A new control plane accepts the replayed event.
    let mut accepting = FakeCp::start(snapshot).await;
    let _gateway = Gateway::start(dir.path(), accepting.addr, Some(&spool)).await;
    let report = accepting.report().await;
    assert_eq!(report.event.request_id, request_id);
    assert_eq!(report.event.prompt_tokens, 5);
    assert_eq!(report.event.completion_tokens, 3);
    assert_eq!(report.event.status, 200);
    assert_eq!(report.event.endpoint, "chat_completions");
    assert_eq!(report.event.model, "d");
    assert_eq!(report.event.team_id, "t1");
}

#[tokio::test]
async fn the_default_spool_lives_under_the_state_dir() {
    let upstream = upstream().await;
    let snapshot = snapshot(upstream);
    let dir = tempfile::tempdir().unwrap();
    let cp = FakeCp::start(snapshot).await;
    // Keep the batch in the spool long enough to observe the default path.
    cp.state.fail.store(u32::MAX, Ordering::SeqCst);
    let mut gateway = Gateway::start(dir.path(), cp.addr, None).await;
    let response = gateway
        .post("/v1/chat/completions", KEY, r#"{"model":"public"}"#)
        .await;
    assert_eq!(response.status(), 200);
    let _ = bytes(response).await;
    let default = dir.path().join("state/usage-spool");
    tokio::time::timeout(Duration::from_secs(10), async {
        while spool_bytes(&default) == 0 {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .expect("<state-dir>/usage-spool receives the event");
    gateway.kill();
}
