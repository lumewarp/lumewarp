//! Type-specific synthetic probes; audio is generated once, not stored as an asset.
//!
//! Also runs a one-off `ProbeRequest` from the control plane (gateway-side Test
//! now and model-list fetch): the control plane cannot run WASM auth plugins,
//! and only the upstream's zone can reach it, so a connected gateway probes its
//! current snapshot and answers with `ProbeResult`. Never on the request path.
//! Only a successful `list_models` probe includes the upstream response body.
use std::{
    sync::OnceLock,
    time::{Duration, Instant},
};

use bytes::Bytes;
use http_body_util::{BodyExt, Limited};
use hyper::{
    header::{HeaderValue, AUTHORIZATION, CONTENT_TYPE},
    HeaderMap, Method, Request, Uri,
};
use lumewarp_proto::config::v1::{Model, ModelType, ProbeRequest, ProbeResult, Snapshot};

use crate::{
    request_body::RequestBody,
    runtime::Runtime,
    targets::{self, open_secret},
    upstream_auth::{self, LlmAuth},
};

pub const AUDIO_CONTENT_TYPE: &str = "multipart/form-data; boundary=lumewarp-probe";
pub fn endpoint(kind: i32) -> usize {
    crate::endpoint::ENDPOINTS
        .iter()
        .position(|e| e.model_type as i32 == kind && e.probe)
        .expect("validated type")
}
pub fn wav() -> &'static [u8] {
    static WAV: OnceLock<Vec<u8>> = OnceLock::new();
    WAV.get_or_init(|| {
        let mut bytes = Vec::with_capacity(32044);
        bytes.extend_from_slice(b"RIFF");
        bytes.extend_from_slice(&32036u32.to_le_bytes());
        bytes.extend_from_slice(b"WAVEfmt ");
        bytes.extend_from_slice(&16u32.to_le_bytes());
        bytes.extend_from_slice(&1u16.to_le_bytes());
        bytes.extend_from_slice(&1u16.to_le_bytes());
        bytes.extend_from_slice(&16000u32.to_le_bytes());
        bytes.extend_from_slice(&32000u32.to_le_bytes());
        bytes.extend_from_slice(&2u16.to_le_bytes());
        bytes.extend_from_slice(&16u16.to_le_bytes());
        bytes.extend_from_slice(b"data");
        bytes.extend_from_slice(&32000u32.to_le_bytes());
        bytes.resize(32044, 0);
        bytes
    })
}
/// Upper bound of one probe requested over the config stream, plugin call
/// included; the control plane waits slightly longer, so this answer wins.
pub const PROBE_DEADLINE: std::time::Duration = std::time::Duration::from_secs(15);

/// Largest `/models` response body a `list_models` probe carries; exactly this
/// many bytes is accepted.
const MAX_MODELS_BODY_BYTES: usize = 4 * 1024 * 1024;

/// The answer for a probe that did not finish within [`PROBE_DEADLINE`].
pub fn timed_out(request: &ProbeRequest) -> ProbeResult {
    ProbeResult {
        request_id: request.request_id.clone(),
        ok: false,
        status: 0,
        latency_ms: u32::try_from(PROBE_DEADLINE.as_millis()).unwrap_or(u32::MAX),
        error_class: "timeout".to_owned(),
        models_body: Vec::new(),
    }
}

