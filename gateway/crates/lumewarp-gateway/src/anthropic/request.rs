//! Anthropic Messages request body → OpenAI chat completions body.
//!
//! The caller (`proxy.rs`) runs this after authorization, grants, rate limits,
//! budgets and guardrails, once per upstream attempt, so the upstream model
//! name can change between attempts. Nothing here buffers or inspects a
//! response.
//!
//! Translation follows the plan's rule: fields that only change the quality
//! of the request are dropped and counted (`Translated::dropped`), while a
//! field whose meaning cannot be preserved makes the request invalid
//! (`Invalid`, rendered as a 400 `invalid_request_error` naming the field).

use std::collections::HashMap;
use std::fmt;

use bytes::Bytes;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

/// OpenAI's tool name limit, in bytes.
const TOOL_NAME_MAX: usize = 64;
/// Original-name bytes kept by truncation: 55 + `_` + 8 hex = 64.
const TOOL_NAME_PREFIX: usize = 55;

/// Top-level fields the gateway knows and drops, counted for the
/// `lumewarp_messages_dropped_fields_total` metric. Anything else is `other`.
const DROPPED_TOP_LEVEL: [&str; 9] = [
    "cache_control",
    "metadata",
    "context_management",
    "service_tier",
    "speed",
    "container",
    "diagnostics",
    "inference_geo",
    "top_k",
];

/// A request that cannot be translated. `message` names the offending field
/// and is safe to show the client as a 400 `invalid_request_error`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Invalid {
    pub message: String,
}

impl Invalid {
    fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
        }
    }

    fn field(field: &str, what: &str) -> Self {
        Self::new(format!("{field} {what}"))
    }
}

impl fmt::Display for Invalid {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for Invalid {}

/// The client's original tool names, keyed by the truncated name sent
/// upstream. `restore` is a no-op for names that fit.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ToolNames(HashMap<String, String>);

impl ToolNames {
    /// The caller's name for a tool the upstream answered with.
    pub fn restore<'a>(&'a self, name: &'a str) -> &'a str {
        self.0.get(name).map_or(name, String::as_str)
    }

    /// A deterministic name of at most [`TOOL_NAME_MAX`] bytes.
    fn truncate(&mut self, name: &str) -> String {
        if name.len() <= TOOL_NAME_MAX {
            return name.to_owned();
        }
        let mut end = TOOL_NAME_PREFIX;
        while end > 0 && !name.is_char_boundary(end) {
            end -= 1;
        }
        let hash = Sha256::digest(name.as_bytes());
        let short = format!("{}_{}", &name[..end], hex::encode(&hash[..4]));
        let _ = self.0.insert(short.clone(), name.to_owned());
        short
    }
}

/// A translated chat completions request.
#[derive(Debug)]
pub struct Translated {
    /// The chat completions request body.
    pub body: Bytes,
    /// Maps every truncated tool name back to the client's name.
    pub tool_names: ToolNames,
    /// Top-level Anthropic fields dropped from the body, deduplicated. Names
    /// come from the fixed allowlist, unknown fields as `"other"`.
    pub dropped: Vec<&'static str>,
}

/// Which chat field carries the Anthropic `max_tokens`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OutputLimit {
    /// `max_tokens`, understood by every OpenAI-compatible server.
    MaxTokens,
    /// `max_completion_tokens`: OpenAI itself, whose reasoning models refuse
    /// `max_tokens` and whose other chat models accept both.
    MaxCompletionTokens,
}

