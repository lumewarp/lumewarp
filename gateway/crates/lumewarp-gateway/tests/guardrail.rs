//! Pre-request guardrails end to end (G1): the gateway binary in control-plane
//! mode against the fake control plane, with the `pii-redact` example and the
//! `misbehave` fixture loaded as kind-4 plugins.
//!
//! Scenarios: a rewrite reaches the upstream and is reported; an enforcing deny
//! answers 400 and keeps its rpm count; a monitor deny changes nothing; a trap
//! fails closed (503) or open (200); a rewrite that changes `model` is refused;
//! a guardrail named by both the key and the callable runs once; a request
//! without guardrails is unaffected.
//!
//! The components are built by `bash gateway/plugins/build.sh --tests`;
//! without them the test prints a SKIP line (like the strategy fixtures).

mod common;
#[path = "common/usage_cp.rs"]
mod usage_cp;

use std::{
    io::{BufRead, BufReader},
    net::SocketAddr,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    time::Duration,
};

use bytes::Bytes;
use common::{bounded, bytes, client, Behavior, Mock, TestClient};
use http_body_util::Full;
use hyper::{body::Incoming, Request, Response, StatusCode};
use lumewarp_proto::config::v1::{
    ApiKey, EffectivePolicy, GuardrailMode, GuardrailOnError, GuardrailPolicy, KeyStatus, Model,
    ModelType, PluginRef, RateLimit, RateLimitScope, Snapshot, StreamUsageMode, Team,
    Upstream as UpstreamConfig, UpstreamKind,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use usage_cp::FakeCp;

const ZONE: &str = "guardrail-test";
const TOKEN_ENV: &str = "LUMEWARP_GUARDRAIL_TEST_TOKEN";
const KEY: &str = "lw-guardrail-key";

fn hash(secret: &str) -> Vec<u8> {
    Sha256::digest(secret.as_bytes()).to_vec()
}

fn policy(
    id: &str,
    plugin: &str,
    params: &str,
    mode: GuardrailMode,
    on_error: GuardrailOnError,
) -> GuardrailPolicy {
    GuardrailPolicy {
        id: id.into(),
        name: id.into(),
        mode: mode as i32,
        plugin: Some(PluginRef {
            plugin: plugin.into(),
            params_json: params.into(),
            timeout_ms: 0,
        }),
        on_error: on_error as i32,
        max_body_bytes: 0,
    }
}

fn pii(id: &str, action: &str, mode: GuardrailMode, on_error: GuardrailOnError) -> GuardrailPolicy {
    policy(
        id,
        "pii_redact",
        &format!(r#"{{"action":"{action}"}}"#),
        mode,
        on_error,
    )
}

fn misbehave(
    id: &str,
    mode: &str,
    guardrail_mode: GuardrailMode,
    on_error: GuardrailOnError,
) -> GuardrailPolicy {
    policy(
        id,
        "misbehave_test",
        &format!(r#"{{"mode":"{mode}"}}"#),
        guardrail_mode,
        on_error,
    )
}

fn snapshot(
    upstream: SocketAddr,
    guardrails: Vec<GuardrailPolicy>,
    key_ids: &[&str],
    name_ids: &[&str],
    rpm: u32,
) -> Snapshot {
    let mut scopes = Vec::new();
    if rpm > 0 {
        scopes.push(RateLimitScope {
            id: "key:k1".into(),
            limit: Some(RateLimit {
                requests_per_minute: rpm,
                tokens_per_minute: 0,
            }),
        });
    }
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
            r#type: ModelType::Llm as i32,
            name: "d".into(),
            upstream: "u".into(),
            upstream_model: "actual".into(),
            guardrail_ids: name_ids.iter().map(|s| (*s).to_owned()).collect(),
            ..Default::default()
        }],
        api_keys: vec![ApiKey {
            key_id: "k1".into(),
            key_hash: hash(KEY),
            team_id: "t1".into(),
            status: KeyStatus::Active as i32,
            policy: Some(EffectivePolicy {
                allow_all_models: true,
                rate_limit_scopes: scopes,
                guardrail_ids: key_ids.iter().map(|s| (*s).to_owned()).collect(),
                ..Default::default()
            }),
            ..Default::default()
        }],
        teams: vec![Team {
            id: "t1".into(),
            name: "Team one".into(),
        }],
        guardrails,
        required_capabilities: vec![
            "guardrail".into(),
            "llm_middleware:pii_redact".into(),
            "llm_middleware:misbehave_test".into(),
        ],
        ..Default::default()
    }
}

// ---------------------------------------------------------------------------
// Processes
// ---------------------------------------------------------------------------

