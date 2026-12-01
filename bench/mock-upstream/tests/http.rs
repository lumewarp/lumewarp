use clap::Parser;
use futures_util::StreamExt;
use mock_upstream::{bind, serve, App, Options};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

struct Server {
    url: String,
    task: tokio::task::JoinHandle<std::io::Result<()>>,
}
impl Drop for Server {
    fn drop(&mut self) {
        self.task.abort();
    }
}
async fn server(extra: &[&str]) -> Server {
    let mut args = vec!["mock", "--stream-chunks", "2"];
    if !extra.contains(&"--latency-ms") {
        args.extend_from_slice(&["--latency-ms", "0"]);
    }
    args.extend_from_slice(extra);
    let app = App::new(Options::parse_from(args));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    Server {
        url: format!("http://{}", listener.local_addr().unwrap()),
        task: tokio::spawn(serve(listener, app)),
    }
}

#[tokio::test]
async fn non_stream_chat_shape() {
    let server = server(&[]).await;
    let response = reqwest::Client::new()
        .post(format!("{}/v1/chat/completions", server.url))
        .json(&json!({"model":"other-model","messages":[]}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    let body: Value = response.json().await.unwrap();
    assert_eq!(body["object"], "chat.completion");
    assert_eq!(body["model"], "other-model");
    assert_eq!(body["choices"][0]["message"]["role"], "assistant");
    assert_eq!(body["choices"][0]["finish_reason"], "stop");
    assert!(body["usage"]["total_tokens"].as_u64().unwrap() > 0);
}

#[tokio::test]
async fn request_faults_periodic_failures_and_admin_recovery() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let endpoint = format!("{}/v1/chat/completions", server.url);
    let response = client
        .post(&endpoint)
        .header("x-mock-fail", "429")
        .header("x-mock-retry-after", "12")
        .json(&json!({"model":"mock"}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 429);
    assert_eq!(response.headers()["retry-after"], "12");
    assert!(client
        .post(&endpoint)
        .header("x-mock-fail", "reset")
        .json(&json!({}))
        .send()
        .await
        .is_err());
    assert!(client
        .post(&endpoint)
        .header("x-mock-fail", "timeout")
        .timeout(Duration::from_millis(30))
        .json(&json!({}))
        .send()
        .await
        .unwrap_err()
        .is_timeout());
    for (status, expected) in [(503, 503), (0, 200)] {
        assert_eq!(
            client
                .post(format!("{}/fault?status={status}", server.url))
                .send()
                .await
                .unwrap()
                .status(),
            200
        );
        assert_eq!(
            client
                .get(format!("{}/health", server.url))
                .send()
                .await
                .unwrap()
                .status(),
            expected
        );
    }
    let server = self::server(&["--fail-every", "2", "--fail-status", "502"]).await;
    for expected in [200, 502, 200, 502] {
        assert_eq!(
            client
                .post(format!("{}/v1/chat/completions", server.url))
                .json(&json!({}))
                .send()
                .await
                .unwrap()
                .status(),
            expected
        );
    }
}

async fn events(server: &Server, path: &str, body: Value) -> Vec<String> {
    let response = reqwest::Client::new()
        .post(format!("{}{path}", server.url))
        .json(&body)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    response
        .text()
        .await
        .unwrap()
        .split("\n\n")
        .filter_map(|line| line.strip_prefix("data: ").map(str::to_owned))
        .collect()
}

#[tokio::test]
async fn sse_event_order_done_and_optional_usage() {
    let server = server(&[]).await;
    for path in ["/v1/chat/completions", "/v1/completions"] {
        for include_usage in [false, true] {
            let events = events(&server, path, json!({"model":"mock","stream":true,"stream_options":{"include_usage":include_usage}})).await;
            assert_eq!(events.len(), if include_usage { 5 } else { 4 });
            assert_eq!(events.last().unwrap(), "[DONE]");
            for data in &events[..2] {
                let chunk: Value = serde_json::from_str(data).unwrap();
                assert_eq!(chunk["choices"][0]["finish_reason"], Value::Null);
                let content = if path.contains("chat") {
                    &chunk["choices"][0]["delta"]["content"]
                } else {
                    &chunk["choices"][0]["text"]
                };
                assert_eq!(content, "hello ");
            }
            let finish: Value = serde_json::from_str(&events[2]).unwrap();
            assert_eq!(finish["choices"][0]["finish_reason"], "stop");
            if include_usage {
                let usage: Value = serde_json::from_str(&events[3]).unwrap();
                assert_eq!(usage["choices"], json!([]));
                assert!(usage["usage"]["total_tokens"].is_number());
            }
        }
    }
}

#[tokio::test]
async fn stream_is_delivered_incrementally() {
    let server = server(&["--chunk-interval-ms", "100"]).await;
    let response = reqwest::Client::new()
        .post(format!("{}/v1/chat/completions", server.url))
        .json(&json!({"stream":true}))
        .send()
        .await
        .unwrap();
    let mut stream = response.bytes_stream();
    let first = stream.next().await.unwrap().unwrap();
    assert!(String::from_utf8_lossy(&first).contains("hello "));
    assert!(!String::from_utf8_lossy(&first).contains("[DONE]"));
    let start = Instant::now();
    while stream.next().await.is_some() {}
    assert!(start.elapsed() >= Duration::from_millis(50));
}

#[test]
fn listen_accepts_repeated_and_comma_separated_addresses() {
    let options = Options::parse_from([
        "mock",
        "--listen",
        "127.0.0.1:9000",
        "--listen",
        "127.0.0.1:9001,127.0.0.1:9002",
    ]);
    let addresses: Vec<String> = options.listen.iter().map(ToString::to_string).collect();
    assert_eq!(
        addresses,
        ["127.0.0.1:9000", "127.0.0.1:9001", "127.0.0.1:9002"]
    );
    assert_eq!(
        Options::parse_from(["mock"]).listen,
        ["127.0.0.1:9000".parse().unwrap()]
    );
}

#[tokio::test]
async fn listeners_share_one_app_state() {
    let app = App::new(Options::parse_from(["mock", "--latency-ms", "0"]));
    let first = bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let second = bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let first_url = format!("http://{}", first.local_addr().unwrap());
    let second_url = format!("http://{}", second.local_addr().unwrap());
    let first_task = tokio::spawn(serve(first, app.clone()));
    let second_task = tokio::spawn(serve(second, app));
    let client = reqwest::Client::new();
    for url in [&first_url, &second_url] {
        assert_eq!(
            client
                .get(format!("{url}/health"))
                .send()
                .await
                .unwrap()
                .status(),
            200
        );
    }
    // Fault injection is state on the shared App, so it shows up on both ports.
    assert_eq!(
        client
            .post(format!("{first_url}/fault?status=503"))
            .send()
            .await
            .unwrap()
            .status(),
        200
    );
    assert_eq!(
        client
            .post(format!("{second_url}/v1/chat/completions"))
            .json(&json!({"model":"mock"}))
            .send()
            .await
            .unwrap()
            .status(),
        503
    );
    first_task.abort();
    second_task.abort();
}

#[tokio::test]
async fn stream_duration_outlives_the_chunk_count() {
    let server = server(&["--chunk-interval-ms", "20", "--stream-duration-ms", "300"]).await;
    let start = Instant::now();
    let events = events(
        &server,
        "/v1/chat/completions",
        json!({"model":"mock","stream":true}),
    )
    .await;
    let elapsed = start.elapsed();
    assert!(elapsed >= Duration::from_millis(250), "took {elapsed:?}");
    // Two content events would produce four frames; the deadline produces many.
    assert!(events.len() > 10, "only {} events", events.len());
    assert_eq!(events.last().unwrap(), "[DONE]");
}

#[tokio::test]
async fn headers_first_sends_headers_before_prefill() {
    let server = server(&["--headers-first", "--latency-ms", "200"]).await;
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    for path in ["/v1/chat/completions", "/v1/completions"] {
        let start = Instant::now();
        let mut response = client
            .post(format!("{}{path}", server.url))
            .json(&json!({"model":"mock","stream":true}))
            .send()
            .await
            .unwrap();
        let headers_at = start.elapsed();
        assert_eq!(response.status(), 200);
        assert_eq!(response.headers()["content-type"], "text/event-stream");
        assert!(
            headers_at < Duration::from_millis(50),
            "headers took {headers_at:?}"
        );
        let first = response.chunk().await.unwrap().unwrap();
        let first_at = start.elapsed();
        assert!(
            first_at >= Duration::from_millis(200),
            "first chunk took {first_at:?}"
        );
        assert!(String::from_utf8_lossy(&first).contains("hello "));
        let remaining = response.text().await.unwrap();
        assert!(remaining.contains("data: [DONE]"));
    }
}

#[tokio::test]
async fn headers_first_preserves_non_stream_and_default_stream_latency() {
    for (extra, stream) in [
        (vec!["--headers-first", "--latency-ms", "200"], false),
        (vec!["--latency-ms", "200"], true),
    ] {
        let server = server(&extra).await;
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(2))
            .build()
            .unwrap();
        let start = Instant::now();
        let response = client
            .post(format!("{}/v1/chat/completions", server.url))
            .json(&json!({"model":"mock","stream":stream}))
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
        assert!(start.elapsed() >= Duration::from_millis(200));
        response.bytes().await.unwrap();
    }
}

#[tokio::test]
async fn echo_preserves_unknown_fields_and_raw_json_body() {
    let server = server(&["--echo"]).await;
    let raw = r#"{"model":"mock", "unknown":{"nested":[1,2,3]}, "number":1.2300e+02,"extra_body":{"guided_json":{"type":"object"}}}"#;
    let response = reqwest::Client::new()
        .post(format!("{}/v1/chat/completions", server.url))
        .header("content-type", "application/json")
        .header("x-custom", "preserved")
        .body(raw)
        .send()
        .await
        .unwrap();
    let text = response.text().await.unwrap();
    assert!(text.contains(raw));
    let echo: Value = serde_json::from_str(&text).unwrap();
    assert_eq!(echo["body"], serde_json::from_str::<Value>(raw).unwrap());
    assert_eq!(echo["method"], "POST");
    assert_eq!(echo["path"], "/v1/chat/completions");
    assert_eq!(echo["headers"]["x-custom"], "preserved");
    let body = json!({"model":"mock","stream":true,"unknown":{"a":true}});
    let events = events(&server, "/v1/chat/completions", body.clone()).await;
    let echo: Value = serde_json::from_str(&events[0]).unwrap();
    assert_eq!(echo["body"], body);
    assert_eq!(events.last().unwrap(), "[DONE]");
}

#[tokio::test]
async fn invalid_utf8_in_ignored_field_returns_400_without_stopping_server() {
    for extra in [&["--echo"][..], &[][..]] {
        let server = server(extra).await;
        let client = reqwest::Client::new();
        let response = client
            .post(format!("{}/v1/chat/completions", server.url))
            .header("content-type", "application/json")
            .body(b"{\"model\":\"mock\",\"x\":\"\xff\"}".to_vec())
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 400);
        assert!(response.json::<Value>().await.unwrap()["error"]["message"].is_string());
        let valid = client
            .post(format!("{}/v1/chat/completions", server.url))
            .json(&json!({"model":"mock"}))
            .send()
            .await
            .unwrap();
        assert_eq!(valid.status(), 200);
    }
}