/// Translate an Anthropic Messages body into an OpenAI chat completions body.
///
/// `upstream_model_json` is the JSON string of the model to put in the body
/// (already quoted, e.g. `b"\"meta-llama/Llama-3\""`).
pub fn to_chat(
    body: &[u8],
    upstream_model_json: &[u8],
    limit: OutputLimit,
) -> Result<Translated, Invalid> {
    let parsed: Value = serde_json::from_slice(body)
        .map_err(|_| Invalid::field("body", "must be a JSON object"))?;
    let Value::Object(mut request) = parsed else {
        return Err(Invalid::field("body", "must be a JSON object"));
    };

    let upstream_model: Value = serde_json::from_slice(upstream_model_json)
        .map_err(|_| Invalid::new("model: the upstream model is not valid JSON"))?;
    if !upstream_model.is_string() {
        return Err(Invalid::new("model: the upstream model is not a string"));
    }

    let mut tool_names = ToolNames::default();

    let system = request.remove("system");
    let messages = request.remove("messages");
    let max_tokens = request.remove("max_tokens");
    let stream = request.remove("stream");
    let stop_sequences = request.remove("stop_sequences");
    let temperature = request.remove("temperature");
    let top_p = request.remove("top_p");
    let tools = request.remove("tools");
    let tool_choice = request.remove("tool_choice");
    let thinking = request.remove("thinking");
    let output_config = request.remove("output_config");
    let _ = request.remove("model");

    let mut dropped = Vec::new();
    for key in request.keys() {
        let name = DROPPED_TOP_LEVEL
            .iter()
            .copied()
            .find(|known| *known == key.as_str())
            .unwrap_or("other");
        if !dropped.contains(&name) {
            dropped.push(name);
        }
    }

    let max_tokens = max_tokens
        .and_then(|value| value.as_u64())
        .filter(|value| *value > 0)
        .ok_or_else(|| Invalid::field("max_tokens", "must be a positive integer"))?;
    let stream = match stream {
        None | Some(Value::Null) => false,
        Some(Value::Bool(stream)) => stream,
        Some(_) => return Err(Invalid::field("stream", "must be a boolean")),
    };

    let mut chat_messages = Vec::new();
    if let Some(system) = system {
        if let Some(text) = system_text(&system)? {
            chat_messages.push(json!({"role": "system", "content": text}));
        }
    }
    let messages = messages.ok_or_else(|| Invalid::field("messages", "is required"))?;
    let Value::Array(messages) = messages else {
        return Err(Invalid::field("messages", "must be an array"));
    };
    for (index, message) in messages.iter().enumerate() {
        convert_message(message, index, &mut tool_names, &mut chat_messages)?;
    }

    let mut chat = Map::new();
    chat.insert("model".into(), upstream_model);
    chat.insert("messages".into(), Value::Array(chat_messages));
    let limit_field = match limit {
        OutputLimit::MaxTokens => "max_tokens",
        OutputLimit::MaxCompletionTokens => "max_completion_tokens",
    };
    chat.insert(limit_field.into(), json!(max_tokens));

    if let Some(tools) = tools {
        let tools = convert_tools(&tools, &mut tool_names)?;
        if !tools.is_empty() {
            chat.insert("tools".into(), Value::Array(tools));
        }
    }
    if let Some(choice) = tool_choice {
        convert_tool_choice(&choice, &mut tool_names, &mut chat)?;
    }
    apply_reasoning(thinking, output_config, &mut chat)?;
    apply_sampling(stop_sequences, temperature, top_p, &mut chat)?;

    if stream {
        chat.insert("stream".into(), Value::Bool(true));
        chat.insert("stream_options".into(), json!({"include_usage": true}));
    }

    let body = serde_json::to_vec(&Value::Object(chat))
        .map_err(|_| Invalid::new("body: the translated request could not be encoded"))?;
    Ok(Translated {
        body: Bytes::from(body),
        tool_names,
        dropped,
    })
}

/// The top-level `system` field: a string or an array of text blocks.
fn system_text(system: &Value) -> Result<Option<String>, Invalid> {
    match system {
        Value::Null => Ok(None),
        Value::String(text) => {
            if text.is_empty() {
                Ok(None)
            } else {
                Ok(Some(text.clone()))
            }
        }
        Value::Array(blocks) => {
            let mut text = String::new();
            for block in blocks {
                let Some(block) = block.as_object() else {
                    return Err(Invalid::field("system", "blocks must be objects"));
                };
                match block.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        let Some(part) = block.get("text").and_then(Value::as_str) else {
                            return Err(Invalid::field("system.text", "must be a string"));
                        };
                        push_text(&mut text, part);
                    }
                    other => {
                        return Err(Invalid::new(format!(
                            "system block type {:?} is not supported",
                            other.unwrap_or("<missing>")
                        )));
                    }
                }
            }
            if text.is_empty() {
                Ok(None)
            } else {
                Ok(Some(text))
            }
        }
        _ => Err(Invalid::field(
            "system",
            "must be a string or an array of text blocks",
        )),
    }
}

fn convert_message(
    message: &Value,
    index: usize,
    names: &mut ToolNames,
    out: &mut Vec<Value>,
) -> Result<(), Invalid> {
    let Some(message) = message.as_object() else {
        return Err(Invalid::new(format!("messages[{index}] must be an object")));
    };
    let Some(role) = message.get("role").and_then(Value::as_str) else {
        return Err(Invalid::new(format!(
            "messages[{index}].role must be a string"
        )));
    };
    let Some(content) = message.get("content") else {
        return Err(Invalid::new(format!(
            "messages[{index}].content is required"
        )));
    };
    match role {
        "system" => {
            let text = plain_text(content, index)?;
            out.push(json!({"role": "system", "content": text}));
        }
        "user" => user_message(content, index, out)?,
        "assistant" => assistant_message(content, index, names, out)?,
        other => {
            return Err(Invalid::new(format!(
                "messages[{index}].role {other:?} is not supported"
            )));
        }
    }
    Ok(())
}

/// Content of a message that may only carry text (a system turn).
fn plain_text(content: &Value, index: usize) -> Result<String, Invalid> {
    match content {
        Value::String(text) => Ok(text.clone()),
        Value::Array(blocks) => {
            let mut text = String::new();
            for block in blocks {
                let Some(block) = block.as_object() else {
                    return Err(Invalid::new(format!(
                        "messages[{index}].content blocks must be objects"
                    )));
                };
                match block.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        let Some(part) = block.get("text").and_then(Value::as_str) else {
                            return Err(Invalid::new(format!(
                                "messages[{index}].content.text must be a string"
                            )));
                        };
                        push_text(&mut text, part);
                    }
                    other => {
                        return Err(Invalid::new(format!(
                            "messages[{index}].content block type {:?} is not supported in a system message",
                            other.unwrap_or("<missing>")
                        )));
                    }
                }
            }
            Ok(text)
        }
        _ => Err(Invalid::new(format!(
            "messages[{index}].content must be a string or an array of text blocks"
        ))),
    }
}