/// Runs one control-plane probe against the gateway's current snapshot.
///
/// `upstream` is an `Upstream.name`; `model` is a `Model.name` on it. An empty
/// model probes the upstream itself like its health check: `GET` on the
/// configured health check URL, or `<base_url>/models`. With `list_models` it is
/// always `<base_url>/models`, and a 2xx answer also returns that raw body (at
/// most [`MAX_MODELS_BODY_BYTES`]); no other probe returns a body.
/// Unknown names are `ok=false` with `not_found` / `not_found_model`; every
/// failure is a fixed class, never upstream text.
pub async fn run_probe(
    snapshot: &Snapshot,
    runtime: &Runtime,
    request: &ProbeRequest,
) -> ProbeResult {
    let result = |ok: bool, status: u32, latency_ms: u64, error_class: &str| ProbeResult {
        request_id: request.request_id.clone(),
        ok,
        status,
        latency_ms: u32::try_from(latency_ms).unwrap_or(u32::MAX),
        error_class: error_class.to_owned(),
        models_body: Vec::new(),
    };
    let Some(upstream) = snapshot
        .upstreams
        .iter()
        .find(|u| u.name == request.upstream)
    else {
        return result(false, 0, 0, "not_found");
    };
    let Some(base) = crate::router::plain_http_uri(&upstream.base_url) else {
        return result(false, 0, 0, "config");
    };

    let (uri, method, body, content_type) = if request.model.is_empty() {
        // Like the active health check, except that a model list is only ever
        // at /models.
        let health_url = upstream
            .health_check
            .as_ref()
            .map_or("", |check| check.url.as_str());
        let uri = if request.list_models || health_url.is_empty() {
            url_endpoint(&base, "/models")
        } else {
            let Some(uri) = crate::router::plain_http_uri(health_url) else {
                return result(false, 0, 0, "config");
            };
            uri
        };
        (uri, Method::GET, Bytes::new(), None)
    } else {
        let Some(model) = snapshot.models.iter().find(|m| m.name == request.model) else {
            return result(false, 0, 0, "not_found_model");
        };
        if model.upstream != upstream.name {
            return result(false, 0, 0, "not_found_model");
        }
        let spec = &crate::endpoint::ENDPOINTS[endpoint(model.r#type)];
        let content_type = if model.r#type == ModelType::Transcription as i32 {
            Some(AUDIO_CONTENT_TYPE)
        } else {
            Some("application/json")
        };
        let uri = if spec.root {
            crate::router::root_uri(&base, spec.upstream_suffix).expect("validated base URL")
        } else {
            url_endpoint(&base, spec.upstream_suffix)
        };
        (uri, Method::POST, body(model), content_type)
    };

    let mut headers = HeaderMap::new();
    if let Some(content_type) = content_type {
        headers.insert(CONTENT_TYPE, HeaderValue::from_static(content_type));
    }
    let authorization = match upstream_authorization(upstream) {
        Ok(value) => value,
        Err(()) => return result(false, 0, 0, "config"),
    };
    let auth = match targets::compile_llm_auth(
        upstream.auth.as_ref(),
        &format!("upstream {:?}", upstream.name),
    ) {
        Ok(Some(plugin)) => Some(LlmAuth::new(
            &upstream.name,
            base.clone(),
            plugin,
            &runtime.metrics,
        )),
        Ok(None) => None,
        Err(_) => return result(false, 0, 0, "config"),
    };
    if let Some(auth) = &auth {
        if upstream_auth::authorize_llm(auth, &uri, &method, &body, &mut headers)
            .await
            .is_err()
        {
            return result(false, 0, 0, "auth");
        }
    } else if let Some(value) = authorization.filter(|_| crate::router::same_origin(&uri, &base)) {
        // The upstream's bearer token goes only to its own origin.
        headers.insert(AUTHORIZATION, value);
    }

    let mut outbound = Request::new(RequestBody::from(body));
    *outbound.uri_mut() = uri;
    *outbound.method_mut() = method;
    *outbound.headers_mut() = headers;
    let timeout_ms = if upstream.timeout_ms == 0 {
        lumewarp_config::default_timeout_ms()
    } else {
        upstream.timeout_ms
    };
    let timeout = Duration::from_millis(timeout_ms.into());
    let started = Instant::now();
    let response = match tokio::time::timeout(timeout, runtime.client.request(outbound)).await {
        Ok(Ok(response)) => response,
        Ok(Err(error)) => {
            let class = if error.is_connect() {
                "connect"
            } else {
                "protocol"
            };
            return result(false, 0, started.elapsed().as_millis() as u64, class);
        }
        Err(_) => return result(false, 0, started.elapsed().as_millis() as u64, "timeout"),
    };
    let status = response.status();
    let code = u32::from(status.as_u16());
    // Time to response headers; a body failure below reports time to failure.
    let header_ms = started.elapsed().as_millis() as u64;
    if !status.is_success() {
        // A non-2xx body is dropped unread.
        drop(response.into_body());
        return result(false, code, header_ms, "upstream_status");
    }
    if !(request.list_models && request.model.is_empty()) {
        // Every other probe drops the body unread.
        drop(response.into_body());
        return result(true, code, header_ms, "");
    }
    // The only probe that carries an upstream response body. The limit is
    // enforced while streaming, not from `content-length`, and the body read
    // shares the upstream timeout with the header wait. Redirects are not
    // followed, the body is never parsed or logged here, and a failure returns
    // no partial body.
    let remaining = timeout.saturating_sub(started.elapsed());
    match tokio::time::timeout(
        remaining,
        Limited::new(response.into_body(), MAX_MODELS_BODY_BYTES).collect(),
    )
    .await
    {
        Ok(Ok(body)) => ProbeResult {
            request_id: request.request_id.clone(),
            ok: true,
            status: code,
            latency_ms: u32::try_from(header_ms).unwrap_or(u32::MAX),
            error_class: String::new(),
            models_body: body.to_bytes().to_vec(),
        },
        Ok(Err(_error)) => result(
            false,
            code,
            started.elapsed().as_millis() as u64,
            "protocol",
        ),
        Err(_) => result(false, code, started.elapsed().as_millis() as u64, "timeout"),
    }
}

fn url_endpoint(base: &Uri, suffix: &str) -> Uri {
    let mut parts = base.clone().into_parts();
    parts.path_and_query = Some(
        format!("{}{suffix}", base.path().trim_end_matches('/'))
            .parse()
            .expect("validated base URL"),
    );
    Uri::from_parts(parts).expect("validated base URL")
}

/// The static bearer an upstream without a WASM plugin sends, opened at probe
/// time only. Errors are a configuration problem; the secret never leaves here.
fn upstream_authorization(
    upstream: &lumewarp_proto::config::v1::Upstream,
) -> Result<Option<HeaderValue>, ()> {
    let token = if !upstream.api_key_ciphertext.is_empty() {
        open_secret(
            crate::sealed::env_secret().as_deref(),
            &upstream.api_key_ciphertext,
        )
        .map_err(|_| ())?
    } else if !upstream.api_key_ref.is_empty() {
        std::env::var(&upstream.api_key_ref).map_err(|_| ())?
    } else {
        return Ok(None);
    };
    let mut value = HeaderValue::from_str(&format!("Bearer {token}")).map_err(|_| ())?;
    value.set_sensitive(true);
    Ok(Some(value))
}

pub fn body(model: &Model) -> Bytes {
    if model.r#type == ModelType::Transcription as i32 {
        let mut bytes = format!("--lumewarp-probe\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{}\r\n--lumewarp-probe\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\njson\r\n--lumewarp-probe\r\nContent-Disposition: form-data; name=\"file\"; filename=\"probe.wav\"\r\nContent-Type: audio/wav\r\n\r\n", model.upstream_model).into_bytes();
        bytes.extend_from_slice(wav());
        bytes.extend_from_slice(b"\r\n--lumewarp-probe--\r\n");
        return Bytes::from(bytes);
    }
    let value = match ModelType::try_from(model.r#type).expect("validated type") {
        ModelType::Llm => {
            serde_json::json!({"model":model.upstream_model,"messages":[{"role":"user","content":"1 + 1 = ?"}],"max_tokens":if model.max_output_tokens == 0 {16} else {model.max_output_tokens.min(16)},"stream":false})
        }
        ModelType::Embedding => serde_json::json!({"model":model.upstream_model,"input":"ping"}),
        ModelType::Decision => {
            serde_json::json!({"model":model.upstream_model,"input":"ping","questions":[{"type":"predicate","name":"ok","instructions":"Is the input a word?"}]})
        }
        ModelType::Passthrough => {
            serde_json::json!({"model":model.upstream_model,"prompt":"ping"})
        }
        ModelType::Transcription | ModelType::Unspecified => {
            unreachable!("transcription is multipart and unspecified is invalid")
        }
    };
    Bytes::from(serde_json::to_vec(&value).expect("JSON"))
}
#[cfg(test)]
mod tests {
    use super::*;
    use lumewarp_proto::config::v1::Upstream;
    use std::net::SocketAddr;

