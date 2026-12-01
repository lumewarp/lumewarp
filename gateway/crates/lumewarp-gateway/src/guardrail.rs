//! Pre-request guardrails (G1): the `llm-middleware` WASM plugins a snapshot
//! attaches to keys and to callable names.
//!
//! The snapshot is already resolved: a key's [`Compiled`] list is its org,
//! team and key bindings in execution order, and a callable name carries its
//! own list. The request runs the key's entries first, then the name's,
//! deduplicated by id (first occurrence wins). This module only calls them:
//!
//! - `allow` continues; a `rewrite` replaces the body for the guardrails after
//!   it (and for the upstream) once the new JSON still names the same `model`
//!   and `stream` — a rewrite that changes either is a failed call;
//! - a `deny` stops an enforcing guardrail with 400 `content_policy_violation`;
//!   in monitor mode it is recorded (`monitor_denied`) and the request goes on
//!   unchanged (a monitor `rewrite` is ignored and not recorded);
//! - a failure (timeout, trap, open breaker, oversized body or rewrite) is
//!   `error_open` under `fail_open` (skip that guardrail) and `error_closed`
//!   under `fail_closed` (503 `guardrail_unavailable`).
//!
//! The usage event records the most severe action (`denied` > `error_closed` >
//! `monitor_denied` > `error_open` > `rewritten`; ties keep the first guardrail
//! in execution order). An `allow` is not recorded. Metrics count every call
//! (`lumewarp_guardrail_decisions_total`, `lumewarp_guardrail_duration_seconds`),
//! one span per guardrail carries the name, action and deny category, and the
//! body is never logged.
//!
//! G1 runs only for `MODEL_TYPE_LLM`: `/v1/chat/completions`, `/v1/completions`
//! and `/v1/responses`. Embeddings, transcription and decision requests never
//! enter this module.

use std::{sync::Arc, time::Duration, time::Instant};

use bytes::Bytes;
use lumewarp_plugin_host::llm_middleware::{self as host, Action, Error, RequestInfo, Spec};
use lumewarp_proto::config::v1::{GuardrailMode, GuardrailOnError, GuardrailPolicy};

use crate::{metrics::GuardrailHandles, proxy::RequestFields, snapshot::ApplyError};

/// `max_body_bytes` when the policy leaves it 0 (the control plane's default).
pub const DEFAULT_MAX_BODY: usize = 4 * 1024 * 1024;
/// The largest `max_body_bytes` the gateway accepts.
pub const MAX_MAX_BODY: usize = 32 * 1024 * 1024;
/// Most guardrails one request may run (the control plane refuses a binding
/// that would exceed it; the gateway validates the two lists it is given).
pub const MAX_PER_REQUEST: usize = 4;

/// One `GuardrailPolicy`, compiled for the request path.
pub struct Compiled {
    pub id: Arc<str>,
    /// `GuardrailPolicy.name`: the metrics label and the usage event's name.
    pub name: Arc<str>,
    mode: Mode,
    on_error: OnError,
    max_body: usize,
    timeout: Duration,
    handles: GuardrailHandles,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Enforce,
    Monitor,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum OnError {
    FailOpen,
    FailClosed,
}

impl Compiled {
    /// Compiles one policy whose ids and enums `snapshot::validate` accepted.
    pub fn new(
        policy: &GuardrailPolicy,
        metrics: &crate::metrics::Metrics,
    ) -> Result<Self, ApplyError> {
        let plugin = policy
            .plugin
            .as_ref()
            .filter(|plugin| !plugin.plugin.is_empty())
            .ok_or_else(|| ApplyError::invalid("guardrail has no plugin"))?;
        let mode = match GuardrailMode::try_from(policy.mode) {
            Ok(GuardrailMode::Enforce) => Mode::Enforce,
            Ok(GuardrailMode::Monitor) => Mode::Monitor,
            _ => return Err(ApplyError::invalid("guardrail mode is unspecified")),
        };
        let on_error = match GuardrailOnError::try_from(policy.on_error) {
            Ok(GuardrailOnError::FailOpen) => OnError::FailOpen,
            Ok(GuardrailOnError::FailClosed) => OnError::FailClosed,
            _ => return Err(ApplyError::invalid("guardrail on_error is unspecified")),
        };
        let max_body = match usize::try_from(policy.max_body_bytes) {
            Ok(0) => DEFAULT_MAX_BODY,
            Ok(n) if n <= MAX_MAX_BODY => n,
            _ => return Err(ApplyError::invalid("guardrail max_body_bytes is too large")),
        };
        Ok(Self {
            id: policy.id.as_str().into(),
            name: policy.name.as_str().into(),
            mode,
            on_error,
            max_body,
            timeout: crate::targets::plugin_timeout(plugin.timeout_ms),
            handles: metrics.guardrail_handles(&policy.name),
        })
    }
}

/// A guardrail decision that affected the request, for usage and errors.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Decision {
    /// One of `crate::metrics::GUARDRAIL_ACTIONS`.
    pub action: &'static str,
    /// `GuardrailPolicy.name` of the guardrail that produced it.
    pub guardrail: Arc<str>,
}

