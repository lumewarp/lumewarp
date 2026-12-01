//! `pii_redact`: finds email addresses and phone numbers in the text an LLM
//! request carries and either redacts them or denies the request.
//!
//! Scanned places (only string values are touched, so `model` and `stream`
//! cannot change):
//!
//! - `messages[*].content`: a string, or an array of `{"type": "text", ...}`
//!   parts whose `text` is scanned;
//! - `prompt`: a string, or an array of strings;
//! - `input`: a string, or an array of strings (responses/embeddings);
//! - on the Anthropic Messages endpoint (`request-info.endpoint ==
//!   "messages"`): the top-level `system` (a string, or an array of
//!   `{"type": "text", ...}` blocks) and every `tool_result` block's
//!   `content` (a string, or an array of text blocks). `tool_use.input` is
//!   JSON, not text, and is left alone.
//!
//! A body that is not a JSON object is allowed unchanged: the gateway has
//! already validated it before calling a guardrail. The scanners are
//! deliberately simple and documented; this example is not a PII classifier.

use std::borrow::Cow;

use lumewarp_plugin_sdk::{
    llm_types, register, serde_json, ConfigError, ConfigureLlmMiddleware, LlmMiddleware,
};
use schemars::JsonSchema;
use serde::Deserialize;
use serde_json::Value;

/// What replaces a matching email address.
pub const EMAIL_PLACEHOLDER: &str = "[EMAIL]";
/// What replaces a matching phone number.
pub const PHONE_PLACEHOLDER: &str = "[PHONE]";
/// `deny.category`; a span attribute, so it stays `[a-z0-9_-]`.
pub const DENY_CATEGORY: &str = "pii";
/// `deny.message`; the client sees it in enforce mode.
pub const DENY_MESSAGE: &str = "request contains personal data";

/// What to do when text matches.
#[derive(Debug, Clone, Copy, Default, Deserialize, JsonSchema)]
#[serde(rename_all = "lowercase")]
pub enum Action {
    /// Replace matches and continue with the rewritten body.
    #[default]
    Redact,
    /// Refuse the request with a `deny`.
    Deny,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Params {
    #[serde(default)]
    #[schemars(title = "Action")]
    pub action: Action,
    /// Scan for email addresses.
    #[serde(default = "default_true")]
    #[schemars(title = "Email addresses", default = "default_true")]
    pub email: bool,
    /// Scan for phone numbers.
    #[serde(default = "default_true")]
    #[schemars(title = "Phone numbers", default = "default_true")]
    pub phone: bool,
}

#[derive(Debug)]
pub struct PiiRedact {
    action: Action,
    email: bool,
    phone: bool,
}

/// One `local@domain.tld`: letters, digits and `. _ % + -` around one `@`, a
/// dotted domain and a 2+ letter last label. Hand-written rather than a regex
/// because the standard library's `HashMap` seed asks the sandbox for entropy,
/// which traps (`docs/plugins.md`, "Sandbox").
fn find_email(bytes: &[u8], start: usize) -> Option<usize> {
    let local = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'%' | b'+' | b'-');
    let domain = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-');
    if !local(bytes[start]) {
        return None;
    }
    let mut i = start;
    while i < bytes.len() && local(bytes[i]) {
        i += 1;
    }
    if i >= bytes.len() || bytes[i] != b'@' || i == start {
        return None;
    }
    i += 1;
    let domain_start = i;
    while i < bytes.len() && domain(bytes[i]) {
        i += 1;
    }
    let labels = &bytes[domain_start..i];
    let dot = labels.iter().rposition(|&b| b == b'.')?;
    let last = &labels[dot + 1..];
    (last.len() >= 2 && last.iter().all(u8::is_ascii_alphabetic)).then_some(i)
}

/// Seven or more digits, optionally preceded by `+` and separated by spaces,
/// parentheses and dashes; the range ends on a digit.
fn find_phone(bytes: &[u8], start: usize) -> Option<usize> {
    let mut i = start;
    if bytes[i] == b'+' {
        i += 1;
    }
    if i >= bytes.len() || !bytes[i].is_ascii_digit() {
        return None;
    }
    let (mut digits, mut last_digit) = (0usize, i);
    while i < bytes.len() {
        let byte = bytes[i];
        if byte.is_ascii_digit() {
            digits += 1;
            last_digit = i;
            i += 1;
        } else if digits > 0 && matches!(byte, b' ' | b'(' | b')' | b'-') {
            i += 1;
        } else {
            break;
        }
    }
    (digits >= 7).then_some(last_digit + 1)
}

