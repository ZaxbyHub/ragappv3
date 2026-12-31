import { apiClient } from "./core";

export type LlmTopology = "split" | "unified";
export type ReasoningControl = "auto" | "enable_thinking" | "reasoning" | "none";
export type ThinkingReasoningEffort = "" | "none" | "low" | "medium" | "high" | "max";

export interface SettingsResponse {
  // Server config
  port: number;
  data_dir: string;

  // Ollama config
  ollama_embedding_url: string;
  ollama_chat_url: string;

  // Model config
  embedding_model: string;
  chat_model: string;
  // Live-message cap (issue #991): the composer derives its client-side
  // bound from this value. Absent only against a pre-exposure backend
  // (mixed-version deploy) — the client treats absence as unknown and
  // blocks sends rather than guessing the bound.
  chat_message_max_chars?: number | null;

  // Instant mode (LM Studio)
  instant_chat_url?: string;
  instant_chat_model?: string;
  // Operator API keys (issue #622): write-only — the backend never echoes
  // them; chat_configured/instant_configured are role-safe server-computed
  // signals (safe to read at any role, unlike the redacted value fields).
  chat_api_key?: string;
  instant_api_key?: string;
  editorial_api_key?: string;
  chat_api_key_set?: boolean;
  instant_api_key_set?: boolean;
  editorial_api_key_set?: boolean;
  chat_configured?: boolean;
  instant_configured?: boolean;
  default_chat_mode?: 'instant' | 'thinking';
  ingestion_llm_mode?: 'instant' | 'thinking' | 'disabled';
  instant_initial_retrieval_top_k?: number;
  instant_reranker_top_n?: number;
  instant_memory_context_top_k?: number;
  instant_max_tokens?: number;
  thinking_max_tokens?: number;
  instant_enable_thinking?: boolean;

  // Chat-model topology: "unified" serves Thinking AND Instant from the
  // Thinking pair (ollama_chat_url / chat_model / chat_api_key); the
  // instant_* endpoint fields are then ignored by the backend.
  llm_topology?: LlmTopology;
  // How the chat template switches reasoning off (chat_template_kwargs).
  thinking_reasoning_control?: ReasoningControl;
  instant_reasoning_control?: ReasoningControl;
  editorial_reasoning_control?: ReasoningControl;
  // "" omits reasoning_effort from Thinking requests.
  thinking_reasoning_effort?: ThinkingReasoningEffort;

  // Editorial desk lane (Draft Room). Empty URL/model fall back to the
  // Thinking pair; redacted to "" below admin.
  editorial_chat_url?: string;
  editorial_chat_model?: string;
  editorial_enable_thinking?: boolean;

  // Provider residency / context contracts. lm_studio_ttl applies live;
  // the others apply at the next restart (startup priming).
  ollama_keep_alive?: string;
  ollama_num_ctx?: number;
  lm_studio_ttl?: number;
  lm_studio_context_length?: number;

  // Document processing (character-based)
  chunk_size_chars: number;
  chunk_overlap_chars: number;
  retrieval_top_k: number;

  // RAG config
  max_distance_threshold: number;
  retrieval_window: number;
  vector_metric: string;

  // Embedding prefixes
  embedding_doc_prefix: string;
  embedding_query_prefix: string;

  // Feature flags
  maintenance_mode: boolean;
  auto_scan_enabled: boolean;
  auto_scan_interval_minutes: number;
  enable_model_validation: boolean;

  // Embedding batch size
  embedding_batch_size: number;

  // Retrieval settings
  reranking_enabled?: boolean;
  reranker_url?: string;
  reranker_model?: string;
  initial_retrieval_top_k?: number;
  reranker_top_n?: number;
  hybrid_search_enabled?: boolean;
  hybrid_alpha?: number;

  // Wiki / Knowledge Compiler config (PR B)
  wiki_enabled?: boolean;
  wiki_compile_on_ingest?: boolean;
  wiki_compile_on_query?: boolean;
  wiki_compile_after_indexing?: boolean;
  wiki_lint_enabled?: boolean;

  // KMS / Knowledge Management config
  kms_enabled?: boolean;
  kms_compile_on_ingest?: boolean;

  // Draft Room — admin opt-in; gates the sidebar nav entry & workspace
  draft_room_enabled?: boolean;
  general_chat_enabled?: boolean;
  donsetch_url?: string;
  // The Donsetch key is write-only. Expose only whether one is configured.
  donsetch_api_key_set?: boolean;
  general_chat_embedded?: boolean;

