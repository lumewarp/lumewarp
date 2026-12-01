//! End-to-end shared-limits test: two standalone gateways, one Redis, one key.
//!
//! The direct store/script tests live inside the crate (`shared_limits::
//! redis_store::tests`) because this package is a binary with no library
//! target; this file drives the real processes the way an operator would.
//! It skips unless `LUMEWARP_TEST_REDIS_URL` is set (CI runs a redis:7
//! service and sets it).

mod common;
#[path = "common/usage_cp.rs"]
mod usage_cp;

use std::{
    net::TcpListener as StdListener,
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::atomic::{AtomicU64, Ordering},
    time::Duration,
};

use bytes::Bytes;
use common::{bounded, client, Behavior, Mock};
use http_body_util::Full;
use hyper::Request;
use sha2::{Digest, Sha256};

static NEXT: AtomicU64 = AtomicU64::new(0);

fn redis_url() -> Option<String> {
    std::env::var("LUMEWARP_TEST_REDIS_URL")
        .ok()
        .filter(|url| !url.trim().is_empty())
}

fn secret_hash() -> String {
    hex::encode(Sha256::digest(b"shared-secret"))
}

struct Process {
    child: Child,
    addr: String,
    dir: PathBuf,
}

impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn start(upstream: &str, redis: &str, namespace: &str) -> Process {
    let listen = StdListener::bind("127.0.0.1:0").unwrap();
    let admin = StdListener::bind("127.0.0.1:0").unwrap();
    let addr = listen.local_addr().unwrap();
    let admin_addr = admin.local_addr().unwrap();
    drop((listen, admin));
    let dir = std::env::temp_dir().join(format!(
        "lumewarp-shared-test-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let yaml = format!(
        "server:\n  listen: '{addr}'\n  admin_listen: '{admin_addr}'\n\
         upstreams:\n  - {{name: u, kind: openai_compatible, base_url: 'http://{upstream}/v1'}}\n\
         models:\n  - {{type: llm, name: d, upstream: u, upstream_model: actual}}\n\
         routers:\n  - {{name: public, members: [{{model: d}}]}}\n\
         keys:\n  - {{key_id: k, key_sha256: '{}', allow_all_models: true, rate_limits: {{requests_per_minute: 10}}}}\n",
        secret_hash()
    );
    let config = dir.join("config.yaml");
    std::fs::write(&config, yaml).unwrap();
    let stdout = std::fs::File::create(dir.join("stdout.log")).unwrap();
    let stderr = std::fs::File::create(dir.join("stderr.log")).unwrap();
    let child = Command::new(env!("CARGO_BIN_EXE_lumewarp"))
        .arg("--config")
        .arg(&config)
        .arg("--shared-limits-redis-url")
        .arg(redis)
        .arg("--shared-limits-namespace")
        .arg(namespace)
        .arg("--shared-limits-sync-ms")
        .arg("10")
        .env_remove("OTEL_EXPORTER_OTLP_ENDPOINT")
        .env("RUST_LOG", "error")
        .stdout(Stdio::from(stdout))
        .stderr(Stdio::from(stderr))
        .spawn()
        .unwrap();
    Process {
        child,
        addr: format!("http://{addr}"),
        dir,
    }
}

async fn wait_ready(process: &Process) {
    let client = client();
    bounded(async {
        loop {
            let request = Request::builder()
                .uri(format!("{}/healthz", process.addr))
                .body(Full::new(Bytes::new()))
                .unwrap();
            if let Ok(response) = client.request(request).await {
                if response.status() == 200 {
                    return;
                }
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    })
    .await;
}

async fn post(process: &Process) -> u16 {
    let request = Request::builder()
        .method("POST")
        .uri(format!("{}/v1/chat/completions", process.addr))
        .header("authorization", "Bearer shared-secret")
        .header("content-type", "application/json")
        .body(Full::new(Bytes::from_static(b"{\"model\":\"public\"}")))
        .unwrap();
    let response = bounded(client().request(request)).await.unwrap();
    let status = response.status().as_u16();
    // Drain the body so the connection is reusable and the proxy finishes.
    let _ = bounded(http_body_util::BodyExt::collect(response.into_body())).await;
    status
}

async fn cleanup(url: &str, namespace: &str) {
    let Ok(client) = redis::Client::open(url) else {
        return;
    };
    let Ok(mut connection) = client.get_multiplexed_async_connection().await else {
        return;
    };
    let pattern = format!("{{lw:{namespace}}}:*");
    let mut cursor = 0u64;
    loop {
        let Ok((next, keys)) = redis::cmd("SCAN")
            .arg(cursor)
            .arg("MATCH")
            .arg(&pattern)
            .arg("COUNT")
            .arg(1000)
            .query_async::<(u64, Vec<String>)>(&mut connection)
            .await
        else {
            return;
        };
        if !keys.is_empty() {
            let _: Result<i64, _> = redis::cmd("DEL")
                .arg(&keys)
                .query_async(&mut connection)
                .await;
        }
        cursor = next;
        if cursor == 0 {
            return;
        }
    }
}

#[tokio::test]
async fn shared_limits_two_gateways_share_one_window() {
    let Some(url) = redis_url() else {
        return;
    };
    let mock = Mock::start(Behavior::Json).await;
    let namespace = format!(
        "e2e-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    );
    let upstream = mock.addr.to_string();
    let a = start(&upstream, &url, &namespace);
    let b = start(&upstream, &url, &namespace);
    wait_ready(&a).await;
    wait_ready(&b).await;
    // Give both gateways one sync interval to learn about the other before the
    // burst, so the fair share (not the local limit) decides.
    tokio::time::sleep(Duration::from_millis(50)).await;

    let mut admitted = 0;
    let mut limited = 0;
    for i in 0..30 {
        let status = post(if i % 2 == 0 { &a } else { &b }).await;
        match status {
            200 => admitted += 1,
            429 => limited += 1,
            other => panic!("unexpected status {other}"),
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    // One shared window of 10, with the design's at-most-n over-admission.
    assert!(
        (10..=12).contains(&admitted),
        "admitted {admitted}, limited {limited}"
    );
    assert!(limited > 0, "the shared window must eventually reject");
    cleanup(&url, &namespace).await;
}

// ---- shared budgets: gateways in control-plane mode against a fake control plane ----

use std::{
    convert::Infallible,
    io::{BufRead, BufReader},
    net::SocketAddr,
    path::Path,
};

use common::{bytes, TestClient};
use http_body_util::BodyExt;
use hyper::{body::Incoming, service::service_fn, Response};
use hyper_util::rt::TokioIo;
use lumewarp_proto::config::v1::{
    ApiKey, BudgetScope, EffectivePolicy, KeyStatus, Model, Price, Router, RouterMember, Snapshot,
    StreamUsageMode, Team, Upstream as UpstreamConfig, UpstreamKind,
};
use tokio::net::TcpListener;
use usage_cp::FakeCp;

const ZONE: &str = "shared-budget-test";
const TOKEN_ENV: &str = "LUMEWARP_SHARED_BUDGET_TEST_TOKEN";
const KEY: &str = "lw-shared-budget-key";
const CHAT_JSON: &[u8] = br#"{"id":"c","object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}"#;
/// One request costs 5 * 1000 + 3 * 2000 nano-USD; three fit in the remaining.
const REMAINING: i64 = 25_000;
const PRICE: Price = Price {
    input_nano_usd_per_mtok: 1_000_000_000,
    output_nano_usd_per_mtok: 2_000_000_000,
    nano_usd_per_audio_second: 0,
    nano_usd_per_request: 0,
};

fn unix_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
}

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

fn snapshot(upstream: SocketAddr, as_of_ms: i64, window_end_ms: i64) -> Snapshot {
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
                    window_end_unix_ms: window_end_ms,
                }],
                ..Default::default()
            }),
            ..Default::default()
        }],
        teams: vec![Team {
            id: "t1".into(),
            name: "Team one".into(),
        }],
        budget_as_of_unix_ms: as_of_ms,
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
    async fn start(dir: &Path, control_plane: SocketAddr, redis: &str, namespace: &str) -> Self {
        let cached = false;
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
            .args(["--shared-limits-redis-url", redis])
            .args(["--shared-limits-namespace", namespace])
            .args(["--shared-limits-sync-ms", "50"])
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

async fn serve(gateway: &Gateway) -> bool {
    let response = gateway
        .post("/v1/chat/completions", KEY, r#"{"model":"public"}"#)
        .await;
    let status = response.status();
    let _ = bytes(response).await;
    // The charge lands when the body completes.
    tokio::time::sleep(Duration::from_millis(50)).await;
    match status.as_u16() {
        200 => true,
        429 => false,
        other => panic!("unexpected status {other}"),
    }
}

async fn serve_until_refused(gateway: &Gateway) -> usize {
    for served in 0..10 {
        if !serve(gateway).await {
            return served;
        }
    }
    panic!("never refused");
}

fn fresh_namespace(tag: &str) -> String {
    format!(
        "budget-{tag}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    )
}

async fn wait_ledger(dir: &Path) {
    let ledger = dir.join("state/budget-ledger");
    tokio::time::timeout(Duration::from_secs(10), async {
        loop {
            if std::fs::read(&ledger).is_ok_and(|b| b.len() > 90) {
                // One more tick so the sample history carries the spend.
                tokio::time::sleep(Duration::from_millis(1500)).await;
                return;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    })
    .await
    .expect("the ledger is written");
}

#[tokio::test]
async fn two_gateways_share_one_budget() {
    let Some(url) = redis_url() else {
        return;
    };
    let upstream = upstream().await;
    let namespace = fresh_namespace("share");
    let snap = snapshot(upstream, unix_ms() - 60_000, unix_ms() + 86_400_000);
    let cp = FakeCp::start(snap).await;
    let (dir_a, dir_b) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
    let a = Gateway::start(dir_a.path(), cp.addr, &url, &namespace).await;
    let b = Gateway::start(dir_b.path(), cp.addr, &url, &namespace).await;
    // Alone each would serve three (25 000 / 11 000, rounded up by the check).
    assert!(serve(&a).await);
    assert!(serve(&a).await);
    // The sync interval is a quarter second; wait for B to read A's spend.
    tokio::time::sleep(Duration::from_millis(1500)).await;
    assert_eq!(
        serve_until_refused(&b).await,
        1,
        "22 000 from A plus one request of B exhausts the 25 000"
    );
    // And A learns B's spend in turn.
    tokio::time::sleep(Duration::from_millis(1500)).await;
    assert_eq!(serve_until_refused(&a).await, 0);
    assert_eq!(
        a.metrics()
            .await
            .value("lumewarp_shared_limits_budget_scopes", &[]),
        1.0
    );
    drop((a, b));
    cleanup(&url, &namespace).await;
}

#[tokio::test]
async fn spend_before_the_snapshots_as_of_is_not_counted() {
    let Some(url) = redis_url() else {
        return;
    };
    let upstream = upstream().await;
    let namespace = fresh_namespace("asof");
    let window = unix_ms() + 86_400_000;
    let cp_a = FakeCp::start(snapshot(upstream, unix_ms() - 60_000, window)).await;
    let dir_a = tempfile::tempdir().unwrap();
    let a = Gateway::start(dir_a.path(), cp_a.addr, &url, &namespace).await;
    assert!(serve(&a).await);
    assert!(serve(&a).await);
    // A's spend is sampled once a second and the cutoff trails as_of by 3 s.
    tokio::time::sleep(Duration::from_millis(5000)).await;
    // B's control plane read the spend after that: it is in `remaining`.
    let cp_b = FakeCp::start(snapshot(upstream, unix_ms(), window)).await;
    let dir_b = tempfile::tempdir().unwrap();
    let b = Gateway::start(dir_b.path(), cp_b.addr, &url, &namespace).await;
    tokio::time::sleep(Duration::from_millis(1500)).await;
    assert_eq!(
        serve_until_refused(&b).await,
        3,
        "A's earlier spend must not be counted again"
    );
    drop((a, b));
    cleanup(&url, &namespace).await;
}

#[tokio::test]
async fn redis_down_falls_back_to_per_gateway_counting() {
    // Nothing listens on this port: every sync fails.
    let dead = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("redis://{}", dead.local_addr().unwrap());
    drop(dead);
    let upstream = upstream().await;
    let namespace = fresh_namespace("down");
    let cp = FakeCp::start(snapshot(
        upstream,
        unix_ms() - 60_000,
        unix_ms() + 86_400_000,
    ))
    .await;
    let (dir_a, dir_b) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
    let a = Gateway::start(dir_a.path(), cp.addr, &url, &namespace).await;
    let b = Gateway::start(dir_b.path(), cp.addr, &url, &namespace).await;
    assert_eq!(serve_until_refused(&a).await, 3);
    assert_eq!(serve_until_refused(&b).await, 3, "N x, as documented");
}

#[tokio::test]
async fn a_restart_does_not_double_count_its_own_spend() {
    let Some(url) = redis_url() else {
        return;
    };
    let upstream = upstream().await;
    let namespace = fresh_namespace("restart");
    let cp = FakeCp::start(snapshot(
        upstream,
        unix_ms() - 60_000,
        unix_ms() + 86_400_000,
    ))
    .await;
    let dir = tempfile::tempdir().unwrap();
    let mut a = Gateway::start(dir.path(), cp.addr, &url, &namespace).await;
    assert!(serve(&a).await);
    assert!(serve(&a).await);
    wait_ledger(dir.path()).await;
    a.kill();

    // Same state dir: the ledger (and its lineage) come back. Its predecessor's
    // Redis field is the same field, so its 22 000 count once, not twice.
    let a2 = Gateway::start(dir.path(), cp.addr, &url, &namespace).await;
    tokio::time::sleep(Duration::from_millis(1500)).await;
    assert_eq!(serve_until_refused(&a2).await, 1);
    drop(a2);
    cleanup(&url, &namespace).await;
}
