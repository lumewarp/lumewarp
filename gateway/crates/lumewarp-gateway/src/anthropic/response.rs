//! Non-streaming OpenAI chat completion → Anthropic message.
//!
//! The translated path always goes through this conversion, so a client that
//! sees an Anthropic body never sees an OpenAI one. A body that cannot be
//! parsed as a chat completion object is reported as [`MalformedResponse`]
//! (the caller renders it as an `api_error`), not as a client error.

use std::fmt;

use bytes::Bytes;
use serde_json::{json, Value};

use super::request::ToolNames;
use super::{message_id, tool_id};

/// The upstream's 2xx body is not a chat completion object.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct MalformedResponse(pub &'static str);

impl fmt::Display for MalformedResponse {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.0)
    }
}

impl std::error::Error for MalformedResponse {}

/// Translate one non-streaming chat completion into an Anthropic message.
///
/// `called_model` is the name the client called (the response `model`); tool
/// names in `tool_calls` are restored through `tool_names`. Tool arguments
/// that are not valid JSON objects (unparsable, or a parsed scalar/array)
/// become `{}`: Anthropic's `input` must be an object.
pub fn from_chat(
    body: &[u8],
    called_model: &str,
    tool_names: &ToolNames,
) -> Result<Bytes, MalformedResponse> {
    let parsed: Value =
        serde_json::from_slice(body).map_err(|_| MalformedResponse("body is not JSON"))?;
    let Value::Object(chat) = parsed else {
        return Err(MalformedResponse("body is not a JSON object"));
    };

    let choice = match chat.get("choices") {
        None | Some(Value::Null) => None,
        Some(Value::Array(choices)) => choices.first(),
        Some(_) => return Err(MalformedResponse("choices is not an array")),
    };
    let message = match choice.and_then(|choice| choice.get("message")) {
        None | Some(Value::Null) => None,
        Some(Value::Object(message)) => Some(message),
        Some(_) => return Err(MalformedResponse("message is not an object")),
    };

    let id = match chat.get("id").and_then(Value::as_str) {
        Some(id) if !id.is_empty() => format!("msg_{id}"),
        _ => message_id(),
    };

    let mut blocks = Vec::new();
    if let Some(reasoning) = message
        .and_then(|message| message.get("reasoning_content"))
        .or_else(|| message.and_then(|message| message.get("reasoning")))
        .and_then(Value::as_str)
    {
        if !reasoning.is_empty() {
            blocks.push(json!({
                "type": "thinking",
                "thinking": reasoning,
                "signature": "",
            }));
        }
    }
    if let Some(text) = message
        .and_then(|message| message.get("content"))
        .and_then(Value::as_str)
    {
        if !text.is_empty() {
            blocks.push(json!({"type": "text", "text": text}));
        }
    }
    if let Some(tool_calls) = message
        .and_then(|message| message.get("tool_calls"))
        .and_then(Value::as_array)
    {
        for call in tool_calls {
            let Some(call) = call.as_object() else {
                return Err(MalformedResponse("a tool call is not an object"));
            };
            let function = match call.get("function") {
                Some(Value::Object(function)) => function,
                _ => return Err(MalformedResponse("tool call function is not an object")),
            };
            let Some(name) = function.get("name").and_then(Value::as_str) else {
                return Err(MalformedResponse("tool call function has no name"));
            };
            let input = match function.get("arguments") {
                Some(Value::String(arguments)) => serde_json::from_str::<Value>(arguments)
                    .ok()
                    .filter(Value::is_object)
                    .unwrap_or_else(|| json!({})),
                Some(value) if value.is_object() => value.clone(),
                _ => json!({}),
            };
            let id = match call.get("id").and_then(Value::as_str) {
                Some(id) if !id.is_empty() => id.to_owned(),
                _ => tool_id(),
            };
            blocks.push(json!({
                "type": "tool_use",
                "id": id,
                "name": tool_names.restore(name),
                "input": input,
            }));
        }
    }
    if blocks.is_empty() {
        blocks.push(json!({"type": "text", "text": ""}));
    }

    let finish_reason = choice
        .and_then(|choice| choice.get("finish_reason"))
        .and_then(Value::as_str);
    let stop_reason = match finish_reason {
        Some("length") => "max_tokens",
        Some("tool_calls") => "tool_use",
        Some("content_filter") => "refusal",
        _ => "end_turn",
    };

    let usage = chat.get("usage").and_then(Value::as_object);
    let prompt = usage
        .and_then(|usage| usage.get("prompt_tokens"))
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let completion = usage
        .and_then(|usage| usage.get("completion_tokens"))
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let cached = usage
        .and_then(|usage| usage.get("prompt_tokens_details"))
        .and_then(Value::as_object)
        .and_then(|details| details.get("cached_tokens"))
        .and_then(Value::as_u64)
        .unwrap_or(0);

    let message = json!({
        "id": id,
        "type": "message",
        "role": "assistant",
        "model": called_model,
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": Value::Null,
        "usage": {
            "input_tokens": prompt.saturating_sub(cached),
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": cached,
            "output_tokens": completion,
        },
    });
    Ok(Bytes::from(
        serde_json::to_vec(&message).expect("JSON values serialize"),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::anthropic::request::{to_chat, OutputLimit};

    fn message(chat: &str) -> Value {
        let body =
            from_chat(chat.as_bytes(), "called-model", &ToolNames::default()).expect("translation");
        serde_json::from_slice(&body).expect("JSON")
    }

    #[test]
    fn text_and_usage_translate() {
        let value = message(
            r#"{"id":"chatcmpl-1","choices":[{"index":0,"message":{"role":"assistant","content":"Hello"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"prompt_tokens_details":{"cached_tokens":3}}}"#,
        );
        assert_eq!(value["id"], "msg_chatcmpl-1");
        assert_eq!(value["type"], "message");
        assert_eq!(value["role"], "assistant");
        assert_eq!(value["model"], "called-model");
        assert_eq!(value["content"][0]["type"], "text");
        assert_eq!(value["content"][0]["text"], "Hello");
        assert_eq!(value["stop_reason"], "end_turn");
        assert!(value["stop_sequence"].is_null());
        assert_eq!(value["usage"]["input_tokens"], 7);
        assert_eq!(value["usage"]["cache_read_input_tokens"], 3);
        assert_eq!(value["usage"]["cache_creation_input_tokens"], 0);
        assert_eq!(value["usage"]["output_tokens"], 5);
    }

    #[test]
    fn reasoning_becomes_a_signed_thinking_block() {
        let value = message(
            r#"{"choices":[{"message":{"content":"answer","reasoning_content":"because"},"finish_reason":"stop"}]}"#,
        );
        assert_eq!(value["content"][0]["type"], "thinking");
        assert_eq!(value["content"][0]["thinking"], "because");
        assert_eq!(value["content"][0]["signature"], "");
        assert_eq!(value["content"][1]["type"], "text");

        let value =
            message(r#"{"choices":[{"message":{"reasoning":"why"},"finish_reason":"stop"}]}"#);
        assert_eq!(value["content"][0]["type"], "thinking");
        assert_eq!(value["content"][0]["thinking"], "why");
    }

    #[test]
    fn tool_calls_restore_names_and_parse_arguments() {
        let long = "a".repeat(80);
        let request = format!(
            r#"{{"max_tokens": 10, "messages": [], "tools": [{{"name": "{long}", "input_schema": {{}}}}]}}"#
        );
        let translated =
            to_chat(request.as_bytes(), b"\"up\"", OutputLimit::MaxTokens).expect("request");
        let chat: Value = serde_json::from_slice(&translated.body).expect("chat body");
        let truncated = chat["tools"][0]["function"]["name"]
            .as_str()
            .unwrap()
            .to_owned();
        let body = format!(
            r#"{{"choices":[{{"message":{{"content":null,"tool_calls":[{{"id":"call_1","type":"function","function":{{"name":"{truncated}","arguments":"{{\"a\":1}}"}}}}]}},"finish_reason":"tool_calls"}}],"usage":{{"prompt_tokens":4,"completion_tokens":2}}}}"#
        );
        let body = from_chat(body.as_bytes(), "called", &translated.tool_names).unwrap();
        let value: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(value["stop_reason"], "tool_use");
        assert_eq!(value["content"][0]["type"], "tool_use");
        assert_eq!(value["content"][0]["id"], "call_1");
        assert_eq!(value["content"][0]["name"], long.as_str());
        assert_eq!(value["content"][0]["input"]["a"], 1);
    }

    #[test]
    fn unparsable_arguments_become_an_empty_object() {
        let value = message(
            r#"{"choices":[{"message":{"tool_calls":[{"id":"c","function":{"name":"n","arguments":"not json"}}]},"finish_reason":"tool_calls"}]}"#,
        );
        assert_eq!(value["content"][0]["input"], json!({}));

        let value = message(
            r#"{"choices":[{"message":{"tool_calls":[{"id":"c","function":{"name":"n","arguments":"[]"}}]},"finish_reason":"tool_calls"}]}"#,
        );
        assert_eq!(value["content"][0]["input"], json!({}));
    }

    #[test]
    fn finish_reasons_map_to_stop_reasons() {
        for (finish, stop) in [
            ("stop", "end_turn"),
            ("length", "max_tokens"),
            ("tool_calls", "tool_use"),
            ("content_filter", "refusal"),
            ("function_call", "end_turn"),
        ] {
            let body = format!(
                r#"{{"choices":[{{"message":{{"content":"x"}},"finish_reason":"{finish}"}}]}}"#
            );
            assert_eq!(message(&body)["stop_reason"], stop, "{finish}");
        }
        assert_eq!(
            message(r#"{"choices":[{"message":{"content":"x"}}]}"#)["stop_reason"],
            "end_turn"
        );
    }

    #[test]
    fn empty_content_becomes_one_empty_text_block() {
        let value = message(r#"{"choices":[{"message":{"content":""},"finish_reason":"stop"}]}"#);
        let content = value["content"].as_array().unwrap();
        assert_eq!(content.len(), 1);
        assert_eq!(content[0]["type"], "text");
        assert_eq!(content[0]["text"], "");
        assert_eq!(value["usage"]["input_tokens"], 0);
        assert_eq!(value["usage"]["output_tokens"], 0);
    }

    #[test]
    fn a_missing_id_is_generated() {
        let value = message(r#"{"choices":[{"message":{"content":"x"}}]}"#);
        assert!(value["id"].as_str().unwrap().starts_with("msg_"));
    }

    #[test]
    fn cached_tokens_never_make_input_tokens_negative() {
        let value = message(
            r#"{"choices":[{"message":{"content":"x"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":1,"prompt_tokens_details":{"cached_tokens":5}}}"#,
        );
        assert_eq!(value["usage"]["input_tokens"], 0);
        assert_eq!(value["usage"]["cache_read_input_tokens"], 5);
    }

    #[test]
    fn malformed_bodies_are_reported() {
        for body in [
            &b"not json"[..],
            &b"[]"[..],
            br#"{"choices": "x"}"#,
            br#"{"choices": [{"message": "x"}]}"#,
            br#"{"choices": [{"message": {"tool_calls": [{"id": "c", "function": {"arguments": "{}"}}]}, "finish_reason": "tool_calls"}]}"#,
        ] {
            assert!(
                from_chat(body, "m", &ToolNames::default()).is_err(),
                "{}",
                String::from_utf8_lossy(body)
            );
        }
    }
}