fn user_message(content: &Value, index: usize, out: &mut Vec<Value>) -> Result<(), Invalid> {
    match content {
        Value::String(text) => out.push(json!({"role": "user", "content": text})),
        Value::Array(blocks) => {
            let mut tool_messages = Vec::new();
            let mut text = String::new();
            let mut images = Vec::new();
            for block in blocks {
                let Some(block) = block.as_object() else {
                    return Err(Invalid::new(format!(
                        "messages[{index}].content blocks must be objects"
                    )));
                };
                match block.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        let Some(part) = block.get("text").and_then(Value::as_str) else {
                            return Err(Invalid::new(format!(
                                "messages[{index}].content.text must be a string"
                            )));
                        };
                        push_text(&mut text, part);
                    }
                    Some("image") => images.push(image_part(block, index)?),
                    Some("tool_result") => {
                        tool_messages.push(tool_result(block, index, &mut images)?)
                    }
                    Some("thinking" | "redacted_thinking") => {}
                    other => {
                        return Err(Invalid::new(format!(
                            "messages[{index}].content block type {:?} is not supported",
                            other.unwrap_or("<missing>")
                        )));
                    }
                }
            }
            let had_tools = !tool_messages.is_empty();
            out.extend(tool_messages);
            if images.is_empty() {
                if !text.is_empty() {
                    out.push(json!({"role": "user", "content": text}));
                } else if !had_tools {
                    out.push(json!({"role": "user", "content": ""}));
                }
            } else {
                let mut parts = Vec::new();
                if !text.is_empty() {
                    parts.push(json!({"type": "text", "text": text}));
                }
                parts.extend(images);
                out.push(json!({"role": "user", "content": parts}));
            }
        }
        _ => {
            return Err(Invalid::new(format!(
                "messages[{index}].content must be a string or an array of blocks"
            )));
        }
    }
    Ok(())
}

fn image_part(block: &Map<String, Value>, index: usize) -> Result<Value, Invalid> {
    let Some(source) = block.get("source").and_then(Value::as_object) else {
        return Err(Invalid::new(format!(
            "messages[{index}].content.image.source must be an object"
        )));
    };
    let Some(kind) = source.get("type").and_then(Value::as_str) else {
        return Err(Invalid::new(format!(
            "messages[{index}].content.image.source.type must be a string"
        )));
    };
    let url = match kind {
        "base64" => {
            let Some(media_type) = source.get("media_type").and_then(Value::as_str) else {
                return Err(Invalid::new(format!(
                    "messages[{index}].content.image.source.media_type must be a string"
                )));
            };
            let Some(data) = source.get("data").and_then(Value::as_str) else {
                return Err(Invalid::new(format!(
                    "messages[{index}].content.image.source.data must be a string"
                )));
            };
            format!("data:{media_type};base64,{data}")
        }
        "url" => {
            let Some(url) = source.get("url").and_then(Value::as_str) else {
                return Err(Invalid::new(format!(
                    "messages[{index}].content.image.source.url must be a string"
                )));
            };
            url.to_owned()
        }
        "file" => {
            return Err(Invalid::new(format!(
                "messages[{index}].content.image.source.type \"file\" is not supported"
            )));
        }
        other => {
            return Err(Invalid::new(format!(
                "messages[{index}].content.image.source.type {other:?} is not supported"
            )));
        }
    };
    Ok(json!({"type": "image_url", "image_url": {"url": url}}))
}

/// Appends one text block, separated from the previous one by a blank line so
/// adjacent blocks (a system reminder, then the prompt) do not run together.
fn push_text(text: &mut String, part: &str) {
    if !text.is_empty() && !part.is_empty() {
        text.push_str("\n\n");
    }
    text.push_str(part);
}

/// A `tool_result` as a `role:"tool"` message. Chat tool messages carry text
/// only, so image parts (a screenshot a tool read) move to `images`, which
/// the caller sends in the user message that follows the tool messages.
fn tool_result(
    block: &Map<String, Value>,
    index: usize,
    images: &mut Vec<Value>,
) -> Result<Value, Invalid> {
    let Some(id) = block.get("tool_use_id").and_then(Value::as_str) else {
        return Err(Invalid::new(format!(
            "messages[{index}].content.tool_result.tool_use_id must be a string"
        )));
    };
    let content = match block.get("content") {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(text)) => text.clone(),
        Some(Value::Array(blocks)) => {
            let mut text = String::new();
            for part in blocks {
                let Some(part) = part.as_object() else {
                    return Err(Invalid::new(format!(
                        "messages[{index}].content.tool_result.content blocks must be objects"
                    )));
                };
                match part.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        let Some(part) = part.get("text").and_then(Value::as_str) else {
                            return Err(Invalid::new(format!(
                                "messages[{index}].content.tool_result.content.text must be a string"
                            )));
                        };
                        push_text(&mut text, part);
                    }
                    Some("image") => images.push(image_part(part, index)?),
                    other => {
                        return Err(Invalid::new(format!(
                            "messages[{index}].content.tool_result.content block type {:?} is not supported",
                            other.unwrap_or("<missing>")
                        )));
                    }
                }
            }
            text
        }
        Some(_) => {
            return Err(Invalid::new(format!(
                "messages[{index}].content.tool_result.content must be a string or an array of blocks"
            )));
        }
    };
    Ok(json!({"role": "tool", "tool_call_id": id, "content": content}))
}

