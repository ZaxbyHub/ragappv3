/**
 * PR B: settings store regression tests for the redesigned dirty/discard
 * snapshot logic and curator validation.
 *
 * Covers:
 *   - Initial dirty count is zero after initializeForm.
 *   - Editing a field flips dirtyFields to include exactly that key.
 *   - dirtyByTab correctly partitions across tabs (using FIELD_TAB).
 *   - discard restores the snapshot and zeroes dirty.
 *   - validateForm flags curator-enabled-without-url/model.
 *   - validateForm enforces curator numeric ranges.
 *   - hasChanges follows dirtyFields rather than the old cascade.
 */
import { describe, it, expect, beforeEach } from "vitest";
import {
  useSettingsStore,
  type SettingsFormData,
} from "./useSettingsStore";
import type { SettingsResponse } from "@/lib/api";

function baseSettings(): SettingsResponse {
  return {
    port: 9090,
    data_dir: "/tmp/data",
    ollama_embedding_url: "http://localhost:11434",
    ollama_chat_url: "http://localhost:11434",
    instant_chat_url: "http://localhost:1234",
    embedding_model: "harrier",
    chat_model: "llama3",
    instant_chat_model: "tinyllm",
    default_chat_mode: "thinking",
    instant_initial_retrieval_top_k: 10,
    instant_reranker_top_n: 4,
    instant_memory_context_top_k: 2,
    instant_max_tokens: 4096,
    thinking_max_tokens: 32768,
    chunk_size_chars: 2000,
    chunk_overlap_chars: 200,
    retrieval_top_k: 5,
    max_distance_threshold: 0.7,
    retrieval_window: 1,
    vector_metric: "cosine",
    embedding_doc_prefix: "Passage: ",
    embedding_query_prefix: "Query: ",
    maintenance_mode: false,
    auto_scan_enabled: false,
    auto_scan_interval_minutes: 60,
    enable_model_validation: false,
    embedding_batch_size: 64,
    reranking_enabled: false,
    reranker_url: "",
    reranker_model: "",
    initial_retrieval_top_k: 20,
    reranker_top_n: 5,
    hybrid_search_enabled: false,
    hybrid_alpha: 0.5,
    wiki_enabled: true,
    wiki_compile_on_ingest: true,
    wiki_compile_on_query: true,
    wiki_compile_after_indexing: true,
    wiki_lint_enabled: true,
    wiki_llm_curator_enabled: false,
    wiki_llm_curator_url: "",
    wiki_llm_curator_model: "",
    wiki_llm_curator_temperature: 0.0,
    wiki_llm_curator_max_input_chars: 6000,
    wiki_llm_curator_max_output_tokens: 2048,
    wiki_llm_curator_timeout_sec: 120,
    wiki_llm_curator_concurrency: 1,
    wiki_llm_curator_mode: "draft",
    wiki_llm_curator_require_quote_match: true,
    wiki_llm_curator_require_chunk_id: true,
    wiki_llm_curator_run_on_ingest: true,
    wiki_llm_curator_run_on_query: false,
    wiki_llm_curator_run_on_manual: true,
    effective_sources: { ollama_chat_url: "kv", instant_chat_model: "env" },
    max_file_size_mb: 100,
    allowed_extensions: [".pdf", ".txt"],
    backend_cors_origins: ["http://localhost:3000"],
  } as unknown as SettingsResponse;
}

beforeEach(() => {
  useSettingsStore.getState().resetState();
});