    #[test]
    fn generated_wav_header() {
        assert_eq!(wav().len(), 32044);
        assert_eq!(&wav()[..44], b"RIFF\x24\x7d\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x80\x3e\0\0\0\x7d\0\0\x02\0\x10\0data\0\x7d\0\0");
        assert!(wav()[44..].iter().all(|&b| b == 0));
    }

    #[tokio::test]
    async fn passthrough_probe_posts_ping_to_tokenize() {
        use http_body_util::{BodyExt, Full};
        use hyper::{body::Incoming, service::service_fn, Response};
        use hyper_util::rt::TokioIo;
        use std::convert::Infallible;
        use tokio::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let (tx, mut rx) = tokio::sync::mpsc::channel(1);
        let server = tokio::spawn(async move {
            let (socket, _) = listener.accept().await.unwrap();
            hyper::server::conn::http1::Builder::new()
                .serve_connection(
                    TokioIo::new(socket),
                    service_fn(move |request: Request<Incoming>| {
                        let tx = tx.clone();
                        async move {
                            let path = request.uri().path().to_owned();
                            let body = request.into_body().collect().await.unwrap().to_bytes();
                            tx.send((path, body)).await.unwrap();
                            Ok::<_, Infallible>(Response::new(Full::new(Bytes::from_static(b"{}"))))
                        }
                    }),
                )
                .await
                .unwrap();
        });

        let mut upstream = crate::snapshot::tests::upstream("u");
        upstream.base_url = format!("http://{addr}/v1");
        let mut model = crate::snapshot::tests::model("m", "u");
        model.r#type = ModelType::Passthrough as i32;
        let snapshot = Snapshot {
            upstreams: vec![upstream],
            models: vec![model],
            ..Default::default()
        };
        let result = run_probe(
            &snapshot,
            &Runtime::new(),
            &ProbeRequest {
                request_id: "p1".into(),
                upstream: "u".into(),
                model: "m".into(),
                list_models: false,
            },
        )
        .await;
        assert!(result.ok, "{result:?}");
        let (path, body) = rx.recv().await.unwrap();
        assert_eq!(path, "/tokenize");
        let body: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(
            body,
            serde_json::json!({"model": "actual", "prompt": "ping"})
        );
        server.abort();
    }

