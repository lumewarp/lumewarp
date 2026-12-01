//! Single source of truth for proxied endpoints and their bounded labels.
use lumewarp_proto::config::v1::ModelType;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BodyKind {
    Json,
    Multipart,
}

pub struct Endpoint {
    pub path: &'static str,
    pub label: &'static str,
    pub model_type: ModelType,
    pub upstream_suffix: &'static str,
    pub body: BodyKind,
    /// The upstream URI is the server root (the base URL minus one trailing
    /// `/v1`), for vLLM's root-level endpoints.
    pub root: bool,
    /// The row Test now and a model's `chat_check` use for this type.
    pub probe: bool,
    /// Whether requests on this endpoint are billed (tokenize/detokenize are not).
    pub billable: bool,
    /// One line for the OpenAPI document (`openapi.rs`). Required here so an endpoint
    /// cannot be added without appearing in the API reference.
    pub summary: &'static str,
}

impl Endpoint {
    pub fn supports_stream_options(&self) -> bool {
        matches!(self.label, "chat_completions" | "completions")
    }
}

macro_rules! endpoints {
    ($(($path:literal, $label:literal, $kind:ident, $suffix:literal, $body:ident, $root:literal, $probe:literal, $billable:literal, $summary:literal)),* $(,)?) => {
        pub const ENDPOINTS: &[Endpoint] = &[$(Endpoint { path: $path, label: $label, model_type: ModelType::$kind, upstream_suffix: $suffix, body: BodyKind::$body, root: $root, probe: $probe, billable: $billable, summary: $summary }),*];
    };
}
endpoints! {
    ("/v1/chat/completions", "chat_completions", Llm, "/chat/completions", Json, false, true, true, "Chat completion"),
    ("/v1/completions", "completions", Llm, "/completions", Json, false, false, true, "Text completion"),
    ("/v1/embeddings", "embeddings", Embedding, "/embeddings", Json, false, true, true, "Embeddings"),
    ("/v1/responses", "responses", Llm, "/responses", Json, false, false, true, "Response (OpenAI Responses API)"),
    ("/v1/messages", "messages", Llm, "/messages", Json, false, false, true, "Anthropic Messages"),
    ("/v1/audio/transcriptions", "audio_transcriptions", Transcription, "/audio/transcriptions", Multipart, false, true, true, "Transcribe audio"),
    ("/v1/audio/translations", "audio_translations", Transcription, "/audio/translations", Multipart, false, false, true, "Translate audio to English text"),
    ("/v1/decisions", "decisions", Decision, "/decisions", Json, false, true, true, "Decision"),
    ("/v1/systemone", "systemone", Decision, "/systemone", Json, false, false, true, "System-one decision"),
    ("/vllm/rerank", "vllm_rerank", Passthrough, "/rerank", Json, true, false, true, "Rerank documents against a query"),
    ("/vllm/v1/rerank", "vllm_v1_rerank", Passthrough, "/v1/rerank", Json, true, false, true, "Rerank documents against a query (v1 path)"),
    ("/vllm/v2/rerank", "vllm_v2_rerank", Passthrough, "/v2/rerank", Json, true, false, true, "Rerank documents against a query (v2 path)"),
    ("/vllm/score", "vllm_score", Passthrough, "/score", Json, true, false, true, "Score text pairs"),
    ("/vllm/v1/score", "vllm_v1_score", Passthrough, "/v1/score", Json, true, false, true, "Score text pairs (v1 path)"),
    ("/vllm/pooling", "vllm_pooling", Passthrough, "/pooling", Json, true, false, true, "Pool embeddings"),
    ("/vllm/classify", "vllm_classify", Passthrough, "/classify", Json, true, false, true, "Classify text"),
    ("/vllm/tokenize", "vllm_tokenize", Passthrough, "/tokenize", Json, true, true, false, "Tokenize text"),
    ("/vllm/detokenize", "vllm_detokenize", Passthrough, "/detokenize", Json, true, false, false, "Detokenize tokens"),
}
pub const API_ENDPOINTS: [&str; ENDPOINTS.len() + 4] = {
    let mut labels = [""; ENDPOINTS.len() + 4];
    let mut i = 0;
    while i < ENDPOINTS.len() {
        labels[i] = ENDPOINTS[i].label;
        i += 1;
    }
    labels[ENDPOINTS.len()] = "models";
    labels[ENDPOINTS.len() + 1] = "healthz";
    labels[ENDPOINTS.len() + 2] = "metrics";
    labels[ENDPOINTS.len() + 3] = "other";
    labels
};
/// Whether `index` is the Anthropic Messages endpoint. A cheap label check
/// for the hot path: no allocation and no body parsing.
pub fn is_messages(index: usize) -> bool {
    ENDPOINTS
        .get(index)
        .is_some_and(|endpoint| endpoint.label == "messages")
}
pub fn endpoint_index(path: &str) -> usize {
    ENDPOINTS
        .iter()
        .position(|e| e.path == path)
        .unwrap_or(match path {
            "/v1/models" => ENDPOINTS.len(),
            "/healthz" => ENDPOINTS.len() + 1,
            "/metrics" => ENDPOINTS.len() + 2,
            _ => ENDPOINTS.len() + 3,
        })
}
pub fn type_name(kind: ModelType) -> &'static str {
    match kind {
        ModelType::Llm => "llm",
        ModelType::Embedding => "embedding",
        ModelType::Transcription => "transcription",
        ModelType::Decision => "decision",
        ModelType::Passthrough => "passthrough",
        ModelType::Unspecified => unreachable!("validated type"),
    }
}