/// Replaces every match of `find` with `placeholder`, or `None` when none
/// matched. All matches are ASCII, so the byte offsets are char boundaries.
fn redact_text(
    text: &str,
    placeholder: &str,
    find: fn(&[u8], usize) -> Option<usize>,
) -> Option<String> {
    let bytes = text.as_bytes();
    let mut output = String::with_capacity(text.len());
    let (mut i, mut last, mut changed) = (0usize, 0usize, false);
    while i < bytes.len() {
        match find(bytes, i) {
            Some(end) => {
                output.push_str(&text[last..i]);
                output.push_str(placeholder);
                last = end;
                i = end;
                changed = true;
            }
            None => i += 1,
        }
    }
    output.push_str(&text[last..]);
    changed.then_some(output)
}

impl PiiRedact {
    /// The text with every match replaced, or `None` when nothing matched.
    fn clean(&self, text: &str) -> Option<String> {
        let mut current = Cow::Borrowed(text);
        if self.email {
            if let Some(new) = redact_text(&current, EMAIL_PLACEHOLDER, find_email) {
                current = Cow::Owned(new);
            }
        }
        if self.phone {
            if let Some(new) = redact_text(&current, PHONE_PLACEHOLDER, find_phone) {
                current = Cow::Owned(new);
            }
        }
        match current {
            Cow::Borrowed(_) => None,
            Cow::Owned(text) => Some(text),
        }
    }

    /// One `messages[*].content`: a string or an array of text parts.
    fn scan_content(&self, content: &mut Value) -> bool {
        match content {
            Value::String(text) => self.clean_into(text),
            Value::Array(parts) => {
                let mut changed = false;
                for part in parts {
                    if let Some(Value::String(text)) = part.get_mut("text") {
                        changed |= self.clean_into(text);
                    }
                }
                changed
            }
            _ => false,
        }
    }

    /// One top-level string field (`prompt`, `input`): a string or an array of
    /// strings. Anything else (token arrays) is left alone.
    fn scan_strings(&self, value: &mut Value) -> bool {
        match value {
            Value::String(text) => self.clean_into(text),
            Value::Array(items) => {
                let mut changed = false;
                for item in items {
                    if let Value::String(text) = item {
                        changed |= self.clean_into(text);
                    }
                }
                changed
            }
            _ => false,
        }
    }

    /// Replaces the text in place; `false` when nothing matched.
    fn clean_into(&self, text: &mut String) -> bool {
        match self.clean(text) {
            Some(new) => {
                *text = new;
                true
            }
            None => false,
        }
    }

    /// The Anthropic-only places: the top-level `system` and `tool_result`
    /// content. Text blocks in `messages[*].content` are already covered by
    /// [`Self::scan_content`].
    fn scan_anthropic(&self, body: &mut Value) -> bool {
        let mut changed = false;
        if let Some(system) = body.get_mut("system") {
            changed |= self.scan_content(system);
        }
        let Some(messages) = body.get_mut("messages").and_then(Value::as_array_mut) else {
            return changed;
        };
        for message in messages {
            let Some(Value::Array(parts)) = message.get_mut("content") else {
                continue;
            };
            for part in parts {
                if part.get("type").and_then(Value::as_str) != Some("tool_result") {
                    continue;
                }
                if let Some(content) = part.get_mut("content") {
                    changed |= self.scan_content(content);
                }
            }
        }
        changed
    }

    /// Whether the body carried a match, rewriting the strings in place. The
    /// Anthropic-only places are scanned only when the request came in on the
    /// Anthropic Messages endpoint.
    fn scan_body(&self, body: &mut Value, anthropic: bool) -> bool {
        let mut changed = false;
        if let Some(messages) = body.get_mut("messages").and_then(Value::as_array_mut) {
            for message in messages {
                if let Some(content) = message.get_mut("content") {
                    changed |= self.scan_content(content);
                }
            }
        }
        for field in ["prompt", "input"] {
            if let Some(value) = body.get_mut(field) {
                changed |= self.scan_strings(value);
            }
        }
        if anthropic {
            changed |= self.scan_anthropic(body);
        }
        changed
    }
}

impl ConfigureLlmMiddleware<Params> for PiiRedact {
    fn configure(_: &llm_types::PolicyInfo, params: Params) -> Result<Self, ConfigError> {
        if !params.email && !params.phone {
            return Err(ConfigError(
                "at least one of email and phone must be enabled".into(),
            ));
        }
        Ok(Self {
            action: params.action,
            email: params.email,
            phone: params.phone,
        })
    }
}

