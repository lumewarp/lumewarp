//! Anthropic Messages translation for `/v1/messages`.
//!
//! The gateway offers Anthropic Messages to clients while its upstreams stay
//! OpenAI-compatible. A vLLM upstream answers `/v1/messages` natively and the
//! gateway passes it through (T2's meter and rewrite handle that path); every
//! other upstream gets a translated `/chat/completions` request and a
//! translated response.
//!
//! Everything here is pure: no network, no config snapshot, no metrics. The
//! proxy decides when to call [`request::to_chat`], [`response::from_chat`]
//! or [`stream::Transcoder`], and renders [`request::Invalid`] as a 400
//! `invalid_request_error`.

pub mod error;
pub mod request;
pub mod response;
pub mod stream;

/// An Anthropic message id for a translated response.
pub(crate) fn message_id() -> String {
    format!("msg_{}", uuid::Uuid::now_v7().simple())
}

/// An Anthropic `tool_use` id when the upstream did not supply one.
pub(crate) fn tool_id() -> String {
    format!("toolu_{}", uuid::Uuid::now_v7().simple())
}