describe("useSettingsStore (PR B)", () => {
  it("initializes the snapshot so dirtyFields is empty after load", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    expect(useSettingsStore.getState().dirtyFields().size).toBe(0);
    expect(useSettingsStore.getState().hasChanges()).toBe(false);
  });

  it("editing a single field marks exactly that field dirty", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore.getState().updateFormField("retrieval_top_k", 17);
    const dirty = useSettingsStore.getState().dirtyFields();
    expect(dirty.size).toBe(1);
    expect(dirty.has("retrieval_top_k")).toBe(true);
    expect(useSettingsStore.getState().hasChanges()).toBe(true);
  });

  it("dirtyByTab partitions across tabs correctly", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore.getState().updateFormField("retrieval_top_k", 17); // retrieval
    useSettingsStore.getState().updateFormField("chat_model", "newmodel"); // models
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_enabled", true); // wiki
    const tabs = useSettingsStore.getState().dirtyByTab();
    expect(tabs.retrieval).toBe(1);
    expect(tabs.models).toBe(1);
    expect(tabs.wiki).toBe(1);
    expect(tabs.documents).toBe(0);
    expect(tabs.maintenance).toBe(0);
    expect(tabs.overview).toBe(0);
  });

  it("tracks instant model settings as model-tab changes", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore
      .getState()
      .updateFormField("instant_chat_model", "faster-model");
    useSettingsStore.getState().updateFormField("default_chat_mode", "instant");
    useSettingsStore
      .getState()
      .updateFormField("instant_initial_retrieval_top_k", 8);
    const dirty = useSettingsStore.getState().dirtyFields();
    expect(dirty.has("instant_chat_model")).toBe(true);
    expect(dirty.has("default_chat_mode")).toBe(true);
    expect(dirty.has("instant_initial_retrieval_top_k")).toBe(true);
    expect(useSettingsStore.getState().dirtyByTab().models).toBe(3);
    expect(useSettingsStore.getState().dirtyByTab().retrieval).toBe(0);
  });

  it("discard restores the snapshot and clears dirty + errors", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore.getState().updateFormField("retrieval_top_k", 17);
    useSettingsStore.getState().updateFormField("chat_model", "newmodel");
    useSettingsStore.getState().setErrors({ retrieval_top_k: "bad" });
    expect(useSettingsStore.getState().hasChanges()).toBe(true);

    useSettingsStore.getState().discard();
    expect(useSettingsStore.getState().hasChanges()).toBe(false);
    expect(useSettingsStore.getState().dirtyFields().size).toBe(0);
    expect(useSettingsStore.getState().formData.retrieval_top_k).toBe(5);
    expect(useSettingsStore.getState().formData.chat_model).toBe("llama3");
    expect(useSettingsStore.getState().errors).toEqual({});
  });

  it("validateForm flags curator-enabled-without-url-or-model", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_enabled", true);
    const ok = useSettingsStore.getState().validateForm();
    expect(ok).toBe(false);
    const errs = useSettingsStore.getState().errors;
    expect(errs.wiki_llm_curator_url).toBeTruthy();
    expect(errs.wiki_llm_curator_model).toBeTruthy();
  });

  it("validateForm passes when curator enabled with url + model", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_enabled", true);
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_url", "https://api.example.com");
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_model", "qwen-1b");
    const ok = useSettingsStore.getState().validateForm();
    expect(ok).toBe(true);
  });

  it("validateForm rejects out-of-range curator numeric fields", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_temperature", 2.5);
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_max_input_chars", 100);
    useSettingsStore
      .getState()
      .updateFormField("wiki_llm_curator_concurrency", 99);
    useSettingsStore.getState().validateForm();
    const errs = useSettingsStore.getState().errors;
    expect(errs.wiki_llm_curator_temperature).toBeTruthy();
    expect(errs.wiki_llm_curator_max_input_chars).toBeTruthy();
    expect(errs.wiki_llm_curator_concurrency).toBeTruthy();
  });

  it("validateForm rejects unknown curator mode", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore
      .getState()
      .updateFormField(
        "wiki_llm_curator_mode" as keyof SettingsFormData,
        "yolo" as never,
      );
    const ok = useSettingsStore.getState().validateForm();
    expect(ok).toBe(false);
    expect(
      useSettingsStore.getState().errors.wiki_llm_curator_mode,
    ).toBeTruthy();
  });

  it("validateForm rejects invalid instant model settings", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore.getState().updateFormField("instant_chat_url", "localhost:1234");
    useSettingsStore.getState().updateFormField("instant_chat_model", "");
    useSettingsStore
      .getState()
      .updateFormField("default_chat_mode", "instant");
    useSettingsStore.getState().updateFormField("instant_max_tokens", 1.5);
    useSettingsStore.getState().updateFormField("thinking_max_tokens", 0);
    const ok = useSettingsStore.getState().validateForm();
    expect(ok).toBe(false);
    const errs = useSettingsStore.getState().errors;
    expect(errs.instant_chat_url).toBeTruthy();
    expect(errs.instant_chat_model).toBeTruthy();
    expect(errs.instant_max_tokens).toBeTruthy();
    expect(errs.thinking_max_tokens).toBeTruthy();
  });

  it("validateForm allows thinking mode without an instant model", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore.getState().updateFormField("instant_chat_model", "");
    const ok = useSettingsStore.getState().validateForm();
    expect(ok).toBe(true);
    expect(useSettingsStore.getState().errors.instant_chat_model).toBeUndefined();
  });

  it("validateForm rejects unknown default chat mode", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore
      .getState()
      .updateFormField("default_chat_mode", "turbo" as never);
    const ok = useSettingsStore.getState().validateForm();
    expect(ok).toBe(false);
    expect(useSettingsStore.getState().errors.default_chat_mode).toBeTruthy();
  });

  it("draft_room_enabled defaults to false when absent from the settings response", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    expect(useSettingsStore.getState().formData.draft_room_enabled).toBe(false);
  });

  it("draft_room_enabled round-trips through initializeForm, dirty tracking, and the maintenance tab", () => {
    useSettingsStore
      .getState()
      .initializeForm({ ...baseSettings(), draft_room_enabled: true });
    expect(useSettingsStore.getState().formData.draft_room_enabled).toBe(true);
    expect(useSettingsStore.getState().dirtyFields().size).toBe(0);

    useSettingsStore.getState().updateFormField("draft_room_enabled", false);
    const dirty = useSettingsStore.getState().dirtyFields();
    expect(dirty.has("draft_room_enabled")).toBe(true);
    expect(useSettingsStore.getState().dirtyByTab().maintenance).toBe(1);

    useSettingsStore.getState().discard();
    expect(useSettingsStore.getState().formData.draft_room_enabled).toBe(true);
    expect(useSettingsStore.getState().hasChanges()).toBe(false);
  });

  it("save snapshot resync via initializeForm zeroes dirty after persist round-trip", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    useSettingsStore.getState().updateFormField("retrieval_top_k", 11);
    expect(useSettingsStore.getState().hasChanges()).toBe(true);
    // Simulate the post-save flow: SettingsPage calls initializeForm with
    // the freshly-persisted settings.
    const persisted = { ...baseSettings(), retrieval_top_k: 11 };
    useSettingsStore.getState().initializeForm(persisted);
    expect(useSettingsStore.getState().hasChanges()).toBe(false);
  });
});