impl LlmMiddleware for PiiRedact {
    fn on_request(
        &self,
        request: llm_types::RequestInfo,
        body: Vec<u8>,
    ) -> Result<llm_types::RequestAction, llm_types::Deny> {
        let Ok(mut value) = serde_json::from_slice::<Value>(&body) else {
            return Ok(llm_types::RequestAction::Allow);
        };
        let anthropic = request.endpoint == "messages";
        if !value.is_object() || !self.scan_body(&mut value, anthropic) {
            return Ok(llm_types::RequestAction::Allow);
        }
        match self.action {
            Action::Deny => Err(llm_types::Deny {
                category: DENY_CATEGORY.into(),
                message: DENY_MESSAGE.into(),
            }),
            Action::Redact => match serde_json::to_vec(&value) {
                Ok(rewritten) => Ok(llm_types::RequestAction::Rewrite(rewritten)),
                Err(_) => Ok(llm_types::RequestAction::Allow),
            },
        }
    }
}

register! {
    kind: "llm-middleware",
    name: "pii_redact",
    title: "Redact personal data",
    description: "Redact or deny email addresses and phone numbers in LLM request text.",
    params: Params,
    middleware: PiiRedact,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plugin(action: Action) -> PiiRedact {
        PiiRedact {
            action,
            email: true,
            phone: true,
        }
    }

    fn request() -> llm_types::RequestInfo {
        llm_types::RequestInfo {
            requested: "gpt".into(),
            served_model: None,
            team_id: "t".into(),
            key_id: "k".into(),
            endpoint: "chat_completions".into(),
            stream: false,
        }
    }

    fn run(plugin: &PiiRedact, body: &[u8]) -> Result<llm_types::RequestAction, llm_types::Deny> {
        run_at(plugin, "chat_completions", body)
    }

    fn run_at(
        plugin: &PiiRedact,
        endpoint: &str,
        body: &[u8],
    ) -> Result<llm_types::RequestAction, llm_types::Deny> {
        let request = llm_types::RequestInfo {
            endpoint: endpoint.into(),
            ..request()
        };
        plugin.on_request(request, body.to_vec())
    }

    fn rewritten(action: llm_types::RequestAction) -> Value {
        match action {
            llm_types::RequestAction::Rewrite(body) => serde_json::from_slice(&body).unwrap(),
            llm_types::RequestAction::Allow => panic!("expected a rewrite"),
        }
    }

    #[test]
    fn a_string_message_is_redacted() {
        let body = br#"{"model":"m","stream":false,"messages":[{"role":"user","content":"mail me at a@b.co"}]}"#;
        let value = rewritten(run(&plugin(Action::Redact), body).unwrap());
        assert_eq!(value["messages"][0]["content"], "mail me at [EMAIL]");
        assert_eq!(value["model"], "m");
        assert_eq!(value["stream"], false);
    }

    #[test]
    fn text_parts_are_redacted_and_other_parts_kept() {
        let body = br#"{"messages":[{"role":"user","content":[{"type":"text","text":"call +1 (555) 123-4567"},{"type":"image_url","image_url":{"url":"https://x/y.png"}}]}]}"#;
        let value = rewritten(run(&plugin(Action::Redact), body).unwrap());
        assert_eq!(value["messages"][0]["content"][0]["text"], "call [PHONE]");
        assert_eq!(
            value["messages"][0]["content"][1]["image_url"]["url"],
            "https://x/y.png"
        );
    }

    #[test]
    fn prompt_and_input_are_scanned() {
        let prompt =
            rewritten(run(&plugin(Action::Redact), br#"{"prompt":["a@b.co","clean"]}"#).unwrap());
        assert_eq!(prompt["prompt"][0], "[EMAIL]");
        assert_eq!(prompt["prompt"][1], "clean");
        let input = rewritten(run(&plugin(Action::Redact), br#"{"input":"a@b.co"}"#).unwrap());
        assert_eq!(input["input"], "[EMAIL]");
    }

    #[test]
    fn a_clean_body_is_allowed_unchanged() {
        let body = br#"{"model":"m","messages":[{"role":"user","content":"hello"}]}"#;
        assert!(matches!(
            run(&plugin(Action::Redact), body).unwrap(),
            llm_types::RequestAction::Allow
        ));
    }

    #[test]
    fn deny_mode_refuses_instead_of_rewriting() {
        let body = br#"{"messages":[{"role":"user","content":"a@b.co"}]}"#;
        let deny = run(&plugin(Action::Deny), body).unwrap_err();
        assert_eq!(deny.category, DENY_CATEGORY);
        assert_eq!(deny.message, DENY_MESSAGE);
        // A clean body is still allowed in deny mode.
        assert!(matches!(
            run(&plugin(Action::Deny), br#"{"messages":[]}"#).unwrap(),
            llm_types::RequestAction::Allow
        ));
    }

    #[test]
    fn disabled_detectors_are_not_applied() {
        let only_email = PiiRedact {
            action: Action::Redact,
            email: true,
            phone: false,
        };
        assert!(matches!(
            run(&only_email, br#"{"prompt":"+1 (555) 123-4567"}"#).unwrap(),
            llm_types::RequestAction::Allow
        ));
    }

    #[test]
    fn a_body_that_is_not_a_json_object_is_allowed() {
        assert!(matches!(
            run(&plugin(Action::Deny), b"not json").unwrap(),
            llm_types::RequestAction::Allow
        ));
        assert!(matches!(
            run(&plugin(Action::Deny), b"[1,2,3]").unwrap(),
            llm_types::RequestAction::Allow
        ));
    }

    #[test]
    fn anthropic_system_is_redacted() {
        let body = br#"{"model":"claude","max_tokens":16,"system":"reach me at a@b.co","messages":[{"role":"user","content":"hi"}]}"#;
        let value = rewritten(run_at(&plugin(Action::Redact), "messages", body).unwrap());
        assert_eq!(value["system"], "reach me at [EMAIL]");
        assert_eq!(value["messages"][0]["content"], "hi");
        assert_eq!(value["model"], "claude");
        assert_eq!(value["max_tokens"], 16);

        let body = br#"{"model":"claude","max_tokens":16,"system":[{"type":"text","text":"call +1 (555) 123-4567"},{"type":"text","text":"then a@b.co","cache_control":{"type":"ephemeral"}}],"messages":[]}"#;
        let value = rewritten(run_at(&plugin(Action::Redact), "messages", body).unwrap());
        assert_eq!(value["system"][0]["text"], "call [PHONE]");
        assert_eq!(value["system"][1]["text"], "then [EMAIL]");
        assert_eq!(value["system"][1]["cache_control"]["type"], "ephemeral");
    }

    #[test]
    fn anthropic_messages_text_blocks_are_redacted() {
        let body = br#"{"model":"claude","max_tokens":16,"messages":[{"role":"user","content":[{"type":"text","text":"write to a@b.co"}]}]}"#;
        let value = rewritten(run_at(&plugin(Action::Redact), "messages", body).unwrap());
        assert_eq!(
            value["messages"][0]["content"][0]["text"],
            "write to [EMAIL]"
        );
        assert_eq!(value["messages"][0]["content"][0]["type"], "text");
    }

    #[test]
    fn anthropic_tool_result_content_is_redacted() {
        let body = br#"{"model":"claude","max_tokens":16,"messages":[{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_1","content":"mail a@b.co"},{"type":"tool_result","tool_use_id":"toolu_2","content":[{"type":"text","text":"call +1 (555) 123-4567"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"AAAA"}}]}]}]}"#;
        let value = rewritten(run_at(&plugin(Action::Redact), "messages", body).unwrap());
        assert_eq!(
            value["messages"][0]["content"][0]["content"],
            "mail [EMAIL]"
        );
        assert_eq!(
            value["messages"][0]["content"][1]["content"][0]["text"],
            "call [PHONE]"
        );
        assert_eq!(
            value["messages"][0]["content"][1]["content"][1]["type"],
            "image"
        );
        assert_eq!(
            value["messages"][0]["content"][1]["content"][1]["source"]["data"],
            "AAAA"
        );
    }

    #[test]
    fn anthropic_tool_use_input_is_left_alone() {
        let body = br#"{"model":"claude","max_tokens":16,"messages":[{"role":"assistant","content":[{"type":"tool_use","id":"toolu_1","name":"send","input":{"to":"a@b.co"}}]}]}"#;
        assert!(matches!(
            run_at(&plugin(Action::Redact), "messages", body).unwrap(),
            llm_types::RequestAction::Allow
        ));
    }

    #[test]
    fn anthropic_system_is_only_scanned_for_the_messages_endpoint() {
        let body = br#"{"model":"m","system":"a@b.co","messages":[]}"#;
        assert!(matches!(
            run_at(&plugin(Action::Redact), "chat_completions", body).unwrap(),
            llm_types::RequestAction::Allow
        ));
    }

    #[test]
    fn deny_mode_refuses_an_anthropic_system_match() {
        let body = br#"{"model":"claude","max_tokens":16,"system":"a@b.co","messages":[]}"#;
        let deny = run_at(&plugin(Action::Deny), "messages", body).unwrap_err();
        assert_eq!(deny.category, DENY_CATEGORY);
        assert_eq!(deny.message, DENY_MESSAGE);
    }

    #[test]
    fn configure_refuses_no_detectors() {
        let error = PiiRedact::configure(
            &llm_types::PolicyInfo {
                id: "g".into(),
                name: "g".into(),
                params_json: "{}".into(),
            },
            Params {
                action: Action::Redact,
                email: false,
                phone: false,
            },
        )
        .unwrap_err();
        assert!(error.0.contains("at least one"));
    }
}