    /// One canned reply of the local test upstream: wire bytes written at once,
    /// or only their head with the connection held open for a stalled body.
    enum Reply {
        Raw(Vec<u8>),
        Stall(Vec<u8>),
    }

    fn reply(status: &str, headers: &str, body: &[u8]) -> Reply {
        let mut out = format!(
            "HTTP/1.1 {status}\r\ncontent-length: {}\r\n{headers}connection: close\r\n\r\n",
            body.len()
        )
        .into_bytes();
        out.extend_from_slice(body);
        Reply::Raw(out)
    }

    fn chunked_reply(chunks: &[&[u8]]) -> Reply {
        let mut out =
            b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\nconnection: close\r\n\r\n".to_vec();
        for chunk in chunks {
            out.extend_from_slice(format!("{:x}\r\n", chunk.len()).as_bytes());
            out.extend_from_slice(chunk);
            out.extend_from_slice(b"\r\n");
        }
        out.extend_from_slice(b"0\r\n\r\n");
        Reply::Raw(out)
    }

    /// A local upstream on a plain thread: every accepted connection reads one
    /// request (head and declared body) and gets the next reply. Returns the
    /// address and the text of each request the upstream received.
    fn serve(replies: Vec<Reply>) -> (SocketAddr, tokio::sync::mpsc::UnboundedReceiver<String>) {
        use std::io::Write;

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let (tx, rx) = tokio::sync::mpsc::unbounded_channel();
        std::thread::spawn(move || {
            for reply in replies {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let Some(request) = read_request(&mut stream) else {
                    return;
                };
                let _ = tx.send(request);
                match reply {
                    Reply::Raw(bytes) => {
                        let _ = stream.write_all(&bytes);
                    }
                    Reply::Stall(bytes) => {
                        let _ = stream.write_all(&bytes);
                        let _ = stream.flush();
                        std::thread::sleep(Duration::from_secs(5));
                    }
                }
            }
        });
        (addr, rx)
    }