/// Both components in one directory: the binary loads one directory per kind.
fn plugin_dir(dir: &Path) -> Option<PathBuf> {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../target");
    let sources = [
        (
            root.join("plugins/llm-middleware/pii-redact.wasm"),
            "pii-redact.wasm",
        ),
        (
            root.join("plugins-test/llm-middleware/misbehave.wasm"),
            "misbehave.wasm",
        ),
    ];
    if sources.iter().any(|(source, _)| !source.exists()) {
        eprintln!(
            "SKIP: build the llm-middleware components with bash gateway/plugins/build.sh --tests"
        );
        return None;
    }
    let dest = dir.join("llm-middleware");
    std::fs::create_dir_all(&dest).unwrap();
    for (source, name) in sources {
        std::fs::copy(source, dest.join(name)).unwrap();
    }
    Some(dest)
}

struct Gateway {
    child: Option<Child>,
    addr: SocketAddr,
    admin: SocketAddr,
    http: TestClient,
}

impl Gateway {
    async fn start(dir: &Path, control_plane: &FakeCp) -> Result<Self, ()> {
        let Some(plugins) = plugin_dir(dir) else {
            return Err(());
        };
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
            .args(["--control-plane", &format!("http://{}", control_plane.addr)])
            .args(["--gateway-token-env", TOKEN_ENV])
            .arg("--state-dir")
            .arg(dir.join("state"))
            .args(["--zone", ZONE])
            .arg("--local-config")
            .arg(&local)
            .env(TOKEN_ENV, "gw-secret")
            .env("LUMEWARP_LLM_MIDDLEWARE_DIR", plugins)
            .env_remove("LUMEWARP_ROUTER_PLUGIN_DIR")
            .env_remove("LUMEWARP_AUTH_PLUGIN_DIR")
            .env_remove("LUMEWARP_A2A_MIDDLEWARE_DIR")
            .env_remove("OTEL_EXPORTER_OTLP_ENDPOINT")
            .env("NO_COLOR", "1")
            .env(
                "RUST_LOG",
                "lumewarp::config_stream=info,lumewarp::server=info,lumewarp::guardrail=info",
            )
            .stdout(Stdio::piped())
            .stderr(Stdio::from(
                std::fs::File::create(dir.join("stderr.log")).unwrap(),
            ));
        let mut child = command.spawn().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
        std::thread::spawn(move || {
            let mut ready_tx = Some(ready_tx);
            let mut applied = false;
            let mut listening = false;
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
        Ok(Self {
            child: Some(child),
            addr,
            admin,
            http: client(),
        })
    }

    async fn post(&self, body: &str) -> Response<Incoming> {
        let request = Request::builder()
            .method("POST")
            .uri(format!("http://{}/v1/chat/completions", self.addr))
            .header("authorization", format!("Bearer {KEY}"))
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

/// A gateway ready for `snapshot`; `None` when the components were not built.
async fn start(
    dir: &Path,
    guardrails: Vec<GuardrailPolicy>,
    key_ids: &[&str],
    name_ids: &[&str],
    rpm: u32,
) -> Option<(Gateway, FakeCp, Mock)> {
    let mock = Mock::start(Behavior::Json).await;
    let cp = FakeCp::start(snapshot(mock.addr, guardrails, key_ids, name_ids, rpm)).await;
    let gateway = Gateway::start(dir, &cp).await.ok()?;
    Some((gateway, cp, mock))
}

fn body_with_email() -> &'static str {
    r#"{"model":"d","stream":false,"messages":[{"role":"user","content":"mail me at a@b.co"}]}"#
}

fn clean_body() -> &'static str {
    r#"{"model":"d","stream":false,"messages":[{"role":"user","content":"hello"}]}"#
}

/// The upstream sees the upstream model name, but the payload is unchanged.
fn same_payload(recorded: &Bytes, original: &str) {
    let got: Value = serde_json::from_slice(recorded).unwrap();
    let want: Value = serde_json::from_str(original).unwrap();
    assert_eq!(got["messages"], want["messages"]);
    assert_eq!(got["stream"], want["stream"]);
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_rewrite_reaches_the_upstream_and_is_reported() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, mut mock)) = start(
        dir.path(),
        vec![pii(
            "redact",
            "redact",
            GuardrailMode::Enforce,
            GuardrailOnError::FailClosed,
        )],
        &[],
        &["redact"],
        0,
    )
    .await
    else {
        return;
    };
    let response = gateway.post(body_with_email()).await;
    assert_eq!(response.status(), 200);
    let _ = bytes(response).await;
    let recorded = mock.next().await;
    let text = std::str::from_utf8(&recorded.body).unwrap();
    assert!(text.contains("[EMAIL]"), "{text}");
    assert!(!text.contains("a@b.co"), "{text}");
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "rewritten");
    assert_eq!(event.guardrail_name, "redact");
    let metrics = gateway.metrics().await;
    assert_eq!(
        metrics.sum(
            "lumewarp_guardrail_decisions_total",
            &[("guardrail", "redact"), ("action", "rewritten")]
        ),
        1.0
    );
    assert_eq!(
        metrics.sum(
            "lumewarp_guardrail_duration_seconds_count",
            &[("guardrail", "redact")]
        ),
        1.0
    );
}

