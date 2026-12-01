//! Local budget guard end to end: the gateway binary in control-plane mode
//! against the fake control plane. The control plane goes away after the first
//! snapshot; budgets still hold, and a restart from the state dir keeps the
//! spend.

mod common;
#[path = "common/usage_cp.rs"]
mod usage_cp;

use std::{
    convert::Infallible,
    io::{BufRead, BufReader},
    net::SocketAddr,
    path::Path,
    process::{Child, Command, Stdio},
    time::Duration,
};

use bytes::Bytes;
use common::{bounded, bytes, client, TestClient};
use http_body_util::{BodyExt, Full};
use hyper::{body::Incoming, service::service_fn, Request, Response};
use hyper_util::rt::TokioIo;
use lumewarp_proto::config::v1::{
    ApiKey, BudgetScope, EffectivePolicy, KeyStatus, Model, Price, Router, RouterMember, Snapshot,
    StreamUsageMode, Team, Upstream as UpstreamConfig, UpstreamKind,
};
use sha2::{Digest, Sha256};
use tokio::net::TcpListener;
use usage_cp::FakeCp;

const ZONE: &str = "budget-test";
const TOKEN_ENV: &str = "LUMEWARP_BUDGET_TEST_TOKEN";
const KEY: &str = "lw-budget-key";
const CHAT_JSON: &[u8] = br#"{"id":"c","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}"#;
/// One request costs 5 * 1000 + 3 * 2000 nano-USD.
const COST: i64 = 11_000;
/// Three requests fit, the fourth is refused.
const REMAINING: i64 = 25_000;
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
                budget_scopes: vec![BudgetScope {
                    id: "team:t1".into(),
                    remaining_nano_usd: REMAINING,
                    window_end_unix_ms: unix_ms() + 86_400_000,
                }],
                ..Default::default()
            }),
            ..Default::default()
        }],
        teams: vec![Team {
            id: "t1".into(),
            name: "Team one".into(),
        }],
        budget_as_of_unix_ms: unix_ms() - 60_000,
        required_capabilities: vec!["strategy:weighted".into()],
        ..Default::default()
    }
}

fn unix_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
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
    async fn start(dir: &Path, control_plane: SocketAddr, cached: bool) -> Self {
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
            .env_remove("OTEL_EXPORTER_OTLP_ENDPOINT")
            .env(
                "RUST_LOG",
                "lumewarp::config_stream=info,lumewarp::server=info,lumewarp::budget=info",
            )
            .env("NO_COLOR", "1")
            .stdout(Stdio::piped())
            .stderr(Stdio::from(
                std::fs::File::create(dir.join("stderr.log")).unwrap(),
            ));
        let mut child = command.spawn().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        std::thread::spawn(move || {
            let mut ready_tx = Some(ready_tx);
            let (mut applied, mut listening) = (cached, false);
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

async fn dead_address() -> SocketAddr {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    listener.local_addr().unwrap()
}

/// Requests until one is refused; returns how many were served.
async fn until_refused(gateway: &Gateway) -> usize {
    for served in 0..10 {
        let response = gateway
            .post("/v1/chat/completions", KEY, r#"{"model":"public"}"#)
            .await;
        let status = response.status();
        let body = bytes(response).await;
        if status == 429 {
            let json: serde_json::Value = serde_json::from_slice(&body).unwrap();
            assert_eq!(json["error"]["code"], "insufficient_quota", "{json}");
            return served;
        }
        assert_eq!(status, 200);
        // The charge lands when the response body completes.
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    panic!("never refused");
}

#[tokio::test]
async fn the_budget_holds_while_the_control_plane_is_away() {
    let upstream = upstream().await;
    let dir = tempfile::tempdir().unwrap();
    let cp = FakeCp::start(snapshot(upstream)).await;
    let gateway = Gateway::start(dir.path(), cp.addr, false).await;
    drop(cp);

    assert_eq!(
        until_refused(&gateway).await,
        (REMAINING / COST + 1) as usize
    );
    // Refused again, without reaching the model.
    assert_eq!(until_refused(&gateway).await, 0);
    let metrics = gateway.metrics().await;
    assert_eq!(
        metrics.sum(
            "lumewarp_budget_guard_rejections_total",
            &[("scope_kind", "team")]
        ),
        2.0
    );
    // The gauge is refreshed by the once-a-second ledger task.
    tokio::time::timeout(Duration::from_secs(5), async {
        while gateway
            .metrics()
            .await
            .value("lumewarp_budget_guard_scopes", &[])
            != 1.0
        {
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    })
    .await
    .expect("the tracked-scopes gauge reaches 1");
}

#[tokio::test]
async fn a_restart_keeps_the_spend() {
    let upstream = upstream().await;
    let dir = tempfile::tempdir().unwrap();
    let cp = FakeCp::start(snapshot(upstream)).await;
    let mut gateway = Gateway::start(dir.path(), cp.addr, false).await;
    for _ in 0..2 {
        let response = gateway
            .post("/v1/chat/completions", KEY, r#"{"model":"public"}"#)
            .await;
        assert_eq!(response.status(), 200);
        let _ = bytes(response).await;
    }
    let ledger = dir.path().join("state/budget-ledger");
    // Written once a second when it changed; wait for the spend to be in it.
    tokio::time::timeout(Duration::from_secs(10), async {
        loop {
            if std::fs::read(&ledger).is_ok_and(|b| b.len() > 60) {
                tokio::time::sleep(Duration::from_millis(1500)).await;
                return;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    })
    .await
    .expect("the ledger is written");
    gateway.kill();
    drop(cp);

    // The control plane is gone; the cached snapshot and the ledger remain.
    let gateway = Gateway::start(dir.path(), dead_address().await, true).await;
    assert_eq!(until_refused(&gateway).await, 1);
}