    fn read_request(stream: &mut std::net::TcpStream) -> Option<String> {
        use std::io::Read;

        let mut raw = Vec::new();
        let mut buffer = [0u8; 4096];
        while !raw.windows(4).any(|w| w == b"\r\n\r\n") {
            match stream.read(&mut buffer) {
                Ok(0) | Err(_) => return None,
                Ok(read) => raw.extend_from_slice(&buffer[..read]),
            }
        }
        let head_end = raw.windows(4).position(|w| w == b"\r\n\r\n")? + 4;
        let length = String::from_utf8_lossy(&raw[..head_end])
            .lines()
            .find_map(|line| {
                let (name, value) = line.split_once(':')?;
                name.eq_ignore_ascii_case("content-length")
                    .then(|| value.trim().parse::<usize>().ok())
                    .flatten()
            })
            .unwrap_or(0);
        while raw.len() < head_end + length {
            match stream.read(&mut buffer) {
                Ok(0) | Err(_) => break,
                Ok(read) => raw.extend_from_slice(&buffer[..read]),
            }
        }
        Some(String::from_utf8_lossy(&raw).into_owned())
    }

    fn snapshot_to(addr: SocketAddr, configure: impl FnOnce(&mut Upstream)) -> Snapshot {
        let mut upstream = crate::snapshot::tests::upstream("u");
        upstream.base_url = format!("http://{addr}/v1");
        configure(&mut upstream);
        Snapshot {
            upstreams: vec![upstream],
            models: vec![crate::snapshot::tests::model("m", "u")],
            ..Default::default()
        }
    }

    fn list_models_request() -> ProbeRequest {
        ProbeRequest {
            request_id: "list".into(),
            upstream: "u".into(),
            model: String::new(),
            list_models: true,
        }
    }

    #[tokio::test]
    async fn list_models_returns_the_exact_body_without_a_credential() {
        let body = b"{\"object\":\"list\",\"data\":[{\"id\":\"actual\"}]}\n";
        let (addr, mut seen) = serve(vec![reply(
            "200 OK",
            "content-type: application/json\r\n",
            body,
        )]);
        let snapshot = snapshot_to(addr, |_| {});
        let result = run_probe(&snapshot, &Runtime::new(), &list_models_request()).await;
        assert!(result.ok, "{result:?}");
        assert_eq!(result.status, 200);
        assert_eq!(result.error_class, "");
        assert_eq!(result.models_body, body);
        let request = tokio::time::timeout(Duration::from_secs(5), seen.recv())
            .await
            .unwrap()
            .expect("upstream saw the probe");
        assert!(
            request.starts_with("GET /v1/models HTTP/1.1\r\n"),
            "{request:?}"
        );
        assert!(
            !request.to_ascii_lowercase().contains("authorization:"),
            "{request:?}"
        );
    }