  // Multimodal artifact enrichment (issue #461) — default off, fail-closed
  multimodal_enrichment_enabled?: boolean;
  multimodal_query_vision_enabled?: boolean;
  multimodal_allowed_model_origins?: string[];
  multimodal_chat_url?: string;
  multimodal_model?: string;
  multimodal_mode?: "thinking" | "instant";
  multimodal_timeout_seconds?: number;
  multimodal_concurrency?: number;
  multimodal_max_assets_per_batch?: number;
  multimodal_max_asset_bytes?: number;
  multimodal_max_total_payload_bytes?: number;
  multimodal_max_pixels?: number;
  multimodal_max_attempts?: number;
  multimodal_prompt_version?: string;
  multimodal_schema_version?: string;
  multimodal_impl_version?: string;

  // Optional LLM Wiki Curator config (PR B persists, PR C wires)
  wiki_llm_curator_enabled?: boolean;
  wiki_llm_curator_url?: string;
  wiki_llm_curator_model?: string;
  wiki_llm_curator_temperature?: number;
  wiki_llm_curator_max_input_chars?: number;
  wiki_llm_curator_max_output_tokens?: number;
  wiki_llm_curator_timeout_sec?: number;
  wiki_llm_curator_concurrency?: number;
  wiki_llm_curator_mode?: string;
  wiki_llm_curator_require_quote_match?: boolean;
  wiki_llm_curator_require_chunk_id?: boolean;
  wiki_llm_curator_run_on_ingest?: boolean;
  wiki_llm_curator_run_on_query?: boolean;
  wiki_llm_curator_run_on_manual?: boolean;

  /**
   * Per-field source map: which precedence level produced the
   * effective runtime value. Reflects actual lifespan order
   * (kv > env > default). Models tab uses this to label inputs
   * without disabling them on env presence.
   */
  effective_sources?: Record<string, "kv" | "env" | "default">;

  // Limits
  max_file_size_mb: number;
  allowed_extensions: string[];

  // CORS
  backend_cors_origins: string[];
}

