/** The gateway's endpoint labels, as the usage API filters them. */
export const ENDPOINTS = [
  { value: "chat_completions", label: "Chat completions" },
  { value: "completions", label: "Completions" },
  { value: "responses", label: "Responses" },
  { value: "messages", label: "Messages" },
  { value: "embeddings", label: "Embeddings" },
  { value: "audio_transcriptions", label: "Audio transcriptions" },
  { value: "audio_translations", label: "Audio translations" },
  { value: "decisions", label: "Decisions" },
  { value: "systemone", label: "SystemOne" },
  { value: "vllm_rerank", label: "vLLM rerank" },
  { value: "vllm_v1_rerank", label: "vLLM v1 rerank" },
  { value: "vllm_v2_rerank", label: "vLLM v2 rerank" },
  { value: "vllm_score", label: "vLLM score" },
  { value: "vllm_v1_score", label: "vLLM v1 score" },
  { value: "vllm_pooling", label: "vLLM pooling" },
  { value: "vllm_classify", label: "vLLM classify" },
  { value: "vllm_tokenize", label: "vLLM tokenize" },
  { value: "vllm_detokenize", label: "vLLM detokenize" },
];
export const endpointLabel = (value: string | null | undefined) => ENDPOINTS.find((e) => e.value === value)?.label ?? value ?? "—";