    #[tokio::test]
    async fn list_models_sends_the_api_key_ref_as_a_bearer() {
        const ENV: &str = "LUMEWARP_TEST_PROBE_MODELS_API_KEY_7F3C";
        std::env::set_var(ENV, "sk-probe-models");
        let (addr, mut seen) = serve(vec![reply("200 OK", "", b"{}")]);
        let snapshot = snapshot_to(addr, |upstream| upstream.api_key_ref = ENV.into());
        let result = run_probe(&snapshot, &Runtime::new(), &list_models_request()).await;
        std::env::remove_var(ENV);
        assert!(result.ok, "{result:?}");
        assert_eq!(result.models_body, b"{}");
        let request = tokio::time::timeout(Duration::from_secs(5), seen.recv())
            .await
            .unwrap()
            .expect("upstream saw the probe");
        assert!(
            request
                .to_ascii_lowercase()
                .contains("authorization: bearer sk-probe-models"),
            "{request:?}"
        );
    }

    #[tokio::test]
    async fn list_models_accepts_a_body_of_exactly_four_mebibytes() {
        let body = vec![b' '; MAX_MODELS_BODY_BYTES];
        let (addr, _seen) = serve(vec![Reply::Raw({
            let mut out = format!(
                "HTTP/1.1 200 OK\r\ncontent-length: {MAX_MODELS_BODY_BYTES}\r\nconnection: close\r\n\r\n"
            )
            .into_bytes();
            out.extend_from_slice(&body);
            out
        })]);
        let snapshot = snapshot_to(addr, |_| {});
        let result = run_probe(&snapshot, &Runtime::new(), &list_models_request()).await;
        assert!(result.ok, "{result:?}");
        assert_eq!(result.status, 200);
        assert_eq!(result.error_class, "");
        assert_eq!(result.models_body.len(), MAX_MODELS_BODY_BYTES);
    }

    #[tokio::test]
    async fn list_models_over_four_mebibytes_is_protocol_without_a_body() {
        let megabyte = vec![b'x'; 1024 * 1024];
        let mut chunks: Vec<&[u8]> = vec![megabyte.as_slice(); 4];
        chunks.push(b"y");
        let (addr, _seen) = serve(vec![chunked_reply(&chunks)]);
        let snapshot = snapshot_to(addr, |_| {});
        let result = run_probe(&snapshot, &Runtime::new(), &list_models_request()).await;
        assert!(!result.ok, "{result:?}");
        assert_eq!(result.status, 200, "the received status stays");
        assert_eq!(result.error_class, "protocol");
        assert!(result.models_body.is_empty());
    }

    #[tokio::test]
    async fn list_models_non_2xx_is_upstream_status_without_a_body() {
        let (addr, _seen) = serve(vec![reply(
            "503 Service Unavailable",
            "",
            b"{\"error\":\"busy\"}",
        )]);
        let snapshot = snapshot_to(addr, |_| {});
        let result = run_probe(&snapshot, &Runtime::new(), &list_models_request()).await;
        assert!(!result.ok, "{result:?}");
        assert_eq!(result.status, 503);
        assert_eq!(result.error_class, "upstream_status");
        assert!(result.models_body.is_empty());
    }

    #[tokio::test]
    async fn a_probe_without_list_models_returns_no_body() {
        let (addr, mut seen) = serve(vec![reply("200 OK", "", b"{\"data\":[]}")]);
        let snapshot = snapshot_to(addr, |_| {});
        let request = ProbeRequest {
            request_id: "health".into(),
            upstream: "u".into(),
            model: String::new(),
            list_models: false,
        };
        let result = run_probe(&snapshot, &Runtime::new(), &request).await;
        assert!(result.ok, "{result:?}");
        assert_eq!(result.status, 200);
        assert_eq!(result.error_class, "");
        assert!(result.models_body.is_empty());
        let request = tokio::time::timeout(Duration::from_secs(5), seen.recv())
            .await
            .unwrap()
            .expect("upstream saw the probe");
        assert!(request.starts_with("GET /v1/models "), "{request:?}");
    }