#[tokio::test]
async fn sse_bench_reports_successful_and_attempted_rps() {
    let server = server(&[]).await;
    for (path, expected_errors) in [("/v1/chat/completions", 0), ("/missing/completions", 3)] {
        let url = format!("{}{path}", server.url);
        let output = tokio::task::spawn_blocking(move || {
            std::process::Command::new(env!("CARGO_BIN_EXE_sse-bench"))
                .args(["--url", &url, "--concurrency", "2", "--requests", "3"])
                .output()
                .unwrap()
        })
        .await
        .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(report["requests"], 3);
        assert_eq!(report["errors"], expected_errors);
        let rps = report["rps"].as_f64().unwrap();
        let ok_rps = report["ok_rps"].as_f64().unwrap();
        assert!(rps > 0.0);
        if expected_errors == 0 {
            assert_eq!(ok_rps, rps);
        } else {
            assert_eq!(ok_rps, 0.0);
        }
        assert!(report["ttft_ms"]["p99"].is_number());
        assert!(report["total_ms"]["p99"].is_number());
    }
}

#[tokio::test]
async fn embeddings_models_health_errors_and_completions() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    for (input, count) in [(json!("hi"), 1), (json!(["hi", "there"]), 2)] {
        let body: Value = client
            .post(format!("{}/v1/embeddings", server.url))
            .json(&json!({"model":"mock","input":input}))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(body["data"].as_array().unwrap().len(), count);
        assert_eq!(body["data"][0]["embedding"].as_array().unwrap().len(), 16);
    }
    let models: Value = client
        .get(format!("{}/v1/models", server.url))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(models["data"][0]["id"], "mock");
    assert_eq!(
        client
            .get(format!("{}/health", server.url))
            .send()
            .await
            .unwrap()
            .status(),
        200
    );
    let missing = client
        .get(format!("{}/missing", server.url))
        .send()
        .await
        .unwrap();
    assert_eq!(missing.status(), 404);
    assert!(missing.json::<Value>().await.unwrap()["error"]["message"].is_string());
    let invalid = client
        .post(format!("{}/v1/chat/completions", server.url))
        .body("not-json")
        .send()
        .await
        .unwrap();
    assert_eq!(invalid.status(), 400);
    let completion: Value = client
        .post(format!("{}/v1/completions", server.url))
        .json(&json!({"model":"mock","prompt":"hi"}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(completion["object"], "text_completion");
    assert!(completion["choices"][0]["text"].is_string());
}

#[tokio::test]
async fn vllm_metrics_follow_load_control() {
    let server = server(&["--served-model-name", "llama \"x\"", "--waiting", "2"]).await;
    let client = reqwest::Client::new();
    let metrics = || async {
        let response = client
            .get(format!("{}/metrics", server.url))
            .send()
            .await
            .unwrap();
        (response.status().as_u16(), response.text().await.unwrap())
    };
    let (status, text) = metrics().await;
    assert_eq!(status, 200);
    assert!(text
        .contains("vllm:num_requests_waiting{engine=\"0\",model_name=\"llama \\\"x\\\"\"} 2.0\n"));
    assert!(text
        .contains("vllm:kv_cache_usage_perc{engine=\"0\",model_name=\"llama \\\"x\\\"\"} 0.0\n"));
    let load = |query: &'static str| {
        let client = client.clone();
        let url = format!("{}/load?{query}", server.url);
        async move { client.post(url).send().await.unwrap() }
    };
    let response = load("waiting=17&kv=0.75").await;
    assert_eq!(response.status(), 200);
    let body: Value = response.json().await.unwrap();
    assert_eq!(body["waiting"], 17.0);
    assert_eq!(body["scrapes"], 1);
    let (_, text) = metrics().await;
    assert!(
        text.contains("} 17.0\n") && text.contains("} 0.75\n"),
        "{text}"
    );
    for bad in ["kv=2", "waiting=-1", "metrics_status=200", "bogus=1"] {
        assert_eq!(load(bad).await.status(), 400, "{bad}");
    }
    assert_eq!(load("metrics_status=503").await.status(), 200);
    assert_eq!(metrics().await.0, 503);
    // Inference is unaffected by the metrics fault.
    let response = client
        .post(format!("{}/v1/chat/completions", server.url))
        .json(&json!({"model":"mock"}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    load("metrics_status=0").await;
    assert_eq!(metrics().await.0, 200);
}

#[tokio::test]
async fn large_embedding_body_has_model_after_data() {
    const SIZE: usize = 200 * 1024;
    let server = server(&["--large-embedding-bytes", "204800"]).await;
    let client = reqwest::Client::new();
    let post = |model: &'static str| {
        client
            .post(format!("{}/v1/embeddings", server.url))
            .json(&json!({"model": model, "input": "x"}))
            .send()
    };
    let text = post("mock-embedding").await.unwrap().text().await.unwrap();
    assert!(text.len() >= SIZE, "{}", text.len());
    assert!(text.find("\"data\"").unwrap() < text.find("\"model\"").unwrap());
    let body: Value = serde_json::from_str(&text).unwrap();
    assert_eq!(body["model"], "mock-embedding");
    assert_eq!(body["usage"]["prompt_tokens"], 8);
    assert_eq!(body["data"][0]["embedding"].as_array().unwrap().len(), 1536);
    // Any other model keeps the small response.
    let small: Value = post("other").await.unwrap().json().await.unwrap();
    assert_eq!(small["model"], "other");
    assert_eq!(small["data"][0]["embedding"].as_array().unwrap().len(), 16);
}

fn multipart_body(boundary: &str, fields: &[(&str, &str)], file: Option<(&str, &[u8])>) -> Vec<u8> {
    let mut body = Vec::new();
    for (name, value) in fields {
        body.extend_from_slice(
            format!(
                "--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n"
            )
            .as_bytes(),
        );
    }
    if let Some((filename, content)) = file {
        body.extend_from_slice(
            format!(
                "--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\nContent-Type: audio/wav\r\n\r\n"
            )
            .as_bytes(),
        );
        body.extend_from_slice(content);
        body.extend_from_slice(b"\r\n");
    }
    body.extend_from_slice(format!("--{boundary}--\r\n").as_bytes());
    body
}

fn transcription(
    client: &reqwest::Client,
    base: &str,
    path: &str,
    fields: &[(&str, &str)],
    file: Option<(&str, &[u8])>,
) -> reqwest::RequestBuilder {
    const BOUNDARY: &str = "mock-boundary";
    client
        .post(format!("{base}{path}"))
        .header(
            "content-type",
            format!("multipart/form-data; boundary={BOUNDARY}"),
        )
        .body(multipart_body(BOUNDARY, fields, file))
}

fn mock_file() -> Option<(&'static str, &'static [u8])> {
    Some(("probe.wav", &b"RIFFmockWAVE"[..]))
}

#[tokio::test]
async fn responses_non_stream_and_stream_shapes() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let body: Value = client
        .post(format!("{}/v1/responses", server.url))
        .json(&json!({"model":"other-model","input":"hi"}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(body["object"], "response");
    assert_eq!(body["model"], "other-model");
    assert!(body["id"].is_string());
    assert_eq!(body["output"][0]["type"], "message");
    assert_eq!(body["output"][0]["content"][0]["type"], "output_text");
    assert!(body["output"][0]["content"][0]["text"].is_string());
    let input = body["usage"]["input_tokens"].as_u64().unwrap();
    let output = body["usage"]["output_tokens"].as_u64().unwrap();
    assert_eq!(body["usage"]["total_tokens"], input + output);

    for model in ["mock", "other-model"] {
        let events = events(
            &server,
            "/v1/responses",
            json!({"model":model,"input":"hi","stream":true}),
        )
        .await;
        assert_eq!(events.len(), 4);
        let created: Value = serde_json::from_str(&events[0]).unwrap();
        assert_eq!(created["type"], "response.created");
        assert_eq!(created["response"]["model"], model);
        for delta in &events[1..3] {
            let delta: Value = serde_json::from_str(delta).unwrap();
            assert_eq!(delta["type"], "response.output_text.delta");
            assert!(!delta["delta"].as_str().unwrap().is_empty());
        }
        let completed: Value = serde_json::from_str(&events[3]).unwrap();
        assert_eq!(completed["type"], "response.completed");
        assert_eq!(completed["response"]["model"], model);
        let input = completed["response"]["usage"]["input_tokens"]
            .as_u64()
            .unwrap();
        let output = completed["response"]["usage"]["output_tokens"]
            .as_u64()
            .unwrap();
        assert!(input > 0);
        assert_eq!(
            completed["response"]["usage"]["total_tokens"],
            input + output
        );
    }
}

#[tokio::test]
async fn transcription_multipart_usage_formats() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    for path in ["/v1/audio/transcriptions", "/v1/audio/translations"] {
        for model in ["whisper-1", "gpt-4o-transcribe"] {
            let body: Value =
                transcription(&client, &server.url, path, &[("model", model)], mock_file())
                    .send()
                    .await
                    .unwrap()
                    .json()
                    .await
                    .unwrap();
            assert!(body["text"].is_string(), "{path} {model}");
            assert_eq!(body["usage"]["type"], "duration", "{path} {model}");
            assert_eq!(body["usage"]["seconds"], 1.5);
        }
        for model in ["whisper-tokens", "audio-tokens-large"] {
            let body: Value =
                transcription(&client, &server.url, path, &[("model", model)], mock_file())
                    .send()
                    .await
                    .unwrap()
                    .json()
                    .await
                    .unwrap();
            assert_eq!(body["usage"]["type"], "tokens", "{path} {model}");
            let input = body["usage"]["input_tokens"].as_u64().unwrap();
            let output = body["usage"]["output_tokens"].as_u64().unwrap();
            assert_eq!(body["usage"]["total_tokens"], input + output);
        }

        let response = transcription(
            &client,
            &server.url,
            path,
            &[("model", "whisper-1"), ("response_format", "text")],
            mock_file(),
        )
        .send()
        .await
        .unwrap();
        assert_eq!(response.status(), 200);
        assert!(response.headers()["content-type"]
            .to_str()
            .unwrap()
            .starts_with("text/plain"));
        assert_eq!(response.text().await.unwrap(), "Hello from mock.");

        let response = transcription(
            &client,
            &server.url,
            path,
            &[("model", "whisper-1"), ("stream", "TRUE")],
            mock_file(),
        )
        .send()
        .await
        .unwrap();
        assert_eq!(response.status(), 200);
        assert_eq!(response.headers()["content-type"], "text/event-stream");
        let text = response.text().await.unwrap();
        let events: Vec<&str> = text
            .split("\n\n")
            .filter_map(|frame| frame.strip_prefix("data: "))
            .collect();
        assert_eq!(events.len(), 3, "{path}");
        for delta in &events[..2] {
            let delta: Value = serde_json::from_str(delta).unwrap();
            assert_eq!(delta["type"], "transcript.text.delta");
            assert!(delta["delta"].is_string());
        }
        let done: Value = serde_json::from_str(events[2]).unwrap();
        assert_eq!(done["type"], "transcript.text.done");
        assert_eq!(done["usage"]["type"], "tokens");
        let input = done["usage"]["input_tokens"].as_u64().unwrap();
        let output = done["usage"]["output_tokens"].as_u64().unwrap();
        assert_eq!(done["usage"]["total_tokens"], input + output);
    }
}

#[tokio::test]
async fn transcription_requires_file_and_model() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    for (fields, file, _label) in [
        (&[("model", "whisper-1")][..], None, "missing file"),
        (&[][..], mock_file(), "missing model"),
        (&[("model", "")][..], mock_file(), "empty model"),
    ] {
        let response = transcription(
            &client,
            &server.url,
            "/v1/audio/transcriptions",
            fields,
            file,
        )
        .send()
        .await
        .unwrap();
        assert_eq!(response.status(), 400);
        assert!(response.json::<Value>().await.unwrap()["error"]["message"].is_string());
    }
    let response = client
        .post(format!("{}/v1/audio/transcriptions", server.url))
        .header("content-type", "application/json")
        .body("{}")
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 400);
}