fn assistant_message(
    content: &Value,
    index: usize,
    names: &mut ToolNames,
    out: &mut Vec<Value>,
) -> Result<(), Invalid> {
    match content {
        Value::String(text) => out.push(json!({"role": "assistant", "content": text})),
        Value::Array(blocks) => {
            let mut text = String::new();
            let mut calls = Vec::new();
            for block in blocks {
                let Some(block) = block.as_object() else {
                    return Err(Invalid::new(format!(
                        "messages[{index}].content blocks must be objects"
                    )));
                };
                match block.get("type").and_then(Value::as_str) {
                    Some("text") => {
                        let Some(part) = block.get("text").and_then(Value::as_str) else {
                            return Err(Invalid::new(format!(
                                "messages[{index}].content.text must be a string"
                            )));
                        };
                        push_text(&mut text, part);
                    }
                    Some("tool_use") => calls.push(tool_call(block, index, names)?),
                    Some("thinking" | "redacted_thinking") => {}
                    other => {
                        return Err(Invalid::new(format!(
                            "messages[{index}].content block type {:?} is not supported in an assistant message",
                            other.unwrap_or("<missing>")
                        )));
                    }
                }
            }
            let content = if text.is_empty() && !calls.is_empty() {
                Value::Null
            } else {
                Value::String(text)
            };
            let mut message = Map::new();
            message.insert("role".into(), Value::String("assistant".into()));
            message.insert("content".into(), content);
            if !calls.is_empty() {
                message.insert("tool_calls".into(), Value::Array(calls));
            }
            out.push(Value::Object(message));
        }
        _ => {
            return Err(Invalid::new(format!(
                "messages[{index}].content must be a string or an array of blocks"
            )));
        }
    }
    Ok(())
}

fn tool_call(
    block: &Map<String, Value>,
    index: usize,
    names: &mut ToolNames,
) -> Result<Value, Invalid> {
    let Some(id) = block.get("id").and_then(Value::as_str) else {
        return Err(Invalid::new(format!(
            "messages[{index}].content.tool_use.id must be a string"
        )));
    };
    let Some(name) = block.get("name").and_then(Value::as_str) else {
        return Err(Invalid::new(format!(
            "messages[{index}].content.tool_use.name must be a string"
        )));
    };
    let arguments = match block.get("input") {
        None | Some(Value::Null) => "{}".to_owned(),
        Some(input) => serde_json::to_string(input).map_err(|_| {
            Invalid::new(format!(
                "messages[{index}].content.tool_use.input could not be encoded"
            ))
        })?,
    };
    let name = names.truncate(name);
    Ok(json!({
        "id": id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }))
}

fn convert_tools(tools: &Value, names: &mut ToolNames) -> Result<Vec<Value>, Invalid> {
    let Value::Array(tools) = tools else {
        return Err(Invalid::field("tools", "must be an array"));
    };
    let mut out = Vec::with_capacity(tools.len());
    for (index, tool) in tools.iter().enumerate() {
        let Some(tool) = tool.as_object() else {
            return Err(Invalid::new(format!("tools[{index}] must be an object")));
        };
        match tool.get("type").and_then(Value::as_str) {
            None | Some("custom") => {}
            Some(other) => {
                return Err(Invalid::new(format!(
                    "tools[{index}].type {other:?} is not supported"
                )));
            }
        }
        let Some(name) = tool.get("name").and_then(Value::as_str) else {
            return Err(Invalid::new(format!(
                "tools[{index}].name must be a string"
            )));
        };
        let mut function = Map::new();
        function.insert("name".into(), Value::String(names.truncate(name)));
        match tool.get("description") {
            None | Some(Value::Null) => {}
            Some(Value::String(description)) => {
                function.insert("description".into(), Value::String(description.clone()));
            }
            Some(_) => {
                return Err(Invalid::new(format!(
                    "tools[{index}].description must be a string"
                )));
            }
        }
        let parameters = match tool.get("input_schema") {
            None | Some(Value::Null) => json!({"type": "object", "properties": {}}),
            Some(schema) if schema.is_object() => schema.clone(),
            Some(_) => {
                return Err(Invalid::new(format!(
                    "tools[{index}].input_schema must be an object"
                )));
            }
        };
        function.insert("parameters".into(), parameters);
        if let Some(strict) = tool.get("strict") {
            if !strict.is_boolean() {
                return Err(Invalid::new(format!(
                    "tools[{index}].strict must be a boolean"
                )));
            }
            function.insert("strict".into(), strict.clone());
        }
        out.push(json!({"type": "function", "function": Value::Object(function)}));
    }
    Ok(out)
}