/// What the request does after its guardrails.
pub enum Verdict {
    /// Continue with `body` (the original, or the last applied rewrite).
    Allow {
        body: Bytes,
        /// The most severe recorded action, if any guardrail acted.
        decision: Option<Decision>,
    },
    /// Stop: the client gets 400 `content_policy_violation` with `message`.
    Deny {
        message: String,
        category: Arc<str>,
        decision: Decision,
    },
    /// Stop: the client gets 503 `guardrail_unavailable`.
    Unavailable { decision: Decision },
}

/// Runs the key's list and then the called name's list against `body`.
///
/// `key` is `EffectivePolicy.guardrail_ids` and `name` is the called name's
/// list, both already resolved to [`Compiled`] entries. An empty pair costs one
/// length check.
pub async fn run(
    key: &[Arc<Compiled>],
    name: &[Arc<Compiled>],
    info: &RequestInfo,
    usage_requested: bool,
    mut body: Bytes,
) -> Verdict {
    if key.is_empty() && name.is_empty() {
        return Verdict::Allow {
            body,
            decision: None,
        };
    }
    // At most 8 entries (two lists of at most 4 each); dedupe by id, first wins.
    let mut list: Vec<&Arc<Compiled>> = Vec::with_capacity(key.len() + name.len());
    for guardrail in key.iter().chain(name) {
        if !list.iter().any(|seen| seen.id == guardrail.id) {
            list.push(guardrail);
        }
    }
    let mut best: Option<(u8, Decision)> = None;
    for guardrail in list {
        let started = Instant::now();
        let span = tracing::info_span!(
            "guardrail",
            guardrail = %guardrail.name,
            action = tracing::field::Empty,
            category = tracing::field::Empty,
        );
        // A body over the policy's bound never enters the sandbox.
        let available = if body.len() > guardrail.max_body {
            None
        } else {
            host::get(&guardrail.id)
        };
        let Some(plugin) = available else {
            let elapsed = started.elapsed();
            match guardrail.on_error {
                OnError::FailOpen => {
                    span.record("action", "error_open");
                    let decision = failed(guardrail, "error_open", elapsed);
                    consider(&mut best, 2, decision);
                    continue;
                }
                OnError::FailClosed => {
                    span.record("action", "error_closed");
                    let decision = failed(guardrail, "error_closed", elapsed);
                    return Verdict::Unavailable { decision };
                }
            }
        };
        let outcome = tracing::Instrument::instrument(
            plugin.on_request(info, &body, guardrail.timeout),
            span.clone(),
        )
        .await;
        let elapsed = started.elapsed();
        let failure = match outcome {
            Ok(Action::Allow) => {
                span.record("action", "allow");
                guardrail.handles.record("allow", elapsed);
                continue;
            }
            Ok(Action::Rewrite(rewritten)) => {
                match rewrite_is_valid(&rewritten, &info.requested, info.stream, usage_requested) {
                    Some(new_body) if guardrail.mode == Mode::Enforce => {
                        body = new_body;
                        span.record("action", "rewritten");
                        guardrail.handles.record("rewritten", elapsed);
                        consider(
                            &mut best,
                            1,
                            Decision {
                                action: "rewritten",
                                guardrail: guardrail.name.clone(),
                            },
                        );
                        continue;
                    }
                    // A monitor rewrite is not applied and not recorded.
                    Some(_) => {
                        span.record("action", "allow");
                        guardrail.handles.record("allow", elapsed);
                        continue;
                    }
                    // A rewrite that changes model/stream (or is not a JSON
                    // object) is a failed call, not a decision.
                    None => true,
                }
            }
            Err(Error::Deny { category, message }) => {
                span.record("category", category.as_str());
                if guardrail.mode == Mode::Enforce {
                    span.record("action", "denied");
                    guardrail.handles.record("denied", elapsed);
                    return Verdict::Deny {
                        message,
                        category: category.into(),
                        decision: Decision {
                            action: "denied",
                            guardrail: guardrail.name.clone(),
                        },
                    };
                }
                span.record("action", "monitor_denied");
                guardrail.handles.record("monitor_denied", elapsed);
                consider(
                    &mut best,
                    3,
                    Decision {
                        action: "monitor_denied",
                        guardrail: guardrail.name.clone(),
                    },
                );
                continue;
            }
            // Timeout, trap, open breaker, oversized output.
            Err(_) => true,
        };
        if failure {
            match guardrail.on_error {
                OnError::FailOpen => {
                    span.record("action", "error_open");
                    let decision = failed(guardrail, "error_open", elapsed);
                    consider(&mut best, 2, decision);
                }
                OnError::FailClosed => {
                    span.record("action", "error_closed");
                    let decision = failed(guardrail, "error_closed", elapsed);
                    return Verdict::Unavailable { decision };
                }
            }
        }
    }
    Verdict::Allow {
        body,
        decision: best.map(|(_, decision)| decision),
    }
}

