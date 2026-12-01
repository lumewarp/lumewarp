//! A test-only `llm-middleware` that deliberately misbehaves, one way per mode.
//!
//! `gateway/crates/lumewarp-plugin-host/src/llm_middleware.rs` uses it to prove
//! that a trap, a slow call and a `configure` that never returns are host
//! failures (breaker, timeout, NACK) while a `deny` is a decision:
//!
//! | `mode` | behaviour |
//! | - | - |
//! | `pass` | allow |
//! | `deny` | deny with category `misbehave` |
//! | `trap` | panics inside `on-request` |
//! | `spin` | spins `spin` iterations in `on-request`, then allows |
//! | `rewrite` | returns the body unchanged as a rewrite |
//! | `rewrite_model` | returns a rewrite with `model` changed |
//! | `stuck_configure` | never returns from `configure` (the apply-time budget must cut it) |

use lumewarp_plugin_sdk::{
    llm_types, register, ConfigError, ConfigureLlmMiddleware, LlmMiddleware,
};
use schemars::JsonSchema;
use serde::Deserialize;

#[derive(Debug, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Params {
    /// pass | deny | trap | spin | rewrite | rewrite_model | stuck_configure
    #[schemars(title = "Mode")]
    pub mode: String,
    /// `spin` only: the number of busy-loop iterations.
    #[serde(default)]
    #[schemars(title = "Spin iterations")]
    pub spin: u64,
}

pub struct Misbehave {
    mode: String,
    spin: u64,
}

impl ConfigureLlmMiddleware<Params> for Misbehave {
    fn configure(_: &llm_types::PolicyInfo, params: Params) -> Result<Self, ConfigError> {
        if !matches!(
            params.mode.as_str(),
            "pass" | "deny" | "trap" | "spin" | "rewrite" | "rewrite_model" | "stuck_configure"
        ) {
            return Err(ConfigError(format!("unknown mode {:?}", params.mode)));
        }
        if params.mode == "stuck_configure" {
            loop {
                std::hint::spin_loop();
            }
        }
        Ok(Self {
            mode: params.mode,
            spin: params.spin,
        })
    }
}

impl LlmMiddleware for Misbehave {
    fn on_request(
        &self,
        _request: llm_types::RequestInfo,
        body: Vec<u8>,
    ) -> Result<llm_types::RequestAction, llm_types::Deny> {
        match self.mode.as_str() {
            "deny" => Err(llm_types::Deny {
                category: "misbehave".into(),
                message: "the misbehave fixture denied this request".into(),
            }),
            "trap" => panic!("the misbehave fixture trapped on purpose"),
            "spin" => {
                for index in 0..self.spin {
                    core::hint::black_box(index);
                }
                Ok(llm_types::RequestAction::Allow)
            }
            "rewrite" | "rewrite_model" => {
                let Ok(mut value) = serde_json::from_slice::<serde_json::Value>(&body) else {
                    return Ok(llm_types::RequestAction::Allow);
                };
                if self.mode == "rewrite_model" {
                    value["model"] = serde_json::Value::String("changed".into());
                }
                match serde_json::to_vec(&value) {
                    Ok(rewritten) => Ok(llm_types::RequestAction::Rewrite(rewritten)),
                    Err(_) => Ok(llm_types::RequestAction::Allow),
                }
            }
            _ => Ok(llm_types::RequestAction::Allow),
        }
    }
}

register! {
    kind: "llm-middleware",
    name: "misbehave_test",
    title: "Misbehave (test)",
    description: "Test-only guardrail that traps, spins or denies on purpose.",
    params: Params,
    middleware: Misbehave,
}