/// A streaming rewrite on a model that forces usage: the include_usage splice
/// must use spans of the rewritten bytes, not of the original body.
#[tokio::test]
async fn a_streaming_rewrite_keeps_usage_injection_inside_the_new_body() {
    let dir = tempfile::tempdir().unwrap();
    let mut snap = snapshot(
        "127.0.0.1:1".parse().unwrap(),
        vec![pii(
            "redact",
            "redact",
            GuardrailMode::Enforce,
            GuardrailOnError::FailClosed,
        )],
        &[],
        &["redact"],
        0,
    );
    let mut mock = Mock::start(Behavior::Json).await;
    snap.upstreams[0].base_url = format!("http://{}/v1", mock.addr);
    snap.upstreams[0].stream_usage_mode = StreamUsageMode::IncludeUsage as i32;
    let cp = FakeCp::start(snap).await;
    let Ok(gateway) = Gateway::start(dir.path(), &cp).await else {
        return;
    };
    for options in [
        r#""stream_options":{"include_usage":false},"#,
        r#""stream_options":{},"#,
        r#""stream_options":null,"#,
        "",
    ] {
        let body = format!(
            r#"{{"model":"d","stream":true,{options}"messages":[{{"role":"user","content":"mail me at a@b.co, a long enough message to move every offset"}}]}}"#
        );
        let response = gateway.post(&body).await;
        let _ = bytes(response).await;
        let recorded = mock.next().await;
        let text = std::str::from_utf8(&recorded.body).unwrap();
        let sent: Value = serde_json::from_str(text).unwrap_or_else(|e| panic!("{e}: {text}"));
        assert_eq!(sent["stream_options"]["include_usage"], true, "{text}");
        assert_eq!(text.matches("\"stream_options\"").count(), 1, "{text}");
        assert_eq!(sent["model"], "actual", "{text}");
        assert!(text.contains("[EMAIL]"), "{text}");
    }
}

#[tokio::test]
async fn an_enforce_deny_answers_400_and_keeps_its_rpm_count() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, mut mock)) = start(
        dir.path(),
        vec![pii(
            "deny",
            "deny",
            GuardrailMode::Enforce,
            GuardrailOnError::FailClosed,
        )],
        &[],
        &["deny"],
        1,
    )
    .await
    else {
        return;
    };
    let response = gateway.post(body_with_email()).await;
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    let body = bytes(response).await;
    let json: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(json["error"]["code"], "content_policy_violation");
    assert_eq!(json["error"]["type"], "invalid_request_error");
    assert_eq!(
        json["error"]["message"], "request contains personal data",
        "the guest message reaches the client"
    );
    assert!(
        tokio::time::timeout(Duration::from_millis(300), mock.next())
            .await
            .is_err(),
        "a denied request never reaches the upstream"
    );
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "denied");
    assert_eq!(event.guardrail_name, "deny");
    assert_eq!(event.status, 400);
    assert_eq!(event.error_code, "content_policy_violation");
    // The request counted against rpm before the guardrail ran.
    assert_eq!(gateway.post(body_with_email()).await.status(), 429);
    let metrics = gateway.metrics().await;
    assert_eq!(
        metrics.sum(
            "lumewarp_requests_total",
            &[
                ("status", "400"),
                ("error_source", "guardrail"),
                ("code", "content_policy_violation"),
            ]
        ),
        1.0
    );
}

#[tokio::test]
async fn a_monitor_deny_is_recorded_and_continues() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, mut mock)) = start(
        dir.path(),
        vec![pii(
            "monitor",
            "deny",
            GuardrailMode::Monitor,
            GuardrailOnError::FailClosed,
        )],
        &[],
        &["monitor"],
        0,
    )
    .await
    else {
        return;
    };
    let response = gateway.post(body_with_email()).await;
    assert_eq!(response.status(), 200);
    let _ = bytes(response).await;
    let recorded = mock.next().await;
    same_payload(&recorded.body, body_with_email());
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "monitor_denied");
    assert_eq!(event.guardrail_name, "monitor");
}