export interface UpdateSettingsRequest {
  chunk_size_chars?: number;
  chunk_overlap_chars?: number;
  retrieval_top_k?: number;
  auto_scan_enabled?: boolean;
  auto_scan_interval_minutes?: number;
  max_distance_threshold?: number;
  retrieval_window?: number;
  vector_metric?: string;
  embedding_doc_prefix?: string;
  embedding_query_prefix?: string;
  embedding_batch_size?: number;
  // Retrieval settings
  reranking_enabled?: boolean;
  reranker_url?: string;
  reranker_model?: string;
  initial_retrieval_top_k?: number;
  reranker_top_n?: number;
  hybrid_search_enabled?: boolean;
  hybrid_alpha?: number;
  // Model connection settings
  ollama_embedding_url?: string;
  ollama_chat_url?: string;
  embedding_model?: string;
  chat_model?: string;
  // Instant mode (LM Studio)
  instant_chat_url?: string;
  instant_chat_model?: string;
  // Operator API keys (issue #622): write-only secrets persisted to
  // settings_kv; an empty string clears a stored key.
  chat_api_key?: string;
  instant_api_key?: string;
  editorial_api_key?: string;
  default_chat_mode?: 'instant' | 'thinking';
  ingestion_llm_mode?: 'instant' | 'thinking' | 'disabled';
  instant_initial_retrieval_top_k?: number;
  instant_reranker_top_n?: number;
  instant_memory_context_top_k?: number;
  instant_max_tokens?: number;
  thinking_max_tokens?: number;
  instant_enable_thinking?: boolean;
  // Chat-model topology + reasoning controls
  llm_topology?: LlmTopology;
  thinking_reasoning_control?: ReasoningControl;
  instant_reasoning_control?: ReasoningControl;
  editorial_reasoning_control?: ReasoningControl;
  thinking_reasoning_effort?: ThinkingReasoningEffort;
  // Editorial desk lane
  editorial_chat_url?: string;
  editorial_chat_model?: string;
  editorial_enable_thinking?: boolean;
  // Provider residency / context contracts
  ollama_keep_alive?: string;
  ollama_num_ctx?: number;
  lm_studio_ttl?: number;
  lm_studio_context_length?: number;
  // Wiki / Knowledge Compiler config
  wiki_enabled?: boolean;
  wiki_compile_on_ingest?: boolean;
  wiki_compile_on_query?: boolean;
  wiki_compile_after_indexing?: boolean;
  wiki_lint_enabled?: boolean;
  // KMS / Knowledge Management config
  kms_enabled?: boolean;
  kms_compile_on_ingest?: boolean;
  // Draft Room — admin opt-in; gates the sidebar nav entry & workspace
  draft_room_enabled?: boolean;
  general_chat_enabled?: boolean;
  donsetch_url?: string;
  // Write-only Bearer token; an empty string explicitly clears the saved key.
  // Keep it out of the settings response and browser form store.
  donsetch_api_key?: string;
  // Multimodal artifact enrichment (issue #461)
  multimodal_enrichment_enabled?: boolean;
  multimodal_query_vision_enabled?: boolean;
  multimodal_allowed_model_origins?: string[];
  multimodal_chat_url?: string;
  multimodal_model?: string;
  multimodal_mode?: "thinking" | "instant";
  multimodal_timeout_seconds?: number;
  multimodal_concurrency?: number;
  multimodal_max_assets_per_batch?: number;
  multimodal_max_asset_bytes?: number;
  multimodal_max_total_payload_bytes?: number;
  multimodal_max_pixels?: number;
  multimodal_max_attempts?: number;
  multimodal_prompt_version?: string;
  multimodal_schema_version?: string;
  multimodal_impl_version?: string;
  // Optional LLM Wiki Curator config
  wiki_llm_curator_enabled?: boolean;
  wiki_llm_curator_url?: string;
  wiki_llm_curator_model?: string;
  wiki_llm_curator_temperature?: number;
  wiki_llm_curator_max_input_chars?: number;
  wiki_llm_curator_max_output_tokens?: number;
  wiki_llm_curator_timeout_sec?: number;
  wiki_llm_curator_concurrency?: number;
  wiki_llm_curator_mode?: string;
  wiki_llm_curator_require_quote_match?: boolean;
  wiki_llm_curator_require_chunk_id?: boolean;
  wiki_llm_curator_run_on_ingest?: boolean;
  wiki_llm_curator_run_on_query?: boolean;
  wiki_llm_curator_run_on_manual?: boolean;
}

export interface CuratorTestResult {
  ok: boolean;
  model: string;
  latency_ms: number | null;
  error: string | null;
}

export interface DonsetchTestResult {
  ok: boolean;
}

export async function getSettings(): Promise<SettingsResponse> {
  const response = await apiClient.get<SettingsResponse>("/settings");
  return response.data;
}

export interface ProbeEndpointResult {
  status: "ok" | "unreachable" | "model_mismatch";
  detail: string;
}

export interface ProbeEndpointRequest {
  target: "thinking" | "instant";
  base_url: string;
  model: string;
  api_key?: string;
}

/** Probe an operator-supplied endpoint before saving (issue #622, AC3). */
export async function probeModelEndpoint(
  request: ProbeEndpointRequest
): Promise<ProbeEndpointResult> {
  const response = await apiClient.post<ProbeEndpointResult>(
    "/settings/probe",
    request
  );
  return response.data;
}

export async function testCuratorConnection(
  url?: string,
  model?: string,
): Promise<CuratorTestResult> {
  const body: Record<string, string> = {};
  if (url !== undefined) body.url = url;
  if (model !== undefined) body.model = model;
  const response = await apiClient.post<CuratorTestResult>(
    "/settings/curator/test",
    body,
  );
  return response.data;
}

/** Test the saved Donsetch endpoint and key without sending form values. */
export async function testDonsetchConnection(): Promise<DonsetchTestResult> {
  const response = await apiClient.post<DonsetchTestResult>(
    "/general-chat/test-donsetch",
  );
  return response.data;
}

/** Run the explicitly requested public search and page-read probe against saved Donsetch config. */
export async function probeDonsetchPublicAccess(): Promise<DonsetchTestResult> {
  const response = await apiClient.post<DonsetchTestResult>(
    "/general-chat/probe-donsetch",
  );
  return response.data;
}

export async function updateSettings(
  request: UpdateSettingsRequest
): Promise<SettingsResponse> {
  const response = await apiClient.put<SettingsResponse>("/settings", request);
  return response.data;
}