fn convert_tool_choice(
    choice: &Value,
    names: &mut ToolNames,
    chat: &mut Map<String, Value>,
) -> Result<(), Invalid> {
    let Some(choice) = choice.as_object() else {
        return Err(Invalid::field("tool_choice", "must be an object"));
    };
    let Some(kind) = choice.get("type").and_then(Value::as_str) else {
        return Err(Invalid::field("tool_choice.type", "must be a string"));
    };
    let value = match kind {
        "auto" => json!("auto"),
        "any" => json!("required"),
        "none" => json!("none"),
        "tool" => {
            let Some(name) = choice.get("name").and_then(Value::as_str) else {
                return Err(Invalid::field("tool_choice.name", "must be a string"));
            };
            json!({"type": "function", "function": {"name": names.truncate(name)}})
        }
        other => {
            return Err(Invalid::new(format!(
                "tool_choice.type {other:?} is not supported"
            )));
        }
    };
    chat.insert("tool_choice".into(), value);
    if choice
        .get("disable_parallel_tool_use")
        .and_then(Value::as_bool)
        == Some(true)
    {
        chat.insert("parallel_tool_calls".into(), Value::Bool(false));
    }
    Ok(())
}

/// `output_config.effort`, falling back to the enabled thinking budget, plus
/// `output_config.format`.
fn apply_reasoning(
    thinking: Option<Value>,
    output_config: Option<Value>,
    chat: &mut Map<String, Value>,
) -> Result<(), Invalid> {
    let mut effort = None;
    let mut format = None;
    if let Some(config) = output_config {
        let Some(config) = config.as_object() else {
            return Err(Invalid::field("output_config", "must be an object"));
        };
        if let Some(value) = config.get("effort") {
            let Some(value) = value.as_str() else {
                return Err(Invalid::field("output_config.effort", "must be a string"));
            };
            effort = Some(json!(map_effort(value)));
        }
        if let Some(value) = config.get("format") {
            let Some(value) = value.as_object() else {
                return Err(Invalid::field("output_config.format", "must be an object"));
            };
            if value.get("type").and_then(Value::as_str) != Some("json_schema") {
                return Err(Invalid::field(
                    "output_config.format.type",
                    "must be \"json_schema\"",
                ));
            }
            let Some(schema) = value.get("schema") else {
                return Err(Invalid::field("output_config.format.schema", "is required"));
            };
            format = Some(json!({
                "type": "json_schema",
                "json_schema": {"name": "output", "schema": schema},
            }));
        }
    }
    if effort.is_none() {
        if let Some(thinking) = thinking {
            let Some(thinking) = thinking.as_object() else {
                return Err(Invalid::field("thinking", "must be an object"));
            };
            if thinking.get("type").and_then(Value::as_str) == Some("enabled") {
                if let Some(budget) = thinking.get("budget_tokens").and_then(Value::as_u64) {
                    effort = Some(json!(match budget {
                        0..=2047 => "low",
                        2048..=4095 => "medium",
                        _ => "high",
                    }));
                }
            }
        }
    }
    if let Some(effort) = effort {
        chat.insert("reasoning_effort".into(), effort);
    }
    if let Some(format) = format {
        chat.insert("response_format".into(), format);
    }
    Ok(())
}

fn map_effort(effort: &str) -> &str {
    match effort {
        "minimal" => "low",
        "xhigh" | "max" => "high",
        other => other,
    }
}