#[tokio::test]
async fn a_monitor_rewrite_is_not_applied() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, _cp, mut mock)) = start(
        dir.path(),
        vec![pii(
            "monitor",
            "redact",
            GuardrailMode::Monitor,
            GuardrailOnError::FailClosed,
        )],
        &[],
        &["monitor"],
        0,
    )
    .await
    else {
        return;
    };
    assert_eq!(gateway.post(body_with_email()).await.status(), 200);
    let recorded = mock.next().await;
    let text = std::str::from_utf8(&recorded.body).unwrap();
    assert!(text.contains("a@b.co"), "{text}");
}

#[tokio::test]
async fn a_trap_fails_closed_with_503() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, mut mock)) = start(
        dir.path(),
        vec![misbehave(
            "trap",
            "trap",
            GuardrailMode::Enforce,
            GuardrailOnError::FailClosed,
        )],
        &[],
        &["trap"],
        0,
    )
    .await
    else {
        return;
    };
    let response = gateway.post(clean_body()).await;
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    let body = bytes(response).await;
    let json: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(json["error"]["code"], "guardrail_unavailable");
    assert!(
        tokio::time::timeout(Duration::from_millis(300), mock.next())
            .await
            .is_err()
    );
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "error_closed");
    assert_eq!(event.guardrail_name, "trap");
    assert_eq!(event.error_code, "guardrail_unavailable");
}

#[tokio::test]
async fn a_trap_fails_open_and_continues() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, mut mock)) = start(
        dir.path(),
        vec![misbehave(
            "trap",
            "trap",
            GuardrailMode::Enforce,
            GuardrailOnError::FailOpen,
        )],
        &[],
        &["trap"],
        0,
    )
    .await
    else {
        return;
    };
    assert_eq!(gateway.post(clean_body()).await.status(), 200);
    let recorded = mock.next().await;
    same_payload(&recorded.body, clean_body());
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "error_open");
    assert_eq!(event.guardrail_name, "trap");
}

#[tokio::test]
async fn a_rewrite_that_changes_the_model_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, mut mock)) = start(
        dir.path(),
        vec![misbehave(
            "changer",
            "rewrite_model",
            GuardrailMode::Enforce,
            GuardrailOnError::FailClosed,
        )],
        &[],
        &["changer"],
        0,
    )
    .await
    else {
        return;
    };
    let response = gateway.post(clean_body()).await;
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    let body: Value = serde_json::from_slice(&bytes(response).await).unwrap();
    assert_eq!(body["error"]["code"], "guardrail_unavailable");
    assert!(
        tokio::time::timeout(Duration::from_millis(300), mock.next())
            .await
            .is_err()
    );
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "error_closed");
    // Fail open keeps the original body and reaches the upstream.
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, _cp, mut mock)) = start(
        dir.path(),
        vec![misbehave(
            "changer",
            "rewrite_model",
            GuardrailMode::Enforce,
            GuardrailOnError::FailOpen,
        )],
        &[],
        &["changer"],
        0,
    )
    .await
    else {
        return;
    };
    assert_eq!(gateway.post(clean_body()).await.status(), 200);
    let recorded = mock.next().await;
    same_payload(&recorded.body, clean_body());
}

#[tokio::test]
async fn one_guardrail_on_both_lists_runs_once() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, _mock)) = start(
        dir.path(),
        vec![pii(
            "redact",
            "redact",
            GuardrailMode::Enforce,
            GuardrailOnError::FailClosed,
        )],
        &["redact"],
        &["redact"],
        0,
    )
    .await
    else {
        return;
    };
    assert_eq!(gateway.post(body_with_email()).await.status(), 200);
    let event = cp.event().await;
    assert_eq!(event.guardrail_action, "rewritten");
    let metrics = gateway.metrics().await;
    assert_eq!(
        metrics.sum(
            "lumewarp_guardrail_decisions_total",
            &[("guardrail", "redact"), ("action", "rewritten")]
        ),
        1.0,
        "the key and name lists deduplicate by id"
    );
}

#[tokio::test]
async fn a_request_without_guardrails_is_unaffected() {
    let dir = tempfile::tempdir().unwrap();
    let Some((gateway, mut cp, mut mock)) = start(dir.path(), vec![], &[], &[], 0).await else {
        return;
    };
    assert_eq!(gateway.post(clean_body()).await.status(), 200);
    let recorded = mock.next().await;
    same_payload(&recorded.body, clean_body());
    let event = cp.event().await;
    assert!(event.guardrail_action.is_empty());
    assert!(event.guardrail_name.is_empty());
    let metrics = gateway.metrics().await;
    assert_eq!(metrics.sum("lumewarp_guardrail_decisions_total", &[]), 0.0);
}