describe("useSettingsStore chat topology + provider contracts", () => {
  it("defaults the new fields to the backend defaults when absent from the response", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    const d = useSettingsStore.getState().formData;
    expect(d.llm_topology).toBe("split");
    expect(d.thinking_reasoning_control).toBe("auto");
    expect(d.instant_reasoning_control).toBe("auto");
    expect(d.editorial_reasoning_control).toBe("enable_thinking");
    expect(d.thinking_reasoning_effort).toBe("high");
    expect(d.editorial_chat_url).toBe("");
    expect(d.editorial_chat_model).toBe("");
    expect(d.editorial_enable_thinking).toBe(false);
    expect(d.ollama_keep_alive).toBe("-1");
    expect(d.ollama_num_ctx).toBe(4096);
    expect(d.lm_studio_ttl).toBe(86400);
    expect(d.lm_studio_context_length).toBe(4096);
  });

  it("decodes persisted values, keeps the empty reasoning effort, and maps unknowns to defaults", () => {
    useSettingsStore.getState().initializeForm({
      ...baseSettings(),
      llm_topology: "unified",
      thinking_reasoning_control: "reasoning",
      instant_reasoning_control: "bogus" as never,
      editorial_reasoning_control: "none",
      thinking_reasoning_effort: "",
      editorial_chat_url: "http://editor.local",
      editorial_chat_model: "editor",
      editorial_enable_thinking: true,
      ollama_keep_alive: "30m",
      ollama_num_ctx: 8192,
      lm_studio_ttl: 600,
      lm_studio_context_length: 16384,
    });
    const d = useSettingsStore.getState().formData;
    expect(d.llm_topology).toBe("unified");
    expect(d.thinking_reasoning_control).toBe("reasoning");
    expect(d.instant_reasoning_control).toBe("auto");
    expect(d.editorial_reasoning_control).toBe("none");
    expect(d.thinking_reasoning_effort).toBe("");
    expect(d.editorial_chat_url).toBe("http://editor.local");
    expect(d.editorial_chat_model).toBe("editor");
    expect(d.editorial_enable_thinking).toBe(true);
    expect(d.ollama_keep_alive).toBe("30m");
    expect(d.ollama_num_ctx).toBe(8192);
    expect(d.lm_studio_ttl).toBe(600);
    expect(d.lm_studio_context_length).toBe(16384);
    expect(useSettingsStore.getState().dirtyFields().size).toBe(0);
  });

  it("maps every new field to the models tab", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    const s = useSettingsStore.getState();
    s.updateFormField("llm_topology", "unified");
    s.updateFormField("thinking_reasoning_effort", "");
    s.updateFormField("editorial_chat_model", "editor");
    s.updateFormField("lm_studio_ttl", 60);
    expect(useSettingsStore.getState().dirtyByTab().models).toBe(4);
  });

  it("does not require instant_chat_model in unified topology with default mode instant", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    const s = useSettingsStore.getState();
    s.updateFormField("llm_topology", "unified");
    s.updateFormField("default_chat_mode", "instant");
    s.updateFormField("instant_chat_model", "");
    s.updateFormField("instant_chat_url", "");
    expect(useSettingsStore.getState().validateForm()).toBe(true);
    expect(useSettingsStore.getState().errors.instant_chat_model).toBeUndefined();
  });

  it("requires the Thinking chat model instead in unified topology with default mode instant", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    const s = useSettingsStore.getState();
    s.updateFormField("llm_topology", "unified");
    s.updateFormField("default_chat_mode", "instant");
    s.updateFormField("chat_model", "  ");
    expect(useSettingsStore.getState().validateForm()).toBe(false);
    const errs = useSettingsStore.getState().errors;
    expect(errs.chat_model).toBeTruthy();
    expect(errs.instant_chat_model).toBeUndefined();
  });

  it("still requires instant_chat_model in split topology with default mode instant", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    const s = useSettingsStore.getState();
    s.updateFormField("default_chat_mode", "instant");
    s.updateFormField("instant_chat_model", "");
    expect(useSettingsStore.getState().validateForm()).toBe(false);
    expect(useSettingsStore.getState().errors.instant_chat_model).toBeTruthy();
  });

  it("switching topology re-syncs the dependent model errors (UI-030)", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    const s = useSettingsStore.getState();
    s.updateFormField("default_chat_mode", "instant");
    s.updateFormField("instant_chat_model", "");
    s.updateFormField("instant_chat_url", "localhost:1234");
    useSettingsStore.getState().validateForm();
    expect(useSettingsStore.getState().errors.instant_chat_model).toBeTruthy();
    expect(useSettingsStore.getState().errors.instant_chat_url).toBeTruthy();

    useSettingsStore.getState().updateFormField("llm_topology", "unified");
    const errs = useSettingsStore.getState().errors;
    expect(errs.instant_chat_model).toBeUndefined();
    expect(errs.instant_chat_url).toBeUndefined();
  });

  it("validates the editorial URL only when non-empty", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    expect(useSettingsStore.getState().validateForm()).toBe(true);

    useSettingsStore.getState().updateFormField("editorial_chat_url", "editor.local:8000");
    expect(useSettingsStore.getState().validateForm()).toBe(false);
    expect(useSettingsStore.getState().errors.editorial_chat_url).toBe(
      "URL must start with http:// or https://",
    );

    // Editing re-syncs the planted error away once the value is valid.
    useSettingsStore
      .getState()
      .updateFormField("editorial_chat_url", "https://editor.local:8000");
    expect(useSettingsStore.getState().errors.editorial_chat_url).toBeUndefined();
    expect(useSettingsStore.getState().validateForm()).toBe(true);
  });

  it("rejects non-positive residency integers and an empty keep-alive", () => {
    useSettingsStore.getState().initializeForm(baseSettings());
    const s = useSettingsStore.getState();
    s.updateFormField("ollama_num_ctx", 0);
    s.updateFormField("lm_studio_ttl", 1.5);
    s.updateFormField("lm_studio_context_length", -4);
    s.updateFormField("ollama_keep_alive", "   ");
    expect(useSettingsStore.getState().validateForm()).toBe(false);
    const errs = useSettingsStore.getState().errors;
    expect(errs.ollama_num_ctx).toBeTruthy();
    expect(errs.lm_studio_ttl).toBeTruthy();
    expect(errs.lm_studio_context_length).toBeTruthy();
    expect(errs.ollama_keep_alive).toBeTruthy();
  });
});
