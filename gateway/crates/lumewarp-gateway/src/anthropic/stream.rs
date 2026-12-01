//! OpenAI chat-completions SSE → Anthropic Messages SSE.
//!
//! A push-style state machine: every upstream frame is translated and
//! returned immediately, so the caller can flush it without buffering the
//! body. It handles arbitrary chunk splitting (a line or event may span
//! pushes), CRLF, multi-line `data:` and `[DONE]`.
//!
//! Tool-use blocks are streamed sequentially: the first fragment with an id
//! and name opens the block, later argument fragments extend it, and a
//! different call closes it. If a fragment arrives for a call whose block is
//! already closed, the stream ends with an Anthropic `api_error` (the
//! "interleaved tool call arguments are not supported" decision) instead of
//! emitting invalid input JSON.

use std::borrow::Cow;

use bytes::Bytes;
use serde::Deserialize;
use serde_json::{json, Value};

use super::request::ToolNames;
use super::{message_id, tool_id};

/// Why the stream ended before its terminal events.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum StreamFailure {
    /// The upstream failed or the connection dropped.
    Api(String),
    /// The gateway's stream idle timeout expired.
    Timeout(String),
}

impl StreamFailure {
    fn kind(&self) -> &'static str {
        match self {
            Self::Api(_) => "api_error",
            Self::Timeout(_) => "timeout_error",
        }
    }

    fn message(&self) -> &str {
        match self {
            Self::Api(message) | Self::Timeout(message) => message,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum StopReason {
    EndTurn,
    MaxTokens,
    ToolUse,
    Refusal,
}

impl StopReason {
    fn from_finish(reason: &str) -> Self {
        match reason {
            "length" => Self::MaxTokens,
            "tool_calls" => Self::ToolUse,
            "content_filter" => Self::Refusal,
            _ => Self::EndTurn,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::EndTurn => "end_turn",
            Self::MaxTokens => "max_tokens",
            Self::ToolUse => "tool_use",
            Self::Refusal => "refusal",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum BlockKind {
    Text,
    Thinking,
    ToolUse,
}

#[derive(Clone, Copy, Debug)]
struct OpenBlock {
    index: u32,
    kind: BlockKind,
}

#[derive(Clone, Copy, Debug, Default)]
struct Usage {
    input: u64,
    cache_read: u64,
    output: u64,
}

/// Translates chat-completions SSE into Anthropic Messages SSE.
pub struct Transcoder {
    model: String,
    id: String,
    tool_names: ToolNames,
    /// Bytes of an incomplete SSE line.
    line: Vec<u8>,
    /// `data:` payload of the event being collected (multi-line joined by `\n`).
    data: Vec<u8>,
    has_data: bool,
    started: bool,
    finished: bool,
    /// The stream was ended by an `error` event.
    failed: bool,
    open: Option<OpenBlock>,
    /// OpenAI tool-call index of the open `tool_use` block.
    open_tool: Option<usize>,
    /// Upstream id of the open `tool_use` block, when the upstream sent one.
    open_tool_id: Option<String>,
    /// Next key for a call that cannot be told apart by `index` alone.
    next_synthetic: usize,
    /// OpenAI tool-call indices whose block has already been closed.
    closed_tools: Vec<usize>,
    next_index: u32,
    finish_reason: Option<StopReason>,
    /// Usage from the chunk at or after the finish reason; the earlier ones are
    /// partial (the translated request forces the final usage chunk).
    final_usage: Option<Usage>,
}

/// Keys for calls told apart by id rather than `index`, far above any index
/// an upstream sends.
const SYNTHETIC_INDEX: usize = usize::MAX / 2;

impl Transcoder {
    /// `called_model` is what the client called and goes into `message_start`;
    /// `tool_names` restores truncated names in `tool_use` blocks.
    pub fn new(model: &str, tool_names: ToolNames) -> Self {
        Self::with_id(model, tool_names, message_id())
    }

    fn with_id(model: &str, tool_names: ToolNames, id: String) -> Self {
        Self {
            model: model.to_owned(),
            id,
            tool_names,
            line: Vec::new(),
            data: Vec::new(),
            has_data: false,
            started: false,
            finished: false,
            failed: false,
            open: None,
            open_tool: None,
            open_tool_id: None,
            next_synthetic: SYNTHETIC_INDEX,
            closed_tools: Vec::new(),
            next_index: 0,
            finish_reason: None,
            final_usage: None,
        }
    }

    /// Consume upstream bytes and return the Anthropic SSE bytes to flush.
    pub fn push(&mut self, chunk: &[u8]) -> Bytes {
        if self.finished || chunk.is_empty() {
            return Bytes::new();
        }
        let mut out = Vec::new();
        self.line.extend_from_slice(chunk);
        let buffer = std::mem::take(&mut self.line);
        let mut start = 0;
        while let Some(position) = memchr::memchr(b'\n', &buffer[start..]) {
            let end = start + position;
            let mut line = &buffer[start..end];
            if line.last() == Some(&b'\r') {
                line = &line[..line.len() - 1];
            }
            self.handle_line(line, &mut out);
            start = end + 1;
            if self.finished {
                break;
            }
        }
        if !self.finished {
            self.line.extend_from_slice(&buffer[start..]);
        }
        Bytes::from(out)
    }

    /// Whether the stream was ended by an `error` event (an upstream error
    /// chunk, a failure, or a close before the finish reason).
    pub fn failed(&self) -> bool {
        self.failed
    }

    /// End the stream. `error` is the failure that cut it off, if any; without
    /// one, a stream that never saw a finish reason is still an error (Claude
    /// Code treats a clean close as a dropped connection).
    pub fn finish(&mut self, error: Option<StreamFailure>) -> Bytes {
        let mut out = Vec::new();
        if self.finished {
            return Bytes::new();
        }
        let pending = std::mem::take(&mut self.line);
        if !pending.is_empty() {
            let mut line = pending.as_slice();
            if line.last() == Some(&b'\r') {
                line = &line[..line.len() - 1];
            }
            if !line.is_empty() {
                self.handle_line(line, &mut out);
            }
        }
        if !self.finished && self.has_data {
            let data = std::mem::take(&mut self.data);
            self.has_data = false;
            self.dispatch(&data, &mut out);
        }
        if !self.finished {
            self.end(error, &mut out);
        }
        Bytes::from(out)
    }

    fn handle_line(&mut self, line: &[u8], out: &mut Vec<u8>) {
        if line.is_empty() {
            if self.has_data {
                let data = std::mem::take(&mut self.data);
                self.has_data = false;
                self.dispatch(&data, out);
            }
            return;
        }
        if let Some(value) = line.strip_prefix(b"data:") {
            let value = value.strip_prefix(b" ").unwrap_or(value);
            if self.has_data {
                self.data.push(b'\n');
            }
            self.data.extend_from_slice(value);
            self.has_data = true;
        }
        // `event:`, `id:`, `retry:` and comment lines carry nothing to translate.
    }

    fn dispatch(&mut self, data: &[u8], out: &mut Vec<u8>) {
        if self.finished {
            return;
        }
        let trimmed = data.trim_ascii();
        if trimmed.is_empty() {
            return;
        }
        if trimmed == b"[DONE]" {
            self.end(None, out);
            return;
        }
        let chunk: ChatChunk<'_> = match serde_json::from_slice(trimmed) {
            Ok(chunk) => chunk,
            Err(_) => return,
        };
        if let Some(error) = chunk.error {
            let message = error
                .get("message")
                .and_then(Value::as_str)
                .or_else(|| error.get("type").and_then(Value::as_str))
                .unwrap_or("upstream error");
            self.failed = true;
            emit_error(out, "api_error", message);
            self.finished = true;
            return;
        }
        self.ensure_started(out);

        let mut chunk_usage = None;
        if let Some(usage) = chunk.usage {
            let prompt = usage.prompt_tokens.unwrap_or(0);
            let cached = usage
                .prompt_tokens_details
                .and_then(|details| details.cached_tokens)
                .unwrap_or(0);
            let output = usage.completion_tokens.unwrap_or(0);
            let usage = Usage {
                input: prompt.saturating_sub(cached),
                cache_read: cached,
                output,
            };
            chunk_usage = Some(usage);
        }

        if let Some(choice) = chunk.choices.as_deref().unwrap_or_default().first() {
            if let Some(delta) = choice.delta.as_ref() {
                if let Some(reasoning) = delta
                    .reasoning_content
                    .as_deref()
                    .or(delta.reasoning.as_deref())
                {
                    if !reasoning.is_empty() {
                        self.thinking_delta(reasoning, out);
                    }
                }
                if let Some(content) = delta.content.as_deref() {
                    if !content.is_empty() {
                        self.text_delta(content, out);
                    }
                }
                for call in delta.tool_calls.as_deref().unwrap_or_default() {
                    if !self.tool_delta(call, out) {
                        return;
                    }
                }
            }
            if let Some(reason) = choice.finish_reason.as_deref() {
                self.finish_reason = Some(StopReason::from_finish(reason));
            }
        }

        if let Some(usage) = chunk_usage {
            if self.finish_reason.is_some() {
                self.final_usage = Some(usage);
            }
        }
        if chunk_usage.is_some() && self.finish_reason.is_some() {
            self.end(None, out);
        }
    }

    fn ensure_started(&mut self, out: &mut Vec<u8>) {
        if self.started {
            return;
        }
        self.started = true;
        write_frame(
            out,
            "message_start",
            &json!({
                "type": "message_start",
                "message": {
                    "id": self.id,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": self.model,
                    "stop_reason": Value::Null,
                    "stop_sequence": Value::Null,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            }),
        );
        write_frame(out, "ping", &json!({"type": "ping"}));
    }

    fn start_block(&mut self, kind: BlockKind, out: &mut Vec<u8>) -> u32 {
        self.close_open(out);
        let index = self.next_index;
        self.next_index += 1;
        self.open = Some(OpenBlock { index, kind });
        index
    }

    fn text_delta(&mut self, text: &str, out: &mut Vec<u8>) {
        let index = match self.open {
            Some(open) if open.kind == BlockKind::Text => open.index,
            _ => {
                let index = self.start_block(BlockKind::Text, out);
                write_frame(
                    out,
                    "content_block_start",
                    &json!({
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {"type": "text", "text": ""},
                    }),
                );
                index
            }
        };
        write_frame(
            out,
            "content_block_delta",
            &json!({
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": text},
            }),
        );
    }

    fn thinking_delta(&mut self, thinking: &str, out: &mut Vec<u8>) {
        let index = match self.open {
            Some(open) if open.kind == BlockKind::Thinking => open.index,
            _ => {
                let index = self.start_block(BlockKind::Thinking, out);
                write_frame(
                    out,
                    "content_block_start",
                    &json!({
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                    }),
                );
                index
            }
        };
        write_frame(
            out,
            "content_block_delta",
            &json!({
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "thinking_delta", "thinking": thinking},
            }),
        );
    }

    /// Returns `false` when the stream was ended by an error.
    fn tool_delta(&mut self, call: &ToolCallDelta<'_>, out: &mut Vec<u8>) -> bool {
        let new_id = call.id.as_deref().filter(|id| !id.is_empty());
        let index = match (call.index, new_id) {
            // Some upstreams send whole calls without an `index` (or all at
            // index 0): a different id on the open call's key starts a new call.
            (index, Some(id))
                if self.open_tool.is_some()
                    && (index.is_none() || index == self.open_tool)
                    && self.open_tool_id.as_deref() != Some(id) =>
            {
                self.synthetic_index()
            }
            (Some(index), _) => index,
            (None, _) => match self.open_tool {
                Some(open) => open,
                None => self.synthetic_index(),
            },
        };
        let function = call.function.as_ref();
        if self.closed_tools.contains(&index) {
            self.fail(out, "interleaved tool call arguments are not supported");
            return false;
        }
        if self.open_tool == Some(index) {
            if let Some(arguments) = function.and_then(|function| function.arguments.as_deref()) {
                if !arguments.is_empty() {
                    if let Some(block) = self.open {
                        write_frame(
                            out,
                            "content_block_delta",
                            &json!({
                                "type": "content_block_delta",
                                "index": block.index,
                                "delta": {"type": "input_json_delta", "partial_json": arguments},
                            }),
                        );
                    }
                }
            }
            return true;
        }
        let name = function.and_then(|function| function.name.as_deref());
        let Some(name) = name.filter(|name| !name.is_empty()) else {
            self.fail(out, "upstream tool call has no name");
            return false;
        };
        self.open_tool_id = new_id.map(str::to_owned);
        let id = match new_id {
            Some(id) => id.to_owned(),
            None => tool_id(),
        };
        let name = self.tool_names.restore(name).to_owned();
        self.close_open(out);
        let block_index = self.next_index;
        self.next_index += 1;
        self.open = Some(OpenBlock {
            index: block_index,
            kind: BlockKind::ToolUse,
        });
        self.open_tool = Some(index);
        write_frame(
            out,
            "content_block_start",
            &json!({
                "type": "content_block_start",
                "index": block_index,
                "content_block": {
                    "type": "tool_use",
                    "id": id,
                    "name": name,
                    "input": {},
                },
            }),
        );
        if let Some(arguments) = function.and_then(|function| function.arguments.as_deref()) {
            if !arguments.is_empty() {
                write_frame(
                    out,
                    "content_block_delta",
                    &json!({
                        "type": "content_block_delta",
                        "index": block_index,
                        "delta": {"type": "input_json_delta", "partial_json": arguments},
                    }),
                );
            }
        }
        true
    }

    fn close_open(&mut self, out: &mut Vec<u8>) {
        let Some(open) = self.open.take() else {
            return;
        };
        if open.kind == BlockKind::Thinking {
            write_frame(
                out,
                "content_block_delta",
                &json!({
                    "type": "content_block_delta",
                    "index": open.index,
                    "delta": {"type": "signature_delta", "signature": ""},
                }),
            );
        }
        write_frame(
            out,
            "content_block_stop",
            &json!({"type": "content_block_stop", "index": open.index}),
        );
        if open.kind == BlockKind::ToolUse {
            if let Some(index) = self.open_tool.take() {
                self.closed_tools.push(index);
            }
        }
    }

    fn synthetic_index(&mut self) -> usize {
        let index = self.next_synthetic;
        self.next_synthetic += 1;
        index
    }

    fn fail(&mut self, out: &mut Vec<u8>, message: &str) {
        self.failed = true;
        emit_error(out, "api_error", message);
        self.finished = true;
    }

    fn end(&mut self, failure: Option<StreamFailure>, out: &mut Vec<u8>) {
        if self.finished {
            return;
        }
        self.finished = true;
        if let Some(failure) = failure {
            self.failed = true;
            emit_error(out, failure.kind(), failure.message());
            return;
        }
        let Some(stop) = self.finish_reason else {
            self.failed = true;
            emit_error(out, "api_error", "upstream stream ended before completion");
            return;
        };
        self.close_open(out);
        let usage = self.final_usage.unwrap_or_default();
        write_frame(
            out,
            "message_delta",
            &json!({
                "type": "message_delta",
                "delta": {"stop_reason": stop.as_str(), "stop_sequence": Value::Null},
                "usage": {
                    "input_tokens": usage.input,
                    "cache_read_input_tokens": usage.cache_read,
                    "output_tokens": usage.output,
                },
            }),
        );
        write_frame(out, "message_stop", &json!({"type": "message_stop"}));
    }
}

fn write_frame(out: &mut Vec<u8>, event: &str, data: &Value) {
    out.extend_from_slice(b"event: ");
    out.extend_from_slice(event.as_bytes());
    out.extend_from_slice(b"\ndata: ");
    serde_json::to_writer(&mut *out, data).expect("JSON values serialize");
    out.extend_from_slice(b"\n\n");
}

fn emit_error(out: &mut Vec<u8>, kind: &str, message: &str) {
    write_frame(
        out,
        "error",
        &json!({"type": "error", "error": {"type": kind, "message": message}}),
    );
}

#[derive(Deserialize)]
#[serde(bound(deserialize = "'de: 'a"))]
struct ChatChunk<'a> {
    #[serde(default)]
    choices: Option<Vec<Choice<'a>>>,
    #[serde(default)]
    usage: Option<ChatUsage>,
    #[serde(default)]
    error: Option<Value>,
}

#[derive(Deserialize)]
#[serde(bound(deserialize = "'de: 'a"))]
struct Choice<'a> {
    #[serde(default)]
    delta: Option<Delta<'a>>,
    #[serde(default, borrow)]
    finish_reason: Option<Cow<'a, str>>,
}

#[derive(Deserialize, Default)]
#[serde(bound(deserialize = "'de: 'a"))]
struct Delta<'a> {
    #[serde(default, borrow)]
    content: Option<Cow<'a, str>>,
    #[serde(default, borrow)]
    reasoning_content: Option<Cow<'a, str>>,
    #[serde(default, borrow)]
    reasoning: Option<Cow<'a, str>>,
    #[serde(default)]
    tool_calls: Option<Vec<ToolCallDelta<'a>>>,
}

#[derive(Deserialize)]
#[serde(bound(deserialize = "'de: 'a"))]
struct ToolCallDelta<'a> {
    #[serde(default)]
    index: Option<usize>,
    #[serde(default, borrow)]
    id: Option<Cow<'a, str>>,
    #[serde(default)]
    function: Option<FunctionDelta<'a>>,
}