#[tokio::test]
async fn transcription_model_part_after_file_part() {
    let server = server(&[]).await;
    let mut body = Vec::new();
    body.extend_from_slice(
        b"--x\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n\r\nRIFF\r\n",
    );
    body.extend_from_slice(
        b"--x\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\naudio-tokens\r\n",
    );
    body.extend_from_slice(b"--x--\r\n");
    let body: Value = reqwest::Client::new()
        .post(format!("{}/v1/audio/translations", server.url))
        .header("content-type", "multipart/form-data; boundary=x")
        .body(body)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(body["usage"]["type"], "tokens");
}

#[tokio::test]
async fn decision_and_systemone_shapes() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let decision: Value = client
        .post(format!("{}/v1/decisions", server.url))
        .json(&json!({"model":"mock","input":"ping","questions":[
            {"type":"predicate","name":"ok","instructions":"Is the input a word?"},
            {"type":"categorical","name":"kind","instructions":"What kind is it?"}]}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(decision["object"], "decision");
    assert_eq!(decision["model"], "mock");
    assert!(decision["id"].is_string());
    let answers = decision["answers"].as_array().unwrap();
    assert_eq!(answers.len(), 2);
    assert_eq!(answers[0]["name"], "ok");
    assert_eq!(answers[0]["type"], "predicate");
    assert_eq!(answers[1]["name"], "kind");
    assert_eq!(answers[1]["type"], "categorical");
    assert!(answers[0]["probabilities"].is_object());
    let input = decision["usage"]["input_tokens"].as_u64().unwrap();
    let output = decision["usage"]["output_tokens"].as_u64().unwrap();
    assert!(input > 0 && output > 0);
    assert_eq!(decision["usage"]["total_tokens"], input + output);

    let unnamed: Value = client
        .post(format!("{}/v1/decisions", server.url))
        .json(&json!({"model":"mock","questions":[{"type":"predicate"}]}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(unnamed["answers"][0]["name"], "q0");

    let missing = client
        .post(format!("{}/v1/decisions", server.url))
        .json(&json!({"model":"mock"}))
        .send()
        .await
        .unwrap();
    assert_eq!(missing.status(), 400);

    let systemone: Value = client
        .post(format!("{}/v1/systemone", server.url))
        .json(&json!({"model":"mock","input":"ping","questions":[
            {"id":"q-1","type":"predicate","name":"ok"},
            {"type":"categorical","name":"kind"}]}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(systemone["object"], "structured_decision");
    assert_eq!(systemone["model"], "mock");
    assert!(systemone["created"].is_number());
    let answers = systemone["answers"].as_object().unwrap();
    assert_eq!(answers.len(), 2);
    assert_eq!(answers["q-1"]["type"], "predicate");
    assert!(answers["q-1"]["probabilities"].is_object());
    assert!(answers["q-1"]["confidence"].is_number());
    assert_eq!(answers["q1"]["type"], "categorical");
    let input = systemone["usage"]["input_tokens"].as_u64().unwrap();
    let output = systemone["usage"]["output_tokens"].as_u64().unwrap();
    assert!(input > 0 && output > 0);
    assert_eq!(systemone["usage"]["total_tokens"], input + output);

    let missing = client
        .post(format!("{}/v1/systemone", server.url))
        .json(&json!({"model":"mock"}))
        .send()
        .await
        .unwrap();
    assert_eq!(missing.status(), 400);
}

#[tokio::test]
async fn passthrough_vllm_root_endpoint_shapes() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();

    let tokenize: Value = client
        .post(format!("{}/tokenize", server.url))
        .json(&json!({"model":"mock","prompt":"hello world"}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(tokenize["count"].as_u64(), Some(2));
    assert_eq!(tokenize["tokens"], json!([1, 2]));
    assert_eq!(tokenize["max_model_len"].as_u64(), Some(4096));
    assert!(tokenize["token_strs"].is_null());
    assert!(tokenize.get("usage").is_none());
    assert!(tokenize.get("model").is_none());

    let detokenize: Value = client
        .post(format!("{}/detokenize", server.url))
        .json(&json!({"model":"mock","tokens":[1, 2, 3]}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(detokenize["prompt"], "mock detokenized 3 tokens");

    for path in ["/rerank", "/v1/rerank", "/v2/rerank"] {
        let body: Value = client
            .post(format!("{}{path}", server.url))
            .json(&json!({"model":"rerank-model","query":"q","documents":["first",{"text":"second"}]}))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(body["id"], "rerank-mock-001", "{path}");
        assert_eq!(body["model"], "rerank-model", "{path}");
        assert_eq!(
            body["usage"],
            json!({"prompt_tokens": 8, "total_tokens": 8}),
            "{path}"
        );
        let results = body["results"].as_array().unwrap();
        assert_eq!(results.len(), 2, "{path}");
        assert_eq!(results[0]["index"].as_u64(), Some(0));
        assert_eq!(results[0]["document"]["text"], "first");
        assert_eq!(results[1]["document"]["text"], "second");
        assert!(
            results[0]["relevance_score"].as_f64().unwrap()
                > results[1]["relevance_score"].as_f64().unwrap()
        );
    }

    for path in ["/score", "/v1/score"] {
        let body: Value = client
            .post(format!("{}{path}", server.url))
            .json(&json!({"model":"score-model","text_1":"a","text_2":"b"}))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(body["id"], "score-mock-001", "{path}");
        assert_eq!(body["object"], "list", "{path}");
        assert_eq!(body["created"].as_u64(), Some(1_700_000_000));
        assert_eq!(body["model"], "score-model");
        let data = body["data"].as_array().unwrap();
        assert_eq!(data.len(), 1, "{path}");
        assert_eq!(data[0]["index"].as_u64(), Some(0));
        assert_eq!(data[0]["object"], "score");
        assert!(data[0]["score"].as_f64().unwrap() > 0.0);
        assert_eq!(
            body["usage"],
            json!({"prompt_tokens": 8, "total_tokens": 8, "completion_tokens": 0})
        );
    }

    let pooling: Value = client
        .post(format!("{}/pooling", server.url))
        .json(&json!({"model":"pool-model","input":"hello"}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(pooling["id"], "pool-mock-001");
    assert_eq!(pooling["model"], "pool-model");
    assert_eq!(pooling["data"][0]["object"], "pooling");
    let vector = pooling["data"][0]["data"].as_array().unwrap();
    assert_eq!(vector.len(), 16);
    assert!(vector.iter().all(|value| value.as_f64() == Some(0.0)));
    assert_eq!(
        pooling["usage"],
        json!({"prompt_tokens": 8, "total_tokens": 8, "completion_tokens": 0})
    );

    let classify: Value = client
        .post(format!("{}/classify", server.url))
        .json(&json!({"model":"classify-model","input":"hello"}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(classify["id"], "classify-mock-001");
    assert_eq!(classify["model"], "classify-model");
    assert_eq!(classify["data"][0]["label"], "positive");
    assert_eq!(classify["data"][0]["probs"], json!([0.9, 0.1]));
    assert_eq!(classify["data"][0]["num_classes"].as_u64(), Some(2));
    assert_eq!(
        classify["usage"],
        json!({"prompt_tokens": 8, "total_tokens": 8, "completion_tokens": 0})
    );

    let missing = client
        .post(format!("{}/vllm/load_lora_adapter", server.url))
        .json(&json!({"model":"mock"}))
        .send()
        .await
        .unwrap();
    assert_eq!(missing.status(), 404);
}

#[tokio::test]
async fn passthrough_echo_reflects_headers_and_body() {
    let server = server(&["--echo"]).await;
    let raw = r#"{"model":"mock","documents":[{"text":"a"}],"unknown":{"n":1}}"#;
    let echo: Value = reqwest::Client::new()
        .post(format!("{}/v1/rerank", server.url))
        .header("x-custom", "preserved")
        .body(raw)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(echo["method"], "POST");
    assert_eq!(echo["path"], "/v1/rerank");
    assert_eq!(echo["headers"]["x-custom"], "preserved");
    assert_eq!(echo["body"], serde_json::from_str::<Value>(raw).unwrap());
}

#[tokio::test]
async fn passthrough_honours_fixed_latency() {
    let server = server(&["--latency-ms", "200"]).await;
    let start = Instant::now();
    let response = reqwest::Client::new()
        .post(format!("{}/tokenize", server.url))
        .json(&json!({"model":"mock","prompt":"hello"}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    assert!(start.elapsed() >= Duration::from_millis(200));
}

async fn scenario_events(server: &Server, path: &str, body: Value, scenario: &str) -> Vec<String> {
    let response = reqwest::Client::new()
        .post(format!("{}{path}", server.url))
        .header("x-mock-scenario", scenario)
        .json(&body)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    response
        .text()
        .await
        .unwrap()
        .split("\n\n")
        .filter_map(|line| line.strip_prefix("data: ").map(str::to_owned))
        .collect()
}

async fn named_events(
    server: &Server,
    path: &str,
    body: Value,
    scenario: Option<&str>,
) -> Vec<(String, Value)> {
    let mut request = reqwest::Client::new()
        .post(format!("{}{path}", server.url))
        .json(&body);
    if let Some(scenario) = scenario {
        request = request.header("x-mock-scenario", scenario);
    }
    let response = request.send().await.unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    response
        .text()
        .await
        .unwrap()
        .split("\n\n")
        .filter(|frame| !frame.is_empty())
        .map(|frame| {
            let mut event = String::new();
            let mut data = String::new();
            for line in frame.lines() {
                if let Some(value) = line.strip_prefix("event: ") {
                    event = value.to_owned();
                } else if let Some(value) = line.strip_prefix("data: ") {
                    data.push_str(value);
                }
            }
            (event, serde_json::from_str(&data).unwrap())
        })
        .collect()
}

#[tokio::test]
async fn messages_non_stream_shape_and_query_ignored() {
    let server = server(&[]).await;
    let response = reqwest::Client::new()
        .post(format!("{}/v1/messages?beta=true", server.url))
        .header("anthropic-version", "2023-06-01")
        .json(&json!({
            "model": "claude-mock",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}],
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "application/json");
    let body: Value = response.json().await.unwrap();
    assert_eq!(body["type"], "message");
    assert_eq!(body["role"], "assistant");
    assert_eq!(body["model"], "claude-mock");
    assert_eq!(body["stop_reason"], "end_turn");
    assert_eq!(body["stop_sequence"], Value::Null);
    assert_eq!(
        body["content"],
        json!([{"type": "text", "text": "Hello from mock."}])
    );
    assert_eq!(body["usage"]["input_tokens"], 8);
    assert_eq!(body["usage"]["output_tokens"], 2);
    assert_eq!(body["usage"]["cache_read_input_tokens"], 0);
    assert_eq!(body["usage"]["cache_creation_input_tokens"], 0);

    // Some clients send tools: null when they offer no tools.
    let response = reqwest::Client::new()
        .post(format!("{}/v1/messages", server.url))
        .json(&json!({
            "model": "claude-mock",
            "max_tokens": 8,
            "tools": Value::Null,
            "messages": [],
        }))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
}

#[tokio::test]
async fn messages_stream_event_order() {
    let server = server(&[]).await;
    let events = named_events(
        &server,
        "/v1/messages?beta=true",
        json!({
            "model": "claude-mock",
            "max_tokens": 64,
            "stream": true,
            "messages": [{"role": "user", "content": "hi"}],
        }),
        None,
    )
    .await;
    let names: Vec<&str> = events.iter().map(|(name, _)| name.as_str()).collect();
    assert_eq!(
        names,
        [
            "message_start",
            "ping",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
    );
    for (name, data) in &events {
        assert_eq!(data["type"], name.as_str());
    }
    assert_eq!(events[0].1["message"]["model"], "claude-mock");
    assert_eq!(events[0].1["message"]["stop_reason"], Value::Null);
    assert_eq!(events[0].1["message"]["usage"]["input_tokens"], 8);
    assert_eq!(
        events[2].1["content_block"],
        json!({"type": "text", "text": ""})
    );
    for (_, data) in &events[3..5] {
        assert_eq!(data["index"], 0);
        assert_eq!(data["delta"]["type"], "text_delta");
        assert_eq!(data["delta"]["text"], "hello ");
    }
    assert_eq!(events[5].1["index"], 0);
    assert_eq!(events[6].1["delta"]["stop_reason"], "end_turn");
    assert_eq!(events[6].1["delta"]["stop_sequence"], Value::Null);
    assert_eq!(events[6].1["usage"]["output_tokens"], 2);
}

#[tokio::test]
async fn messages_tool_use_and_thinking_scenarios() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let url = format!("{}/v1/messages", server.url);
    let request = json!({
        "model": "claude-mock",
        "max_tokens": 64,
        "tools": [{"name": "echo", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "weather?"}],
    });

    let mut streaming = request.clone();
    streaming["stream"] = json!(true);
    let events = named_events(&server, "/v1/messages", streaming, Some("tool_use")).await;
    let names: Vec<&str> = events.iter().map(|(name, _)| name.as_str()).collect();
    assert_eq!(
        names,
        [
            "message_start",
            "ping",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
    );
    assert_eq!(events[2].1["content_block"]["type"], "tool_use");
    assert_eq!(events[2].1["content_block"]["name"], "echo");
    assert_eq!(events[2].1["content_block"]["input"], json!({}));
    let arguments: String = events[3..5]
        .iter()
        .map(|(_, data)| {
            assert_eq!(data["delta"]["type"], "input_json_delta");
            data["delta"]["partial_json"].as_str().unwrap().to_owned()
        })
        .collect();
    assert_eq!(arguments, r#"{"location":"Paris"}"#);
    assert_eq!(events[6].1["delta"]["stop_reason"], "tool_use");

    let body: Value = client
        .post(&url)
        .header("x-mock-scenario", "tool_use")
        .json(&request)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(body["stop_reason"], "tool_use");
    assert_eq!(
        body["content"],
        json!([{
            "type": "tool_use",
            "id": "toolu_mock_001",
            "name": "echo",
            "input": {"location": "Paris"},
        }])
    );

    let mut streaming = request.clone();
    streaming["stream"] = json!(true);
    let events = named_events(&server, "/v1/messages", streaming, Some("thinking")).await;
    let names: Vec<&str> = events.iter().map(|(name, _)| name.as_str()).collect();
    assert_eq!(
        names,
        [
            "message_start",
            "ping",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "content_block_start",
            "content_block_delta",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ]
    );
    assert_eq!(events[2].1["index"], 0);
    assert_eq!(events[2].1["content_block"]["type"], "thinking");
    assert_eq!(events[3].1["delta"]["type"], "thinking_delta");
    assert!(events[3].1["delta"]["thinking"].is_string());
    assert_eq!(events[4].1["delta"]["type"], "signature_delta");
    assert!(events[4].1["delta"]["signature"].is_string());
    assert_eq!(events[5].1["index"], 0);
    assert_eq!(events[6].1["index"], 1);
    assert_eq!(events[6].1["content_block"]["type"], "text");
    for (_, data) in &events[7..9] {
        assert_eq!(data["index"], 1);
        assert_eq!(data["delta"]["type"], "text_delta");
    }
    assert_eq!(events[9].1["index"], 1);
    assert_eq!(events[10].1["delta"]["stop_reason"], "end_turn");

    let body: Value = client
        .post(&url)
        .header("x-mock-scenario", "thinking")
        .json(&request)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(body["content"][0]["type"], "thinking");
    assert!(body["content"][0]["signature"].is_string());
    assert_eq!(body["content"][1]["type"], "text");
    assert_eq!(body["stop_reason"], "end_turn");
}

#[tokio::test]
async fn messages_errors_use_anthropic_shape() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let url = format!("{}/v1/messages", server.url);
    let response = client.post(&url).body("not-json").send().await.unwrap();
    assert_eq!(response.status(), 400);
    let body: Value = response.json().await.unwrap();
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "invalid_request_error");
    assert!(body["error"]["message"].is_string());

    let response = client
        .post(&url)
        .json(&json!({"model": "x", "max_tokens": 0, "messages": []}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 400);
    assert_eq!(
        response.json::<Value>().await.unwrap()["error"]["type"],
        "invalid_request_error"
    );

    let response = client
        .post(&url)
        .header("x-mock-fail", "429")
        .json(&json!({"model": "x", "max_tokens": 8, "messages": []}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 429);
    let body: Value = response.json().await.unwrap();
    assert_eq!(body["type"], "error");
    assert_eq!(body["error"]["type"], "api_error");

    let response = client
        .post(format!("{}/v1/messages/count_tokens", server.url))
        .json(&json!({"model": "x", "messages": []}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 404);
    assert_eq!(
        response.json::<Value>().await.unwrap()["error"]["type"],
        "not_found_error"
    );

    // Other endpoints keep the OpenAI-shaped error.
    let response = client
        .post(format!("{}/v1/missing", server.url))
        .json(&json!({}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 404);
    let body: Value = response.json().await.unwrap();
    assert_eq!(body["error"]["message"], "Unknown endpoint");
    assert!(body["type"].is_null());
}

#[tokio::test]
async fn messages_echo_reflects_headers_and_body() {
    let server = server(&["--echo"]).await;
    let raw = r#"{"model":"claude-mock","max_tokens":64,"messages":[{"role":"user","content":"hi"}],"thinking":{"type":"adaptive"}}"#;
    let echo: Value = reqwest::Client::new()
        .post(format!("{}/v1/messages?beta=true", server.url))
        .header("content-type", "application/json")
        .header("anthropic-beta", "interleaved-thinking-2025-05-14")
        .body(raw)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(echo["path"], "/v1/messages");
    assert_eq!(
        echo["headers"]["anthropic-beta"],
        "interleaved-thinking-2025-05-14"
    );
    assert_eq!(echo["body"], serde_json::from_str::<Value>(raw).unwrap());
}

#[tokio::test]
async fn chat_reasoning_scenario_stream_and_non_stream() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let url = format!("{}/v1/chat/completions", server.url);
    let body: Value = client
        .post(&url)
        .header("x-mock-scenario", "reasoning")
        .json(&json!({"model": "mock"}))
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(body["object"], "chat.completion");
    assert!(body["choices"][0]["message"]["reasoning_content"].is_string());
    assert_eq!(body["choices"][0]["message"]["content"], "Hello from mock.");
    assert_eq!(body["choices"][0]["finish_reason"], "stop");

    for include_usage in [false, true] {
        let events = scenario_events(
            &server,
            "/v1/chat/completions",
            json!({
                "model": "mock",
                "stream": true,
                "stream_options": {"include_usage": include_usage},
            }),
            "reasoning",
        )
        .await;
        assert_eq!(events.last().unwrap(), "[DONE]");
        let first: Value = serde_json::from_str(&events[0]).unwrap();
        assert!(first["choices"][0]["delta"]["reasoning_content"].is_string());
        for data in &events[1..3] {
            let chunk: Value = serde_json::from_str(data).unwrap();
            assert_eq!(chunk["choices"][0]["delta"]["content"], "hello ");
        }
        let finish: Value = serde_json::from_str(&events[3]).unwrap();
        assert_eq!(finish["choices"][0]["finish_reason"], "stop");
        if include_usage {
            let usage: Value = serde_json::from_str(&events[4]).unwrap();
            assert_eq!(usage["choices"], json!([]));
            assert_eq!(usage["usage"]["completion_tokens"], 2);
            assert_eq!(events.len(), 6);
        } else {
            assert_eq!(events.len(), 5);
        }
    }
}

#[tokio::test]
async fn chat_tool_calls_scenario_stream_and_non_stream() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let url = format!("{}/v1/chat/completions", server.url);
    let request = json!({
        "model": "mock",
        "tools": [{"type": "function", "function": {"name": "echo", "parameters": {}}}],
    });
    let body: Value = client
        .post(&url)
        .header("x-mock-scenario", "tool_calls")
        .json(&request)
        .send()
        .await
        .unwrap()
        .json()
        .await
        .unwrap();
    assert_eq!(body["choices"][0]["finish_reason"], "tool_calls");
    let call = &body["choices"][0]["message"]["tool_calls"][0];
    assert_eq!(call["type"], "function");
    assert_eq!(call["function"]["name"], "echo");
    assert_eq!(call["function"]["arguments"], r#"{"location":"Paris"}"#);

    let mut streaming = request.clone();
    streaming["stream"] = json!(true);
    streaming["stream_options"] = json!({"include_usage": true});
    let events = scenario_events(&server, "/v1/chat/completions", streaming, "tool_calls").await;
    assert_eq!(events.last().unwrap(), "[DONE]");
    let first: Value = serde_json::from_str(&events[0]).unwrap();
    assert_eq!(
        first["choices"][0]["delta"]["tool_calls"][0]["function"]["name"],
        "echo"
    );
    let arguments: String = events[1..3]
        .iter()
        .map(|data| {
            let chunk: Value = serde_json::from_str(data).unwrap();
            chunk["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]
                .as_str()
                .unwrap()
                .to_owned()
        })
        .collect();
    assert_eq!(arguments, r#"{"location":"Paris"}"#);
    let finish: Value = serde_json::from_str(&events[3]).unwrap();
    assert_eq!(finish["choices"][0]["finish_reason"], "tool_calls");
    let usage: Value = serde_json::from_str(&events[4]).unwrap();
    assert_eq!(usage["choices"], json!([]));
    assert_eq!(usage["usage"]["completion_tokens"], 2);
    assert_eq!(events.len(), 6);
}

#[tokio::test]
async fn messages_headers_first_uses_prefill_delay() {
    let server = server(&["--headers-first", "--latency-ms", "200"]).await;
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let start = Instant::now();
    let mut response = client
        .post(format!("{}/v1/messages?beta=true", server.url))
        .json(&json!({"model": "mock", "max_tokens": 8, "stream": true}))
        .send()
        .await
        .unwrap();
    let headers_at = start.elapsed();
    assert_eq!(response.status(), 200);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    assert!(
        headers_at < Duration::from_millis(50),
        "headers took {headers_at:?}"
    );
    let first = response.chunk().await.unwrap().unwrap();
    assert!(start.elapsed() >= Duration::from_millis(200));
    assert!(String::from_utf8_lossy(&first).contains("event: message_start"));
    let rest = response.text().await.unwrap();
    assert!(rest.contains("event: message_stop"));
}

#[tokio::test]
async fn default_chat_output_stays_byte_identical() {
    let server = server(&[]).await;
    let client = reqwest::Client::new();
    let text = client
        .post(format!("{}/v1/chat/completions", server.url))
        .json(&json!({"model": "mock"}))
        .send()
        .await
        .unwrap()
        .text()
        .await
        .unwrap();
    assert_eq!(
        text,
        r#"{"choices":[{"finish_reason":"stop","index":0,"message":{"content":"Hello from mock.","role":"assistant"}}],"created":1700000000,"id":"mock-001","model":"mock","object":"chat.completion","usage":{"completion_tokens":2,"prompt_tokens":8,"total_tokens":10}}"#
    );
    let events = events(
        &server,
        "/v1/chat/completions",
        json!({"model": "mock", "stream": true}),
    )
    .await;
    let chunk = r#"{"choices":[{"delta":{"content":"hello "},"finish_reason":null,"index":0}],"created":1700000000,"id":"mock-001","model":"mock","object":"chat.completion.chunk","usage":null}"#;
    assert_eq!(
        events,
        [
            chunk,
            chunk,
            r#"{"choices":[{"delta":{},"finish_reason":"stop","index":0}],"created":1700000000,"id":"mock-001","model":"mock","object":"chat.completion.chunk","usage":null}"#,
            "[DONE]",
        ]
    );
}
