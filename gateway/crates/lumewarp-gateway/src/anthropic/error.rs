//! Anthropic error envelopes.
//!
//! Gateway-generated errors on `/v1/messages` use Anthropic's
//! `{"type":"error","error":{...}}` shape instead of the OpenAI one. An
//! upstream OpenAI error on the translated path is wrapped with its message
//! kept verbatim (Claude Code picks its retry strategy from the wording);
//! a vLLM passthrough error is forwarded untouched by the proxy, not here.

use bytes::Bytes;
use hyper::StatusCode;
use serde_json::{json, Map, Value};

/// Render a gateway error as an Anthropic error body. `lumewarp_code` is the
/// gateway's own code (e.g. `rate_limit_exceeded`) and is attached to the
/// `error` object so clients can tell gateway limits from upstream ones.
pub fn render(status: StatusCode, message: &str, lumewarp_code: &str) -> Bytes {
    envelope(status, message, Some(lumewarp_code))
}

/// Wrap an upstream OpenAI error body while keeping its message. Falls back
/// to the raw body (at most 1 KiB) when the body is not an error object.
pub fn from_openai_error(status: StatusCode, body: &[u8]) -> Bytes {
    let message = serde_json::from_slice::<Value>(body)
        .ok()
        .and_then(|value| {
            value
                .get("error")
                .and_then(Value::as_object)
                .and_then(|error| error.get("message"))
                .and_then(Value::as_str)
                .map(str::to_owned)
        })
        .unwrap_or_else(|| {
            let end = body.len().min(1024);
            String::from_utf8_lossy(&body[..end]).into_owned()
        });
    envelope(status, &message, None)
}

fn envelope(status: StatusCode, message: &str, lumewarp_code: Option<&str>) -> Bytes {
    let mut error = Map::new();
    error.insert(
        "type".into(),
        Value::String(error_type(status.as_u16()).into()),
    );
    error.insert("message".into(), Value::String(message.to_owned()));
    if let Some(code) = lumewarp_code {
        error.insert("lumewarp_code".into(), Value::String(code.to_owned()));
    }
    let body = json!({"type": "error", "error": Value::Object(error)});
    Bytes::from(serde_json::to_vec(&body).expect("JSON values serialize"))
}

/// The Anthropic `error.type` for an HTTP status, per the API's table.
fn error_type(status: u16) -> &'static str {
    match status {
        401 => "authentication_error",
        403 => "permission_error",
        404 => "not_found_error",
        408 | 504 => "timeout_error",
        413 => "request_too_large",
        429 => "rate_limit_error",
        503 | 529 => "overloaded_error",
        status if (500..=599).contains(&status) => "api_error",
        status if (400..=499).contains(&status) => "invalid_request_error",
        _ => "api_error",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body(status: u16, message: &str, code: &str) -> Value {
        let status = StatusCode::from_u16(status).expect("status");
        serde_json::from_slice(&render(status, message, code)).expect("JSON")
    }

    #[test]
    fn status_table_maps_to_anthropic_error_types() {
        for (status, kind) in [
            (400, "invalid_request_error"),
            (401, "authentication_error"),
            (403, "permission_error"),
            (404, "not_found_error"),
            (408, "timeout_error"),
            (413, "request_too_large"),
            (429, "rate_limit_error"),
            (500, "api_error"),
            (502, "api_error"),
            (503, "overloaded_error"),
            (504, "timeout_error"),
            (529, "overloaded_error"),
            (422, "invalid_request_error"),
        ] {
            let value = body(status, "message", "some_code");
            assert_eq!(value["type"], "error");
            assert_eq!(value["error"]["type"], kind, "status {status}");
            assert_eq!(value["error"]["message"], "message");
            assert_eq!(value["error"]["lumewarp_code"], "some_code");
        }
    }

    #[test]
    fn openai_error_keeps_message_and_status_type() {
        let value: Value = serde_json::from_slice(&from_openai_error(
            StatusCode::TOO_MANY_REQUESTS,
            br#"{"error":{"message":"Rate limit reached","type":"rate_limit"}}"#,
        ))
        .unwrap();
        assert_eq!(value["error"]["type"], "rate_limit_error");
        assert_eq!(value["error"]["message"], "Rate limit reached");
        assert!(value["error"].get("lumewarp_code").is_none());
    }

    #[test]
    fn openai_error_falls_back_to_the_raw_body() {
        let raw = vec![b'x'; 2000];
        let value: Value =
            serde_json::from_slice(&from_openai_error(StatusCode::BAD_GATEWAY, &raw)).unwrap();
        assert_eq!(value["error"]["type"], "api_error");
        assert_eq!(value["error"]["message"].as_str().unwrap().len(), 1024);

        let value: Value = serde_json::from_slice(&from_openai_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            br#"{"error":{"type":"server_error"}}"#,
        ))
        .unwrap();
        assert_eq!(
            value["error"]["message"],
            "{\"error\":{\"type\":\"server_error\"}}"
        );
    }
}