#[derive(Deserialize)]
#[serde(bound(deserialize = "'de: 'a"))]
struct FunctionDelta<'a> {
    #[serde(default, borrow)]
    name: Option<Cow<'a, str>>,
    #[serde(default, borrow)]
    arguments: Option<Cow<'a, str>>,
}

#[derive(Deserialize, Clone, Copy, Default)]
struct ChatUsage {
    #[serde(default)]
    prompt_tokens: Option<u64>,
    #[serde(default)]
    completion_tokens: Option<u64>,
    #[serde(default)]
    prompt_tokens_details: Option<PromptTokensDetails>,
}

#[derive(Deserialize, Clone, Copy, Default)]
struct PromptTokensDetails {
    #[serde(default)]
    cached_tokens: Option<u64>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::anthropic::request::{to_chat, OutputLimit};

    const TEXT: &str = concat!(
        r#"data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"},"finish_reason":null}]}"#,
        "\n\n",
        r#"data: {"choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":null}]}"#,
        "\n\n",
        r#"data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}"#,
        "\n\n",
        r#"data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":4}}}"#,
        "\n\n",
        "data: [DONE]\n\n",
    );

    fn frames(bytes: &[u8]) -> Vec<(String, Value)> {
        let text = std::str::from_utf8(bytes).expect("UTF-8 SSE");
        text.split("\n\n")
            .filter(|frame| !frame.is_empty())
            .map(|frame| {
                let mut lines = frame.lines();
                let event = lines
                    .next()
                    .and_then(|line| line.strip_prefix("event: "))
                    .expect("event line")
                    .to_owned();
                let data = lines
                    .next()
                    .and_then(|line| line.strip_prefix("data: "))
                    .expect("data line");
                (event, serde_json::from_str(data).expect("event JSON"))
            })
            .collect()
    }