fn apply_sampling(
    stop_sequences: Option<Value>,
    temperature: Option<Value>,
    top_p: Option<Value>,
    chat: &mut Map<String, Value>,
) -> Result<(), Invalid> {
    if let Some(stop) = stop_sequences {
        if !stop.is_null() {
            let Value::Array(sequences) = stop else {
                return Err(Invalid::field("stop_sequences", "must be an array"));
            };
            for sequence in &sequences {
                if !sequence.is_string() {
                    return Err(Invalid::field(
                        "stop_sequences",
                        "must contain only strings",
                    ));
                }
            }
            if !sequences.is_empty() {
                chat.insert("stop".into(), Value::Array(sequences));
            }
        }
    }
    for (field, value) in [("temperature", temperature), ("top_p", top_p)] {
        if let Some(value) = value {
            if value.is_null() {
                continue;
            }
            if !value.is_number() {
                return Err(Invalid::new(format!("{field} must be a number")));
            }
            chat.insert(field.into(), value);
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chat(body: &str) -> (Value, ToolNames, Vec<&'static str>) {
        let translated =
            to_chat(body.as_bytes(), b"\"upstream\"", OutputLimit::MaxTokens).expect("translation");
        let value: Value =
            serde_json::from_slice(&translated.body).expect("translated body is JSON");
        (value, translated.tool_names, translated.dropped)
    }

    fn error(body: &str) -> String {
        to_chat(body.as_bytes(), b"\"upstream\"", OutputLimit::MaxTokens)
            .expect_err("invalid request")
            .message
    }

    #[test]
    fn system_and_messages_become_chat() {
        let (value, names, dropped) = chat(
            r#"{
                "model": "client-model",
                "max_tokens": 128,
                "system": "You are helpful.",
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"},
                    {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}
                ]
            }"#,
        );
        assert_eq!(value["model"], "upstream");
        assert_eq!(value["max_tokens"], 128);
        assert_eq!(value["messages"][0]["role"], "system");
        assert_eq!(value["messages"][0]["content"], "You are helpful.");
        assert_eq!(value["messages"][1]["content"], "hi");
        assert_eq!(value["messages"][2]["content"], "hello");
        assert_eq!(value["messages"][3]["content"], "a\n\nb");
        assert!(value.get("stream").is_none());
        assert!(value.get("stream_options").is_none());
        assert_eq!(names.restore("short"), "short");
        assert!(dropped.is_empty());
    }

    #[test]
    fn system_blocks_concatenate_and_mid_conversation_system_stays() {
        let (value, _, _) = chat(
            r#"{
                "max_tokens": 10,
                "system": [
                    {"type": "text", "text": "one", "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "two"}
                ],
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "system", "content": [{"type": "text", "text": "mid"}]},
                    {"role": "assistant", "content": "ok"}
                ]
            }"#,
        );
        assert_eq!(value["messages"][0]["content"], "one\n\ntwo");
        assert_eq!(value["messages"][1]["role"], "user");
        assert_eq!(value["messages"][2]["role"], "system");
        assert_eq!(value["messages"][2]["content"], "mid");
        assert_eq!(value["messages"][3]["role"], "assistant");
    }

    #[test]
    fn images_become_image_urls() {
        let (value, _, _) = chat(
            r#"{
                "max_tokens": 10,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": "look"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA", "cache_control": {"type": "ephemeral"}}},
                    {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
                ]}]
            }"#,
        );
        let content = value["messages"][0]["content"].as_array().unwrap();
        assert_eq!(content.len(), 3);
        assert_eq!(content[0]["type"], "text");
        assert_eq!(content[0]["text"], "look");
        assert_eq!(content[1]["image_url"]["url"], "data:image/png;base64,AAAA");
        assert_eq!(content[2]["image_url"]["url"], "https://example.com/a.png");
    }

    #[test]
    fn tool_use_and_tool_result_translate_in_order() {
        let (value, _, _) = chat(
            r#"{
                "max_tokens": 10,
                "messages": [
                    {"role": "assistant", "content": [
                        {"type": "text", "text": "let me check"},
                        {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Paris"}}
                    ]},
                    {"role": "user", "content": [
                        {"type": "text", "text": "thanks"},
                        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "sunny", "is_error": false}
                    ]}
                ]
            }"#,
        );
        assert_eq!(value["messages"][0]["content"], "let me check");
        let call = &value["messages"][0]["tool_calls"][0];
        assert_eq!(call["id"], "toolu_1");
        assert_eq!(call["type"], "function");
        assert_eq!(call["function"]["name"], "get_weather");
        let arguments: Value =
            serde_json::from_str(call["function"]["arguments"].as_str().unwrap()).unwrap();
        assert_eq!(arguments["city"], "Paris");
        assert_eq!(value["messages"][1]["role"], "tool");
        assert_eq!(value["messages"][1]["tool_call_id"], "toolu_1");
        assert_eq!(value["messages"][1]["content"], "sunny");
        assert!(value["messages"][1].get("is_error").is_none());
        assert_eq!(value["messages"][2]["role"], "user");
        assert_eq!(value["messages"][2]["content"], "thanks");
    }

    #[test]
    fn tool_result_text_blocks_join_and_images_follow_as_a_user_message() {
        let (value, _, _) = chat(
            r#"{"max_tokens": 10, "messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": [
                    {"type": "text", "text": "a"}, {"type": "text", "text": "b"}
                ]}
            ]}]}"#,
        );
        assert_eq!(value["messages"].as_array().unwrap().len(), 1);
        assert_eq!(value["messages"][0]["content"], "a\n\nb");

        // Claude Code's Read tool returns a screenshot inside tool_result.
        let (value, _, _) = chat(
            r#"{"max_tokens": 10, "messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": [
                    {"type": "text", "text": "shot"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}}
                ]},
                {"type": "text", "text": "what is it?"}
            ]}]}"#,
        );
        let messages = value["messages"].as_array().unwrap();
        assert_eq!(messages.len(), 2);
        assert_eq!(messages[0]["role"], "tool");
        assert_eq!(messages[0]["content"], "shot");
        assert_eq!(messages[1]["role"], "user");
        assert_eq!(messages[1]["content"][0]["text"], "what is it?");
        assert_eq!(
            messages[1]["content"][1]["image_url"]["url"],
            "data:image/png;base64,x"
        );

        let message = error(
            r#"{"max_tokens": 10, "messages": [{"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": [
                    {"type": "document", "source": {}}
                ]}
            ]}]}"#,
        );
        assert!(message.contains("tool_result"), "{message}");
    }

    #[test]
    fn openai_upstreams_get_max_completion_tokens() {
        let translated = to_chat(
            br#"{"max_tokens": 64, "messages": []}"#,
            b"\"up\"",
            OutputLimit::MaxCompletionTokens,
        )
        .expect("translation");
        let value: Value = serde_json::from_slice(&translated.body).unwrap();
        assert_eq!(value["max_completion_tokens"], 64);
        assert!(value.get("max_tokens").is_none());
    }

    #[test]
    fn history_thinking_is_dropped() {
        let (value, _, _) = chat(
            r#"{
                "max_tokens": 10,
                "messages": [
                    {"role": "assistant", "content": [
                        {"type": "thinking", "thinking": "hmm", "signature": "x"},
                        {"type": "text", "text": "answer"}
                    ]},
                    {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "secret"}]}
                ]
            }"#,
        );
        assert_eq!(value["messages"][0]["content"], "answer");
        assert!(value["messages"][0].get("thinking").is_none());
        assert_eq!(value["messages"][1]["content"], "");
    }

    #[test]
    fn custom_tools_translate_and_server_tools_are_rejected() {
        let (value, _, _) = chat(
            r#"{
                "max_tokens": 10,
                "messages": [],
                "tools": [{
                    "name": "get_weather",
                    "description": "weather",
                    "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
                    "strict": true,
                    "cache_control": {"type": "ephemeral"},
                    "defer_loading": true
                }]
            }"#,
        );
        let tool = &value["tools"][0];
        assert_eq!(tool["type"], "function");
        assert_eq!(tool["function"]["name"], "get_weather");
        assert_eq!(tool["function"]["description"], "weather");
        assert_eq!(tool["function"]["strict"], true);
        assert_eq!(
            tool["function"]["parameters"]["properties"]["city"]["type"],
            "string"
        );
        assert!(tool["function"].get("cache_control").is_none());
        assert!(tool["function"].get("defer_loading").is_none());

        let message = error(
            r#"{"max_tokens": 10, "messages": [], "tools": [{"type": "web_search_20250305", "name": "web_search"}]}"#,
        );
        assert!(message.contains("web_search_20250305"), "{message}");
    }

    #[test]
    fn missing_input_schema_becomes_an_empty_object_schema() {
        let (value, _, _) = chat(r#"{"max_tokens": 10, "messages": [], "tools": [{"name": "t"}]}"#);
        assert_eq!(
            value["tools"][0]["function"]["parameters"]["type"],
            "object"
        );
        assert_eq!(
            value["tools"][0]["function"]["parameters"]["properties"],
            json!({})
        );
    }

    #[test]
    fn long_tool_names_are_truncated_deterministically_and_restored() {
        let long = "a".repeat(80);
        let body = format!(
            r#"{{"max_tokens": 10, "messages": [{{"role": "assistant", "content": [{{"type": "tool_use", "id": "t", "name": "{long}", "input": {{}}}}]}}], "tools": [{{"name": "{long}", "input_schema": {{"type": "object"}}}}], "tool_choice": {{"type": "tool", "name": "{long}"}}}}"#
        );
        let (value, names, _) = chat(&body);
        let sent = value["tools"][0]["function"]["name"].as_str().unwrap();
        assert_eq!(sent.len(), 64);
        assert_eq!(&sent[55..56], "_");
        assert_eq!(names.restore(sent), long.as_str());
        assert_eq!(
            value["messages"][0]["tool_calls"][0]["function"]["name"],
            sent
        );
        assert_eq!(value["tool_choice"]["function"]["name"], sent);

        let (value2, _, _) = chat(&body);
        assert_eq!(value2["tools"][0]["function"]["name"], sent);

        let exact = "b".repeat(64);
        let body = format!(
            r#"{{"max_tokens": 10, "messages": [], "tools": [{{"name": "{exact}", "input_schema": {{"type": "object"}}}}]}}"#
        );
        let (value, names, _) = chat(&body);
        assert_eq!(value["tools"][0]["function"]["name"], exact.as_str());
        assert_eq!(names.restore(&exact), exact.as_str());
    }

    #[test]
    fn tool_choice_maps_and_parallel_use_is_disabled() {
        let (value, _, _) = chat(
            r#"{"max_tokens": 10, "messages": [], "tool_choice": {"type": "any", "disable_parallel_tool_use": true}}"#,
        );
        assert_eq!(value["tool_choice"], "required");
        assert_eq!(value["parallel_tool_calls"], false);
        let (value, _, _) =
            chat(r#"{"max_tokens": 10, "messages": [], "tool_choice": {"type": "none"}}"#);
        assert_eq!(value["tool_choice"], "none");
        let (value, _, _) =
            chat(r#"{"max_tokens": 10, "messages": [], "tool_choice": {"type": "auto"}}"#);
        assert_eq!(value["tool_choice"], "auto");
        assert!(value.get("parallel_tool_calls").is_none());
    }

    #[test]
    fn sampling_fields_map_and_top_k_is_dropped() {
        let (value, _, dropped) = chat(
            r#"{"max_tokens": 10, "messages": [], "stop_sequences": ["END"], "temperature": 0.5, "top_p": 0.9, "top_k": 40}"#,
        );
        assert_eq!(value["stop"][0], "END");
        assert_eq!(value["temperature"], 0.5);
        assert_eq!(value["top_p"], 0.9);
        assert!(value.get("top_k").is_none());
        assert_eq!(dropped, ["top_k"]);
    }

    #[test]
    fn streaming_forces_include_usage() {
        let (value, _, _) = chat(r#"{"max_tokens": 10, "messages": [], "stream": true}"#);
        assert_eq!(value["stream"], true);
        assert_eq!(value["stream_options"]["include_usage"], true);
    }

    #[test]
    fn effort_comes_from_output_config_first() {
        for (effort, expected) in [
            ("minimal", "low"),
            ("low", "low"),
            ("medium", "medium"),
            ("high", "high"),
            ("xhigh", "high"),
            ("max", "high"),
        ] {
            let body = format!(
                r#"{{"max_tokens": 10, "messages": [], "output_config": {{"effort": "{effort}"}}}}"#
            );
            assert_eq!(chat(&body).0["reasoning_effort"], expected);
        }
        let (value, _, _) = chat(
            r#"{"max_tokens": 10, "messages": [], "thinking": {"type": "enabled", "budget_tokens": 1024}, "output_config": {"effort": "high"}}"#,
        );
        assert_eq!(value["reasoning_effort"], "high");
    }

    #[test]
    fn output_config_format_becomes_response_format() {
        let (value, _, _) = chat(
            r#"{"max_tokens": 10, "messages": [], "output_config": {"format": {"type": "json_schema", "schema": {"type": "object"}}}}"#,
        );
        assert_eq!(value["response_format"]["type"], "json_schema");
        assert_eq!(value["response_format"]["json_schema"]["name"], "output");
        assert_eq!(
            value["response_format"]["json_schema"]["schema"]["type"],
            "object"
        );
    }

    #[test]
    fn thinking_budget_selects_effort() {
        for (budget, expected) in [
            (0, Some("low")),
            (1024, Some("low")),
            (2047, Some("low")),
            (2048, Some("medium")),
            (4095, Some("medium")),
            (4096, Some("high")),
            (100_000, Some("high")),
        ] {
            let body = format!(
                r#"{{"max_tokens": 10, "messages": [], "thinking": {{"type": "enabled", "budget_tokens": {budget}}}}}"#
            );
            let value = chat(&body).0;
            assert_eq!(
                value.get("reasoning_effort").and_then(Value::as_str),
                expected,
                "budget {budget}"
            );
        }
        for kind in ["adaptive", "disabled", "between_tools", "unknown"] {
            let body = format!(
                r#"{{"max_tokens": 10, "messages": [], "thinking": {{"type": "{kind}"}}}}"#
            );
            let value = chat(&body).0;
            assert!(value.get("reasoning_effort").is_none(), "{kind}");
        }
        let value =
            chat(r#"{"max_tokens": 10, "messages": [], "thinking": {"type": "enabled"}}"#).0;
        assert!(value.get("reasoning_effort").is_none());
    }

    #[test]
    fn dropped_fields_are_reported_once_from_the_allowlist() {
        let (_, _, dropped) = chat(
            r#"{
                "max_tokens": 10,
                "messages": [],
                "metadata": {"user_id": "u"},
                "container": {},
                "service_tier": "auto",
                "cache_control": {"type": "ephemeral"},
                "unknown_a": 1,
                "unknown_b": 2
            }"#,
        );
        let mut dropped = dropped;
        dropped.sort_unstable();
        assert_eq!(
            dropped,
            [
                "cache_control",
                "container",
                "metadata",
                "other",
                "service_tier"
            ]
        );
    }

    #[test]
    fn invalid_requests_name_the_field() {
        for (body, needle) in [
            (r#"{"messages": []}"#, "max_tokens"),
            (r#"{"max_tokens": 0, "messages": []}"#, "max_tokens"),
            (r#"{"max_tokens": 1.5, "messages": []}"#, "max_tokens"),
            (r#"{"max_tokens": 10}"#, "messages"),
            (r#"{"max_tokens": 10, "messages": "x"}"#, "messages"),
            (
                r#"{"max_tokens": 10, "messages": [{"role": "tool", "content": "x"}]}"#,
                "role",
            ),
            (
                r#"{"max_tokens": 10, "messages": [{"role": "user", "content": [{"type": "document", "source": {}}]}]}"#,
                "document",
            ),
            (
                r#"{"max_tokens": 10, "messages": [{"role": "assistant", "content": [{"type": "image", "source": {"type": "url", "url": "x"}}]}]}"#,
                "assistant",
            ),
            (
                r#"{"max_tokens": 10, "messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "file", "file_id": "f"}}]}]}"#,
                "file",
            ),
            (
                r#"{"max_tokens": 10, "messages": [], "tool_choice": {"type": "surprise"}}"#,
                "tool_choice",
            ),
            (
                r#"{"max_tokens": 10, "messages": [], "output_config": {"format": {"type": "text"}}}"#,
                "json_schema",
            ),
            (
                r#"{"max_tokens": 10, "messages": [], "thinking": "yes"}"#,
                "thinking",
            ),
            (
                r#"{"max_tokens": 10, "messages": [], "stop_sequences": "END"}"#,
                "stop_sequences",
            ),
            (
                r#"{"max_tokens": 10, "messages": [], "temperature": "hot"}"#,
                "temperature",
            ),
            (r#"not json"#, "body"),
            (r#"[]"#, "body"),
        ] {
            let message = error(body);
            assert!(message.contains(needle), "{body}: {message}");
        }
    }

    #[test]
    fn empty_turns_are_kept_as_empty_messages() {
        let (value, _, _) =
            chat(r#"{"max_tokens": 10, "messages": [{"role": "user", "content": []}]}"#);
        assert_eq!(value["messages"][0]["content"], "");
        let (value, _, _) = chat(
            r#"{"max_tokens": 10, "messages": [{"role": "assistant", "content": [{"type": "thinking", "thinking": "x", "signature": ""}]}]}"#,
        );
        assert_eq!(value["messages"][0]["content"], "");
    }

    #[test]
    fn assistant_tool_call_without_text_has_null_content() {
        let (value, _, _) = chat(
            r#"{"max_tokens": 10, "messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "n", "input": {"a": 1}}]}]}"#,
        );
        assert!(value["messages"][0]["content"].is_null());
    }
}
