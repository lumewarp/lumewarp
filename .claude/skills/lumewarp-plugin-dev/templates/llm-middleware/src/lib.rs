//! `my_llm_middleware`: refuses an LLM request whose body contains a keyword.
//!
//! A guardrail runs on the request path before routing. It sees the request
//! body and returns `allow`, a replacement body, or a `deny`; the gateway
//! applies the guardrail's mode (`enforce`/`monitor`) and `on_error` to the
//! answer. There is no host import and no I/O.

use lumewarp_plugin_sdk::{
    llm_types, register, ConfigError, ConfigureLlmMiddleware, LlmMiddleware,
};
use schemars::JsonSchema;
use serde::Deserialize;

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Params {
    /// The keyword that makes a request be denied.
    #[schemars(title = "Keyword")]
    pub keyword: String,
}

#[derive(Debug)]
pub struct MyLlmMiddleware {
    keyword: String,
}

impl ConfigureLlmMiddleware<Params> for MyLlmMiddleware {
    fn configure(_: &llm_types::PolicyInfo, params: Params) -> Result<Self, ConfigError> {
        if params.keyword.is_empty() || params.keyword.len() > 128 {
            return Err(ConfigError("keyword must be 1..=128 bytes".into()));
        }
        Ok(Self {
            keyword: params.keyword,
        })
    }
}

impl LlmMiddleware for MyLlmMiddleware {
    fn on_request(
        &self,
        _request: llm_types::RequestInfo,
        body: Vec<u8>,
    ) -> Result<llm_types::RequestAction, llm_types::Deny> {
        if String::from_utf8_lossy(&body).contains(&self.keyword) {
            return Err(llm_types::Deny {
                // A span attribute: `[a-z0-9_-]`, at most 64 bytes.
                category: "keyword".into(),
                message: "the request was refused by policy".into(),
            });
        }
        Ok(llm_types::RequestAction::Allow)
    }
}

register! {
    kind: "llm-middleware",
    name: "my_llm_middleware",
    title: "Deny a keyword",
    description: "Deny an LLM request whose body contains a keyword.",
    params: Params,
    middleware: MyLlmMiddleware,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plugin() -> MyLlmMiddleware {
        MyLlmMiddleware {
            keyword: "forbidden".into(),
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

    #[test]
    fn a_body_with_the_keyword_is_denied() {
        let deny = plugin()
            .on_request(
                request(),
                br#"{"messages":[{"content":"forbidden"}]}"#.to_vec(),
            )
            .unwrap_err();
        assert_eq!(deny.category, "keyword");
        assert_eq!(deny.message, "the request was refused by policy");
    }

    #[test]
    fn any_other_body_is_allowed() {
        assert!(matches!(
            plugin()
                .on_request(request(), br#"{"messages":[{"content":"hello"}]}"#.to_vec())
                .unwrap(),
            llm_types::RequestAction::Allow
        ));
    }

    #[test]
    fn configure_refuses_an_empty_keyword() {
        let error = MyLlmMiddleware::configure(
            &llm_types::PolicyInfo {
                id: "g".into(),
                name: "g".into(),
                params_json: "{}".into(),
            },
            Params {
                keyword: String::new(),
            },
        )
        .unwrap_err();
        assert!(error.0.contains("keyword"));
    }
}