    fn transcode_with(chunks: &[&[u8]], tool_names: ToolNames) -> Bytes {
        let mut transcoder = Transcoder::with_id("called-model", tool_names, "msg_test".into());
        let mut out = Vec::new();
        for chunk in chunks {
            out.extend_from_slice(&transcoder.push(chunk));
        }
        out.extend_from_slice(&transcoder.finish(None));
        Bytes::from(out)
    }

    fn transcode(stream: &str) -> Bytes {
        transcode_with(&[stream.as_bytes()], ToolNames::default())
    }

    #[test]
    fn text_stream_emits_the_anthropic_sequence() {
        let frames = frames(&transcode(TEXT));
        let events: Vec<&str> = frames.iter().map(|(event, _)| event.as_str()).collect();
        assert_eq!(
            events,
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
        let start = &frames[0].1;
        assert_eq!(start["message"]["id"], "msg_test");
        assert_eq!(start["message"]["model"], "called-model");
        assert_eq!(start["message"]["content"], json!([]));
        assert_eq!(start["message"]["usage"]["input_tokens"], 0);
        assert_eq!(start["message"]["usage"]["output_tokens"], 0);
        assert_eq!(frames[2].1["content_block"]["type"], "text");
        assert_eq!(frames[2].1["index"], 0);
        assert_eq!(frames[3].1["delta"]["text"], "Hel");
        assert_eq!(frames[4].1["delta"]["text"], "lo");
        assert_eq!(frames[5].1["type"], "content_block_stop");
        assert_eq!(frames[5].1["index"], 0);
        let delta = &frames[6].1;
        assert_eq!(delta["delta"]["stop_reason"], "end_turn");
        assert!(delta["delta"]["stop_sequence"].is_null());
        assert_eq!(delta["usage"]["input_tokens"], 6);
        assert_eq!(delta["usage"]["cache_read_input_tokens"], 4);
        assert_eq!(delta["usage"]["output_tokens"], 2);
        assert_eq!(frames[7].1["type"], "message_stop");
    }

    #[test]
    fn output_is_identical_at_every_split() {
        let whole = transcode(TEXT);
        let bytes = TEXT.as_bytes();
        let one_byte: Vec<&[u8]> = bytes.chunks(1).collect();
        assert_eq!(whole, transcode_with(&one_byte, ToolNames::default()));

        let mut rng = fastrand::Rng::with_seed(7);
        let mut chunks = Vec::new();
        let mut at = 0;
        while at < bytes.len() {
            let len = rng.usize(1..=9).min(bytes.len() - at);
            chunks.push(&bytes[at..at + len]);
            at += len;
        }
        assert_eq!(whole, transcode_with(&chunks, ToolNames::default()));
    }

    #[test]
    fn crlf_is_equivalent() {
        let crlf = TEXT.replace('\n', "\r\n");
        assert_eq!(transcode(TEXT), transcode(&crlf));
    }

    #[test]
    fn event_lines_are_ignored() {
        let stream = concat!(
            "event: message\n",
            r#"data: {"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":"stop"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let frames = frames(&transcode(stream));
        assert_eq!(frames[0].0, "message_start");
        assert_eq!(frames[3].0, "content_block_delta");
        assert_eq!(frames[3].1["delta"]["text"], "x");
    }

    #[test]
    fn escaped_content_is_unescaped() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"content":"line\nnext \u0041"},"finish_reason":"stop"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let frames = frames(&transcode(stream));
        assert_eq!(frames[3].1["delta"]["text"], "line\nnext A");
    }