    #[tokio::test]
    async fn an_upstream_probe_uses_the_health_url_and_keeps_the_key_on_its_origin() {
        const ENV: &str = "LUMEWARP_TEST_PROBE_HEALTH_URL_API_KEY_2B9D";
        std::env::set_var(ENV, "sk-probe-health");
        let (addr, mut seen) = serve(vec![reply("200 OK", "", b"ok"), reply("200 OK", "", b"{}")]);
        let (other, mut other_seen) = serve(vec![reply("200 OK", "", b"ok")]);
        let with_health_url = |url: String| {
            snapshot_to(addr, |upstream| {
                upstream.api_key_ref = ENV.into();
                upstream.health_check = Some(lumewarp_proto::config::v1::HealthCheck {
                    url,
                    interval_ms: 1000,
                    timeout_ms: 100,
                    ..Default::default()
                });
            })
        };
        let health = ProbeRequest {
            list_models: false,
            ..list_models_request()
        };
        let runtime = Runtime::new();

        let same_origin = with_health_url(format!("http://{addr}/health"));
        assert!(run_probe(&same_origin, &runtime, &health).await.ok);
        let request = seen.recv().await.unwrap().to_ascii_lowercase();
        assert!(request.starts_with("get /health "), "{request:?}");
        assert!(request.contains("authorization: bearer sk-probe-health"));

        // A model list never comes from the health URL.
        let list = run_probe(&same_origin, &runtime, &list_models_request()).await;
        assert_eq!(list.models_body, b"{}");
        let request = seen.recv().await.unwrap();
        assert!(request.starts_with("GET /v1/models "), "{request:?}");

        let cross_origin = with_health_url(format!("http://{other}/health"));
        assert!(run_probe(&cross_origin, &runtime, &health).await.ok);
        std::env::remove_var(ENV);
        let request = other_seen.recv().await.unwrap().to_ascii_lowercase();
        assert!(request.starts_with("get /health "), "{request:?}");
        assert!(!request.contains("authorization:"), "{request:?}");
    }

    #[tokio::test]
    async fn list_models_is_ignored_for_a_model_probe() {
        let (addr, mut seen) = serve(vec![reply("200 OK", "", b"{\"ok\":true}")]);
        let snapshot = snapshot_to(addr, |_| {});
        let request = ProbeRequest {
            request_id: "model".into(),
            upstream: "u".into(),
            model: "m".into(),
            list_models: true,
        };
        let result = run_probe(&snapshot, &Runtime::new(), &request).await;
        assert!(result.ok, "{result:?}");
        assert_eq!(result.status, 200);
        assert!(result.models_body.is_empty());
        let request = tokio::time::timeout(Duration::from_secs(5), seen.recv())
            .await
            .unwrap()
            .expect("upstream saw the probe");
        assert!(
            request.starts_with("POST /v1/chat/completions "),
            "{request:?}"
        );
    }

    #[tokio::test]
    async fn a_broken_models_body_is_protocol_without_a_body() {
        let mut out =
            b"HTTP/1.1 200 OK\r\ncontent-length: 100\r\nconnection: close\r\n\r\n".to_vec();
        out.extend_from_slice(b"partial");
        let (addr, _seen) = serve(vec![Reply::Raw(out)]);
        let snapshot = snapshot_to(addr, |_| {});
        let result = run_probe(&snapshot, &Runtime::new(), &list_models_request()).await;
        assert!(!result.ok, "{result:?}");
        assert_eq!(result.status, 200);
        assert_eq!(result.error_class, "protocol");
        assert!(result.models_body.is_empty());
    }

    #[tokio::test]
    async fn a_stalled_models_body_times_out_without_a_body() {
        let head = b"HTTP/1.1 200 OK\r\ncontent-length: 100\r\nconnection: close\r\n\r\n".to_vec();
        let (addr, _seen) = serve(vec![Reply::Stall(head)]);
        let snapshot = snapshot_to(addr, |upstream| upstream.timeout_ms = 150);
        let result = tokio::time::timeout(
            Duration::from_secs(5),
            run_probe(&snapshot, &Runtime::new(), &list_models_request()),
        )
        .await
        .expect("the probe hung on a stalled body");
        assert!(!result.ok, "{result:?}");
        assert_eq!(result.status, 200);
        assert_eq!(result.error_class, "timeout");
        assert!(result.models_body.is_empty());
    }
}