/// Records one failure under `action` and returns its decision.
fn failed(guardrail: &Compiled, action: &'static str, elapsed: Duration) -> Decision {
    guardrail.handles.record(action, elapsed);
    Decision {
        action,
        guardrail: guardrail.name.clone(),
    }
}

/// Keeps the most severe action; `>` keeps the first guardrail on a tie.
fn consider(best: &mut Option<(u8, Decision)>, severity: u8, decision: Decision) {
    let keep = match best.as_ref() {
        None => true,
        Some((seen, _)) => severity > *seen,
    };
    if keep {
        *best = Some((severity, decision));
    }
}

/// A rewritten body must still be a JSON object naming the same `model`, the
/// same `stream` and the same `stream_options.include_usage` request (the
/// proxy splices usage injection into the rewritten bytes and picks the usage
/// meter from the original); `None` refuses it (a failed call).
fn rewrite_is_valid(
    rewritten: &[u8],
    requested: &str,
    stream: bool,
    usage_requested: bool,
) -> Option<Bytes> {
    let fields = RequestFields::parse(rewritten).ok()?;
    if fields.model().ok()?.as_ref() != requested
        || fields.stream().ok()? != stream
        || fields.include_usage().ok()?.requested() != usage_requested
    {
        return None;
    }
    Some(Bytes::copy_from_slice(rewritten))
}

/// Configures every guardrail of a snapshot, into a set that serves only after
/// [`publish`]. A refused `configure` or one that outlives the budget is
/// `INVALID_CONFIG`.
pub fn precompile(
    snapshot: &lumewarp_proto::config::v1::Snapshot,
) -> Result<host::Staged, ApplyError> {
    let mut specs = Vec::with_capacity(snapshot.guardrails.len());
    for policy in &snapshot.guardrails {
        let Some(plugin) = policy.plugin.as_ref().filter(|p| !p.plugin.is_empty()) else {
            continue;
        };
        // A plugin this gateway lacks was refused by the capability check with
        // UNSUPPORTED_FEATURE; skipping it here avoids a second error.
        if lumewarp_plugin_host::global()
            .get(lumewarp_plugin_host::llm_middleware::KIND, &plugin.plugin)
            .is_none()
        {
            continue;
        }
        let params = params_value(&plugin.params_json)?;
        specs.push(Spec {
            id: policy.id.clone(),
            name: policy.name.clone(),
            plugin: plugin.plugin.clone(),
            params_json: params.to_string(),
            digest: crate::mcp_hash::hash_canonical(&crate::mcp_hash::canonicalize(&params)),
        });
    }
    host::global().stage(&specs).map_err(|refused| {
        tracing::warn!(
            guardrail = %refused.guardrail,
            error = %refused.source,
            "guardrail configuration failed"
        );
        ApplyError::invalid(format!(
            "guardrail {:?}: plugin could not be configured",
            refused.guardrail
        ))
    })
}

/// Makes a staged set the one serving, once a version is accepted.
pub fn publish(staged: host::Staged) {
    host::global().publish(staged);
}

/// The settings object passed to `configure`: `{}` when empty.
fn params_value(text: &str) -> Result<serde_json::Value, ApplyError> {
    if text.len() > 16 * 1024 {
        return Err(ApplyError::invalid("guardrail params exceed 16 KiB"));
    }
    if text.is_empty() {
        return Ok(serde_json::json!({}));
    }
    let value: serde_json::Value = serde_json::from_str(text)
        .map_err(|_| ApplyError::invalid("guardrail params must be a JSON object"))?;
    if !value.is_object() {
        return Err(ApplyError::invalid(
            "guardrail params must be a JSON object",
        ));
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A rewrite that only changes text keeps the request shape.
    #[test]
    fn a_rewrite_may_change_text_but_not_model_or_stream() {
        let same =
            br#"{"model":"m","stream":true,"messages":[{"role":"user","content":"[EMAIL]"}]}"#;
        assert!(rewrite_is_valid(same, "m", true, false).is_some());
        let changed_model = br#"{"model":"other","stream":true,"messages":[]}"#;
        assert!(rewrite_is_valid(changed_model, "m", true, false).is_none());
        let changed_stream = br#"{"model":"m","stream":false,"messages":[]}"#;
        assert!(rewrite_is_valid(changed_stream, "m", true, false).is_none());
        // Absent stream is false, exactly like the proxy's parse.
        let absent = br#"{"model":"m","messages":[]}"#;
        assert!(rewrite_is_valid(absent, "m", false, false).is_some());
        assert!(rewrite_is_valid(b"not json", "m", true, false).is_none());
        assert!(rewrite_is_valid(b"[]", "m", true, false).is_none());
    }

    #[test]
    fn severity_keeps_the_first_on_a_tie() {
        let decision = |name: &str| Decision {
            action: "rewritten",
            guardrail: name.into(),
        };
        let mut best = None;
        consider(&mut best, 1, decision("first"));
        consider(&mut best, 2, decision("second"));
        consider(&mut best, 2, decision("third"));
        assert_eq!(best.unwrap().1.guardrail.as_ref(), "second");
    }
}