    #[test]
    fn null_delta_fields_are_tolerated() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":null,"content":"x"},"finish_reason":"stop"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let parsed = frames(&transcode(stream));
        assert_eq!(parsed[3].1["delta"]["text"], "x");
        assert_eq!(parsed.last().unwrap().0, "message_stop");

        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":null,"finish_reason":"stop"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let parsed = frames(&transcode(stream));
        assert_eq!(parsed.last().unwrap().0, "message_stop");
    }

    #[test]
    fn thinking_closes_with_an_empty_signature_before_text() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"reasoning_content":"think"},"finish_reason":null}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{"content":"answer"},"finish_reason":null}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":4}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let frames = frames(&transcode(stream));
        let events: Vec<&str> = frames.iter().map(|(event, _)| event.as_str()).collect();
        assert_eq!(
            events,
            [
                "message_start",
                "ping",
                "content_block_start",
                "content_block_delta",
                "content_block_delta",
                "content_block_stop",
                "content_block_start",
                "content_block_delta",
                "content_block_stop",
                "message_delta",
                "message_stop",
            ]
        );
        assert_eq!(frames[2].1["content_block"]["type"], "thinking");
        assert_eq!(frames[3].1["delta"]["thinking"], "think");
        assert_eq!(frames[4].1["delta"]["type"], "signature_delta");
        assert_eq!(frames[4].1["delta"]["signature"], "");
        assert_eq!(frames[5].1["type"], "content_block_stop");
        assert_eq!(frames[5].1["index"], 0);
        assert_eq!(frames[6].1["content_block"]["type"], "text");
        assert_eq!(frames[6].1["index"], 1);
    }

    #[test]
    fn tool_arguments_become_input_json_deltas() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"toolu_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\":"}}]}}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\"Paris\"}"}}]}}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":6}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let frames = frames(&transcode(stream));
        let events: Vec<&str> = frames.iter().map(|(event, _)| event.as_str()).collect();
        assert_eq!(
            events,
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
        let start = &frames[2].1["content_block"];
        assert_eq!(start["type"], "tool_use");
        assert_eq!(start["id"], "toolu_1");
        assert_eq!(start["name"], "get_weather");
        assert_eq!(start["input"], json!({}));
        assert_eq!(frames[3].1["delta"]["partial_json"], "{\"city\":");
        assert_eq!(frames[4].1["delta"]["partial_json"], "\"Paris\"}");
        assert_eq!(frames[5].1["index"], 0);
        assert_eq!(frames[6].1["delta"]["stop_reason"], "tool_use");
    }

    #[test]
    fn text_then_tool_closes_the_text_block() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"content":"thinking out loud"},"finish_reason":null}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t","type":"function","function":{"name":"n","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let frames = frames(&transcode(stream));
        let starts: Vec<&Value> = frames
            .iter()
            .filter_map(|(event, value)| (event.as_str() == "content_block_start").then_some(value))
            .collect();
        assert_eq!(starts.len(), 2);
        assert_eq!(starts[0]["content_block"]["type"], "text");
        assert_eq!(starts[0]["index"], 0);
        assert_eq!(starts[1]["content_block"]["type"], "tool_use");
        assert_eq!(starts[1]["index"], 1);
        let stops: Vec<&Value> = frames
            .iter()
            .filter_map(|(event, value)| (event.as_str() == "content_block_stop").then_some(value))
            .collect();
        assert_eq!(stops.len(), 2);
        assert_eq!(stops[0]["index"], 0);
        assert_eq!(stops[1]["index"], 1);
    }

    #[test]
    fn parallel_tool_calls_get_sequential_blocks() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t0","type":"function","function":{"name":"first","arguments":"{\"a\":1}"}}]}}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":1,"id":"t1","type":"function","function":{"name":"second","arguments":"{\"b\":2}"}}]}}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let frames = frames(&transcode(stream));
        let starts: Vec<&Value> = frames
            .iter()
            .filter_map(|(event, value)| (event.as_str() == "content_block_start").then_some(value))
            .collect();
        assert_eq!(starts.len(), 2);
        assert_eq!(starts[0]["index"], 0);
        assert_eq!(starts[0]["content_block"]["name"], "first");
        assert_eq!(starts[1]["index"], 1);
        assert_eq!(starts[1]["content_block"]["name"], "second");
        let stops: Vec<&Value> = frames
            .iter()
            .filter_map(|(event, value)| (event.as_str() == "content_block_stop").then_some(value))
            .collect();
        assert_eq!(stops.len(), 2);
        assert_eq!(stops[0]["index"], 0);
        assert_eq!(stops[1]["index"], 1);
    }

    #[test]
    fn whole_calls_without_an_index_get_their_own_blocks() {
        for index in ["", r#""index":0,"#] {
            let first = format!(
                r#"data: {{"choices":[{{"index":0,"delta":{{"tool_calls":[{{{index}"id":"t0","type":"function","function":{{"name":"first","arguments":"{{\"a\":1}}"}}}}]}}}}]}}"#
            );
            let second = format!(
                r#"data: {{"choices":[{{"index":0,"delta":{{"tool_calls":[{{{index}"id":"t1","type":"function","function":{{"name":"second","arguments":"{{\"b\":2}}"}}}}]}}}}]}}"#
            );
            let finish =
                r#"data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}"#;
            let stream = format!("{first}\n\n{second}\n\n{finish}\n\ndata: [DONE]\n\n");
            let frames = frames(&transcode(&stream));
            let starts: Vec<&Value> = frames
                .iter()
                .filter_map(|(event, value)| {
                    (event.as_str() == "content_block_start").then_some(value)
                })
                .collect();
            assert_eq!(starts.len(), 2, "{index}");
            assert_eq!(starts[0]["content_block"]["id"], "t0");
            assert_eq!(starts[1]["content_block"]["id"], "t1");
            let deltas: Vec<&Value> = frames
                .iter()
                .filter(|(event, _)| event.as_str() == "content_block_delta")
                .map(|(_, value)| &value["delta"]["partial_json"])
                .collect();
            assert_eq!(deltas, [r#"{"a":1}"#, r#"{"b":2}"#]);
            assert_eq!(frames.last().unwrap().0, "message_stop");
        }
    }

    #[test]
    fn interleaved_tool_arguments_end_the_stream() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t0","type":"function","function":{"name":"first","arguments":""}}]}}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":1,"id":"t1","type":"function","function":{"name":"second","arguments":""}}]}}]}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{}"}}]}}]}"#,
            "\n\n",
        );
        let frames = frames(&transcode(stream));
        let last = frames.last().unwrap();
        assert_eq!(last.0, "error");
        assert_eq!(last.1["error"]["type"], "api_error");
        assert_eq!(
            last.1["error"]["message"],
            "interleaved tool call arguments are not supported"
        );
        assert!(frames.iter().all(|(event, _)| event != "message_stop"));
    }

    #[test]
    fn an_upstream_error_chunk_before_the_start_is_the_only_event() {
        let mut transcoder = Transcoder::with_id("called", ToolNames::default(), "msg_test".into());
        let mut output = transcoder
            .push(br#"data: {"error":{"message":"boom","type":"server_error"}}"#)
            .to_vec();
        output.extend_from_slice(&transcoder.finish(None));
        let frames = frames(&output);
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].0, "error");
        assert_eq!(frames[0].1["error"]["type"], "api_error");
        assert_eq!(frames[0].1["error"]["message"], "boom");
    }

    #[test]
    fn a_clean_close_without_a_finish_reason_is_an_error() {
        let mut transcoder = Transcoder::with_id("called", ToolNames::default(), "msg_test".into());
        let mut output = transcoder
            .push(br#"data: {"choices":[{"index":0,"delta":{"content":"x"}}]}"#)
            .to_vec();
        output.extend_from_slice(&transcoder.finish(None));
        let frames = frames(&output);
        let last = frames.last().unwrap();
        assert_eq!(last.0, "error");
        assert_eq!(last.1["error"]["type"], "api_error");
        assert_eq!(
            last.1["error"]["message"],
            "upstream stream ended before completion"
        );
        assert!(frames.iter().any(|(event, _)| event == "message_start"));
    }

    #[test]
    fn a_failure_ends_with_its_error_type() {
        for (failure, kind) in [
            (StreamFailure::Api("boom".into()), "api_error"),
            (StreamFailure::Timeout("slow".into()), "timeout_error"),
        ] {
            let mut transcoder =
                Transcoder::with_id("called", ToolNames::default(), "msg_test".into());
            let mut output = transcoder
                .push(br#"data: {"choices":[{"index":0,"delta":{"content":"x"}}]}"#)
                .to_vec();
            output.extend_from_slice(&transcoder.finish(Some(failure)));
            let frames = frames(&output);
            let last = frames.last().unwrap();
            assert_eq!(last.0, "error");
            assert_eq!(last.1["error"]["type"], kind);
        }
    }

    #[test]
    fn a_finish_reason_without_a_usage_chunk_still_closes_the_message() {
        let mut transcoder = Transcoder::with_id("called", ToolNames::default(), "msg_test".into());
        let mut output = transcoder
            .push(br#"data: {"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":"length"}]}"#)
            .to_vec();
        output.extend_from_slice(&transcoder.finish(None));
        let frames = frames(&output);
        let delta = &frames[frames.len() - 2].1;
        assert_eq!(delta["delta"]["stop_reason"], "max_tokens");
        assert_eq!(delta["usage"]["input_tokens"], 0);
        assert_eq!(delta["usage"]["output_tokens"], 0);
        assert_eq!(frames.last().unwrap().0, "message_stop");
    }

    #[test]
    fn usage_before_the_finish_reason_is_not_final() {
        let stream = concat!(
            r#"data: {"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":null}]}"#,
            "\n\n",
            r#"data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":7}}"#,
            "\n\n",
            r#"data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}"#,
            "\n\n",
            "data: [DONE]\n\n",
        );
        let frames = frames(&transcode(stream));
        let delta = &frames[frames.len() - 2].1;
        assert_eq!(delta["delta"]["stop_reason"], "end_turn");
        assert_eq!(delta["usage"]["input_tokens"], 0);
        assert_eq!(delta["usage"]["output_tokens"], 0);
        assert_eq!(frames.last().unwrap().0, "message_stop");
    }

    #[test]
    fn truncated_tool_names_are_restored_in_tool_use_blocks() {
        let long = "a".repeat(80);
        let request = format!(
            r#"{{"max_tokens": 10, "messages": [], "tools": [{{"name": "{long}", "input_schema": {{}}}}]}}"#
        );
        let translated =
            to_chat(request.as_bytes(), b"\"up\"", OutputLimit::MaxTokens).expect("request");
        let chat: Value = serde_json::from_slice(&translated.body).expect("chat body");
        let truncated = chat["tools"][0]["function"]["name"].as_str().unwrap();
        let stream = format!(
            r#"data: {{"choices":[{{"index":0,"delta":{{"tool_calls":[{{"index":0,"id":"toolu_1","type":"function","function":{{"name":"{truncated}","arguments":""}}}}]}},"finish_reason":"tool_calls"}}]}}"#
        );
        let output = transcode_with(&[stream.as_bytes()], translated.tool_names);
        let frames = frames(&output);
        let start = frames
            .iter()
            .find(|(event, _)| event == "content_block_start")
            .unwrap();
        assert_eq!(start.1["content_block"]["name"], long.as_str());
    }

    #[test]
    fn a_tool_call_without_a_name_is_an_error() {
        let frames = frames(&transcode(
            r#"data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"t","function":{"arguments":"{}"}}]}}]}"#,
        ));
        let last = frames.last().unwrap();
        assert_eq!(last.0, "error");
        assert_eq!(last.1["error"]["message"], "upstream tool call has no name");
    }

    #[test]
    fn done_without_a_finish_reason_is_an_error() {
        let frames = frames(&transcode("data: [DONE]\n\n"));
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].0, "error");
        assert_eq!(
            frames[0].1["error"]["message"],
            "upstream stream ended before completion"
        );
    }

    #[test]
    fn an_empty_stream_is_an_error() {
        let frames = frames(&transcode(""));
        assert_eq!(frames.len(), 1);
        assert_eq!(frames[0].0, "error");
        assert_eq!(frames[0].1["error"]["type"], "api_error");
    }
}
