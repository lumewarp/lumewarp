//! LLM stream idle timeout end to end: the upstream sends one frame then stalls.
//!
//! The client body must end, the model's in-flight guard must be released
//! afterwards, a stream that keeps sending faster than the deadline must not be
//! cut, and `0` disables the deadline. The MCP relay and A2A pump have unit
//! tests next to their bodies, where both paths are deterministic.

mod common;

use std::time::{Duration, Instant};

use bytes::Bytes;
use common::{bounded, Behavior, Gateway, Mock};
use http_body_util::BodyExt;
use hyper::{body::Incoming, Response};
use sha2::{Digest, Sha256};

const KEY: &str = "idle-timeout-secret";
const TIMEOUT_MS: u64 = 200;

fn key_hash() -> String {
    hex::encode(Sha256::digest(KEY.as_bytes()))
}

fn llm_yaml(upstream: std::net::SocketAddr) -> String {
    format!(
        "upstreams:\n  - {{name: u, kind: openai_compatible, base_url: 'http://{upstream}/prefix/v1', api_key_env: LUMEWARP_IDLE_UPSTREAM_KEY, timeout_ms: 5000}}\nmodels:\n  - {{type: llm, name: d, upstream: u, upstream_model: actual}}\nrouters:\n  - {{name: public, members: [{{model: d}}], strategy: least_in_flight}}\nkeys:\n  - key_id: k\n    key_sha256: '{}'\n    allow_all_models: true\n",
        key_hash()
    )
}

async fn llm_gateway(upstream: std::net::SocketAddr, timeout_ms: u64) -> Gateway {
    let timeout = timeout_ms.to_string();
    Gateway::start_from_yaml(
        llm_yaml(upstream),
        &[
            ("LUMEWARP_IDLE_UPSTREAM_KEY", "upstream-secret"),
            ("LUMEWARP_STREAM_IDLE_TIMEOUT_MS", timeout.as_str()),
        ],
    )
    .await
}

async fn chat(gateway: &Gateway, stream: bool) -> Response<Incoming> {
    gateway
        .request(
            "POST",
            "/v1/chat/completions",
            format!(r#"{{"model":"public","stream":{stream}}}"#),
            &[
                ("content-type", "application/json"),
                ("authorization", "Bearer idle-timeout-secret"),
            ],
        )
        .await
}

#[tokio::test]
async fn llm_stream_ends_on_idle_and_releases_the_guard() {
    let mut mock = Mock::start(Behavior::ControlledStream).await;
    let gateway = llm_gateway(mock.addr, TIMEOUT_MS).await;

    let response = chat(&gateway, true).await;
    assert_eq!(response.status(), 200);
    let mut body = response.into_body();
    assert_eq!(
        body.frame().await.unwrap().unwrap().into_data().unwrap(),
        Bytes::from_static(common::FIRST)
    );

    let started = Instant::now();
    let _error = bounded(body.frame()).await.unwrap().unwrap_err();
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "idle deadline did not fire promptly"
    );
    drop(body);

    // The timed-out request released the model's in-flight guard.
    assert_eq!(
        gateway
            .metrics()
            .await
            .value("lumewarp_in_flight_requests", &[("model", "d")]),
        0.0
    );
    let second = chat(&gateway, true).await;
    assert_eq!(second.status(), 200, "second request was not admitted");
    drop(second);
    drop(mock.next().await);
}

#[tokio::test]
async fn a_progressing_stream_is_not_cut() {
    let mut mock = Mock::start(Behavior::ControlledStream).await;
    let gateway = llm_gateway(mock.addr, TIMEOUT_MS).await;

    let response = chat(&gateway, true).await;
    assert_eq!(response.status(), 200);
    let mut body = response.into_body();
    assert_eq!(
        body.frame().await.unwrap().unwrap().into_data().unwrap(),
        Bytes::from_static(common::FIRST)
    );
    let control = mock.next().await.stream.unwrap();
    tokio::time::sleep(Duration::from_millis(50)).await;
    control
        .frames
        .send(Bytes::from_static(common::LAST))
        .await
        .unwrap();
    drop(control.frames);

    let rest = bounded(body.collect()).await.unwrap().to_bytes();
    assert_eq!(rest, common::LAST);
}

#[tokio::test]
async fn zero_disables_the_deadline() {
    let mut mock = Mock::start(Behavior::ControlledStream).await;
    let gateway = llm_gateway(mock.addr, 0).await;

    let response = chat(&gateway, true).await;
    assert_eq!(response.status(), 200);
    let mut body = response.into_body();
    body.frame().await.unwrap().unwrap();
    let control = mock.next().await.stream.unwrap();
    tokio::time::sleep(Duration::from_millis(400)).await;
    control
        .frames
        .send(Bytes::from_static(common::LAST))
        .await
        .unwrap();
    drop(control.frames);
    assert_eq!(
        bounded(body.collect()).await.unwrap().to_bytes(),
        common::LAST
    );
}
