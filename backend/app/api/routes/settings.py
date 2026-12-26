import asyncio
import json
import logging
import os
import sqlite3
import threading
from typing import Optional
from urllib.parse import urlparse

import anyio.from_thread
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import DotEnvSettingsSource, EnvSettingsSource, SettingsError

from app.api.deps import get_csrf_manager, get_current_active_user, get_db, require_role
from app.config import (
    EMBEDDING_MAX_TEXT_CHARS,
    LLM_TOPOLOGIES,
    REASONING_CONTROLS,
    REASONING_EFFORTS,
    VECTOR_METRICS,
    apply_legacy_settings_conversion,
    canonicalize_vector_metric,
    settings,
    settings_publication_lock,
)
from app.limiter import limiter
from app.security import CSRFManager, csrf_protect, issue_csrf_token
from app.services.kms_compile_processor import KMSCompileProcessor
from app.services.model_provider_policy import ProviderPolicyError, _parse_strict_origin
from app.services.ssrf import URLBlocked, assert_url_safe
from app.services.ssrf_transport import SSRFSafeTransport
from app.services.vector_store import readiness_guard

router = APIRouter()

logger = logging.getLogger(__name__)


def _validate_model_url_shape(v):
    """Shared shape check for the model endpoint URLs on ``SettingsUpdate``."""
    if v is None:
        return v
    if not isinstance(v, str) or len(v) > 2048:
        raise ValueError("URL must be a string up to 2048 characters")
    v = v.strip()
    if v and not v.startswith(("http://", "https://")):
        raise ValueError("URL must start with http:// or https://")
    if "@" in v:
        raise ValueError("URL must not contain credentials (@)")
    return v


def _validate_api_key(value: Optional[str]) -> Optional[str]:
    if value is not None:
        if len(value) > 4096:
            raise ValueError("api_key must be at most 4096 characters")
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("must not contain control characters")
    return value


class SettingsUpdate(BaseModel):
    # Legacy fields (deprecated, still supported for backward compatibility)
    chunk_size: Optional[int] = None
    chunk_overlap: Optional[int] = None
    max_context_chunks: Optional[int] = None
    rag_relevance_threshold: Optional[float] = None
    vector_top_k: Optional[int] = None

    # New character-based fields
    chunk_size_chars: Optional[int] = None
    chunk_overlap_chars: Optional[int] = None
    retrieval_top_k: Optional[int] = None
    vector_metric: Optional[str] = None
    max_distance_threshold: Optional[float] = None
    embedding_doc_prefix: Optional[str] = None
    embedding_query_prefix: Optional[str] = None
    retrieval_window: Optional[int] = None
    embedding_batch_size: Optional[int] = None
    # Embedding batching / cache / near-dup / orphan rescan (issue #513)
    embedding_batch_max_chars: Optional[int] = None
    embedding_cache_max_entries: Optional[int] = None
    near_dup_threshold: Optional[float] = None
    orphan_rescan_interval_seconds: Optional[float] = None

    # Job-lease knobs (issue #559; the *_job_lease_enabled switches are
    # env-only by design and deliberately absent here)
    jobs_heartbeat_interval_seconds: Optional[float] = None
    jobs_lease_reclaim_timeout_seconds: Optional[float] = None
    jobs_max_attempts: Optional[int] = None
    # Reindex stall watchdog budget (issue #1010); same five-point wiring
    # as the sibling job-lease knobs above.
    jobs_stall_timeout_seconds: Optional[float] = None

    # Reranker config
    reranker_url: Optional[str] = None
    reranker_model: Optional[str] = None
    reranking_enabled: Optional[bool] = None
    reranker_top_n: Optional[int] = None
    initial_retrieval_top_k: Optional[int] = None

    # Retrieval scheduling + prompt budget (issue #511)
    retrieval_consolidated_rerank: Optional[bool] = None
    retrieval_kms_overlap: Optional[bool] = None
    prompt_budget_enabled: Optional[bool] = None
    model_context_tokens: Optional[int] = None
    prompt_reserve_output_tokens: Optional[int] = None
    redis_io_timeout_seconds: Optional[float] = None
    context_distiller_max_sentences: Optional[int] = None

    # Hybrid search config
    hybrid_search_enabled: Optional[bool] = None
    hybrid_alpha: Optional[float] = None

    # Ollama and model config
    ollama_embedding_url: Optional[str] = None
    ollama_chat_url: Optional[str] = None
    embedding_model: Optional[str] = None
    chat_model: Optional[str] = None

    # Instant mode (LM Studio on local GPU)
    instant_chat_url: Optional[str] = None
    instant_chat_model: Optional[str] = None
    # Operator-supplied API keys for keyed remote providers (issue #622).
    # Write-only secrets: persisted to settings_kv, never echoed by GET,
    # redacted below admin, never logged. An empty string clears.
    chat_api_key: Optional[str] = None
    instant_api_key: Optional[str] = None
    editorial_api_key: Optional[str] = Field(default=None, repr=False)
    default_chat_mode: Optional[str] = None
    ingestion_llm_mode: Optional[str] = None

    # Per-mode retrieval overrides
    instant_initial_retrieval_top_k: Optional[int] = None
    instant_reranker_top_n: Optional[int] = None
    instant_memory_context_top_k: Optional[int] = None
    instant_max_tokens: Optional[int] = None
    thinking_max_tokens: Optional[int] = None
    assistant_message_max_chars: Optional[int] = None
    instant_enable_thinking: Optional[bool] = None
    thinking_request_timeout_seconds: Optional[float] = None
    editorial_request_timeout_seconds: Optional[float] = None
    instant_request_timeout_seconds: Optional[float] = None

    # Chat-model topology + reasoning controls (unified hybrid model support)
    llm_topology: Optional[str] = None
    thinking_reasoning_control: Optional[str] = None
    instant_reasoning_control: Optional[str] = None
    thinking_reasoning_effort: Optional[str] = None

    # Editorial desk lane (Draft Room copy/standards/fact). Empty URL/model
    # fall back to the Thinking pair.
    editorial_chat_url: Optional[str] = None
    editorial_chat_model: Optional[str] = None
    editorial_enable_thinking: Optional[bool] = None
    editorial_reasoning_control: Optional[str] = None

    # Provider residency / context contracts (issue #571). ttl applies live;
    # keep_alive / num_ctx / context_length apply at the next startup priming.
    ollama_keep_alive: Optional[str] = None
    ollama_num_ctx: Optional[int] = None
    lm_studio_ttl: Optional[int] = None
    lm_studio_context_length: Optional[int] = None

    # Instant-mode latency skips (trade quality for speed in Instant mode only)
    instant_skip_query_transformation: Optional[bool] = None
    instant_skip_retrieval_evaluation: Optional[bool] = None
    instant_skip_distillation_synthesis: Optional[bool] = None
    instant_skip_followup_rewrite: Optional[bool] = None

    # Feature flags (still supported)
    auto_scan_enabled: Optional[bool] = None
    auto_scan_interval_minutes: Optional[int] = None
    maintenance_mode: Optional[bool] = None
    enable_model_validation: Optional[bool] = None

    # Wiki / Knowledge Compiler config
    wiki_enabled: Optional[bool] = None
    wiki_compile_on_ingest: Optional[bool] = None
    wiki_compile_on_query: Optional[bool] = None
    wiki_compile_after_indexing: Optional[bool] = None
    wiki_lint_enabled: Optional[bool] = None

    # Optional LLM Wiki Curator config
    wiki_llm_curator_enabled: Optional[bool] = None
    wiki_llm_curator_url: Optional[str] = None
    wiki_llm_curator_model: Optional[str] = None
    wiki_llm_curator_temperature: Optional[float] = None
    wiki_llm_curator_max_input_chars: Optional[int] = None
    wiki_llm_curator_max_output_tokens: Optional[int] = None
    wiki_llm_curator_timeout_sec: Optional[float] = None
    wiki_llm_curator_concurrency: Optional[int] = None
    wiki_llm_curator_mode: Optional[str] = None
    wiki_llm_curator_require_quote_match: Optional[bool] = None
    wiki_llm_curator_require_chunk_id: Optional[bool] = None
    wiki_llm_curator_run_on_ingest: Optional[bool] = None
    wiki_llm_curator_run_on_query: Optional[bool] = None
    wiki_llm_curator_run_on_manual: Optional[bool] = None

    # KMS / Knowledge Management config
    kms_enabled: Optional[bool] = None
    kms_compile_on_ingest: Optional[bool] = None

    # Draft Room (feature gate — spec: admin opt-in, specs/draft-room/SPEC.md §15)
    draft_room_enabled: Optional[bool] = None
    general_chat_enabled: Optional[bool] = None
    donsetch_url: Optional[str] = None
    donsetch_api_key: Optional[str] = Field(default=None, repr=False)

    @field_validator("donsetch_api_key")
    @classmethod
    def validate_donsetch_api_key(cls, value):
        if value is None:
            return value
        if len(value) > 2048:
            raise ValueError("Donsetch API key must be at most 2048 characters")
        if any(
            not (0x21 <= ord(char) <= 0x7E) or char in {'"', "\\"}
            for char in value
        ):
            raise ValueError("Donsetch API key must contain visible ASCII characters only")
        return value

    @model_validator(mode="after")
    def validate_donsetch_key_mode_and_binding(self):
        if self.donsetch_api_key is None:
            return self
        if os.getenv("GENERAL_CHAT_EMBEDDED") != "1":
            raise ValueError("Donsetch API keys are available only in embedded General Chat mode")
        if self.donsetch_api_key and not self.donsetch_url:
            raise ValueError("Submit donsetch_url with the Donsetch API key")
        return self

    @field_validator("donsetch_url")
    @classmethod
    def validate_donsetch(cls, value):
        from app.general_access import approved_endpoint

        if value and not approved_endpoint(value):
            if os.getenv("GENERAL_CHAT_EMBEDDED") == "1":
                raise ValueError("Use a valid HTTP(S) Donsetch MCP URL")
            raise ValueError("Use a Donsetch MCP URL approved by the deployment operator")
        return value

    # Multimodal artifact enrichment (issue #461) — global admin contract.
    multimodal_enrichment_enabled: Optional[bool] = None
    multimodal_allowed_model_origins: Optional[list[str]] = None
    multimodal_chat_url: Optional[str] = None
    multimodal_model: Optional[str] = None
    multimodal_mode: Optional[str] = None
    multimodal_timeout_seconds: Optional[float] = None
    multimodal_concurrency: Optional[int] = None
    multimodal_max_assets_per_batch: Optional[int] = None
    multimodal_max_asset_bytes: Optional[int] = None
    multimodal_max_total_payload_bytes: Optional[int] = None
    multimodal_max_pixels: Optional[int] = None
    multimodal_max_attempts: Optional[int] = None
    multimodal_prompt_version: Optional[str] = None
    multimodal_schema_version: Optional[str] = None
    multimodal_impl_version: Optional[str] = None
    # Issue #462 — query-time retrieval-first VLM master switch (default off).
    multimodal_query_vision_enabled: Optional[bool] = None

    @field_validator("assistant_message_max_chars")
    @classmethod
    def validate_assistant_message_max_chars(cls, v):
        if v is not None and v < 1:
            raise ValueError("assistant_message_max_chars must be a positive integer")
        return v

    @field_validator("chunk_size")
    @classmethod
    def validate_chunk_size(cls, v):
        if v is not None and v <= 0:
            raise ValueError("chunk_size must be a positive integer")
        return v

    @field_validator("chunk_overlap")
    @classmethod
    def validate_chunk_overlap(cls, v):
        if v is not None and v < 0:
            raise ValueError("chunk_overlap must be a non-negative integer")
        return v

    @field_validator("max_context_chunks")
    @classmethod
    def validate_max_context_chunks(cls, v):
        if v is not None and v <= 0:
            raise ValueError("max_context_chunks must be a positive integer")
        return v

    @field_validator("rag_relevance_threshold")
    @classmethod
    def validate_rag_relevance_threshold(cls, v):
        if v is not None and (v < 0 or v > 1):
            raise ValueError("rag_relevance_threshold must be between 0 and 1")
        return v

    @field_validator("vector_top_k")
    @classmethod
    def validate_vector_top_k(cls, v):
        if v is not None and v <= 0:
            raise ValueError("vector_top_k must be a positive integer")
        return v

    @field_validator("default_chat_mode")
    @classmethod
    def validate_default_chat_mode(cls, v):
        if v is not None and v not in ("instant", "thinking"):
            raise ValueError("default_chat_mode must be 'instant' or 'thinking'")
        return v

    @field_validator("ingestion_llm_mode")
    @classmethod
    def validate_ingestion_llm_mode(cls, v):
        if v is not None and v not in ("instant", "thinking", "disabled"):
            raise ValueError(
                "ingestion_llm_mode must be 'instant', 'thinking', or 'disabled'"
            )
        return v

    @field_validator(
        "instant_initial_retrieval_top_k",
        "instant_reranker_top_n",
        "instant_memory_context_top_k",
        "instant_max_tokens",
        "thinking_max_tokens",
    )
    @classmethod
    def validate_per_mode_positive_ints(cls, v):
        if v is not None and v <= 0:
            raise ValueError("must be a positive integer")
        return v

    @field_validator(
        "thinking_request_timeout_seconds",
        "editorial_request_timeout_seconds",
        "instant_request_timeout_seconds",
    )
    @classmethod
    def validate_request_timeouts_positive(cls, v):
        # Issue #652: a zero/negative httpx read timeout would fail every
        # provider call; keep the positive bound explicit for API callers.
        # Upper bound mirrors the Settings construction validator (24 h is
        # generous for a per-read timeout on a streamed response).
        if v is not None and not 0 < v <= 86400:
            raise ValueError(
                "must be a positive number of seconds (<= 86400)"
            )
        return v

    @field_validator("llm_topology")
    @classmethod
    def validate_llm_topology(cls, v):
        if v is not None and v not in LLM_TOPOLOGIES:
            raise ValueError("llm_topology must be 'split' or 'unified'")
        return v

    @field_validator(
        "thinking_reasoning_control",
        "instant_reasoning_control",
        "editorial_reasoning_control",
    )
    @classmethod
    def validate_reasoning_control(cls, v):
        if v is not None and v not in REASONING_CONTROLS:
            raise ValueError(
                "reasoning control must be one of: " + ", ".join(REASONING_CONTROLS)
            )
        return v

    @field_validator("thinking_reasoning_effort")
    @classmethod
    def validate_thinking_reasoning_effort(cls, v):
        if v is not None and v not in REASONING_EFFORTS:
            raise ValueError(
                "thinking_reasoning_effort must be one of: "
                + ", ".join(repr(e) for e in REASONING_EFFORTS)
            )
        return v

    @field_validator("ollama_num_ctx", "lm_studio_ttl", "lm_studio_context_length")
    @classmethod
    def validate_provider_contract_positive_ints(cls, v):
        if v is not None and v < 1:
            raise ValueError("must be a positive integer")
        return v

    @field_validator("ollama_keep_alive")
    @classmethod
    def validate_ollama_keep_alive(cls, v):
        if v is not None and not v.strip():
            raise ValueError(
                "ollama_keep_alive must be a non-empty Ollama duration expression"
            )
        return v

    @field_validator("editorial_chat_model", mode="before")
    @classmethod
    def validate_editorial_chat_model(cls, v):
        # Empty is meaningful: fall back to the Thinking model.
        if v is None:
            return v
        if not isinstance(v, str) or len(v) > 256:
            raise ValueError("Model name must be a string up to 256 characters")
        v = v.strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("Model name must not contain control characters")
        return v

    @field_validator("editorial_enable_thinking")
    @classmethod
    def validate_editorial_enable_thinking(cls, v):
        if v is None:
            raise ValueError("editorial_enable_thinking must be true or false")
        return v

    @field_validator("instant_enable_thinking")
    @classmethod
    def validate_instant_enable_thinking(cls, v):
        # bool field — must NOT share the positive-int group above: `False <= 0`
        # is True in Python, which rejected the documented default (PR #576 F3).
        if v is None:
            raise ValueError("instant_enable_thinking must be true or false")
        return v

    @field_validator("chunk_size_chars")
    @classmethod
    def validate_chunk_size_chars(cls, v):
        if v is not None and (v <= 0 or v > EMBEDDING_MAX_TEXT_CHARS):
            raise ValueError(
                f"chunk_size_chars must be a positive integer no greater than "
                f"{EMBEDDING_MAX_TEXT_CHARS} (the embedder's per-text cap)"
            )
        return v

    @field_validator("chunk_overlap_chars")
    @classmethod
    def validate_chunk_overlap_chars(cls, v):
        if v is not None and v < 0:
            raise ValueError("chunk_overlap_chars must be a non-negative integer")
        return v

    @field_validator("retrieval_top_k")
    @classmethod
    def validate_retrieval_top_k(cls, v):
        if v is not None and v <= 0:
            raise ValueError("retrieval_top_k must be a positive integer")
        return v

    @field_validator("max_distance_threshold")
    @classmethod
    def validate_max_distance_threshold(cls, v):
        if v is not None and v < 0:
            raise ValueError("max_distance_threshold must be a non-negative number")
        return v

    @field_validator("retrieval_window")
    @classmethod
    def validate_retrieval_window(cls, v):
        # 0 is a documented, meaningful value: it disables neighbor-chunk
        # expansion (document_retrieval.py gates expand_window on
        # ``retrieval_window > 0``), matching the UI's documented 0-3 range.
        # Only negative values are invalid (issue #494 CONFIG-005).
        if v is not None and v < 0:
            raise ValueError(
                "retrieval_window must be a non-negative integer "
                "(0 disables neighbor-chunk expansion)"
            )
        return v

    @field_validator("auto_scan_interval_minutes")
    @classmethod
    def validate_auto_scan_interval_minutes(cls, v):
        if v is not None and v <= 0:
            raise ValueError("auto_scan_interval_minutes must be a positive integer")
        return v

    @field_validator("embedding_batch_size")
    @classmethod
    def validate_embedding_batch_size(cls, v):
        if v is not None and (v < 1 or v > 128):
            raise ValueError("embedding_batch_size must be between 1 and 128 (TEI limit)")
        return v

    # ── Issue #513 settings: write-path range guards (the PUT path persists
    # via bare setattr and bypasses pydantic validation of the singleton, so
    # these validators are the ONLY write guard — ranges mirror config.py).
    @field_validator("embedding_batch_max_chars")
    @classmethod
    def validate_embedding_batch_max_chars(cls, v):
        if v is not None and not (4096 <= v <= 1048576):
            raise ValueError("embedding_batch_max_chars must be between 4096 and 1048576")
        return v

    @field_validator("embedding_cache_max_entries")
    @classmethod
    def validate_embedding_cache_max_entries(cls, v):
        if v is not None and not (1000 <= v <= 1000000):
            raise ValueError("embedding_cache_max_entries must be between 1000 and 1000000")
        return v

    @field_validator("near_dup_threshold")
    @classmethod
    def validate_near_dup_threshold(cls, v):
        if v is not None and not (0.5 <= v <= 0.999999):
            raise ValueError("near_dup_threshold must be between 0.5 and 0.999999")
        return v

    @field_validator("orphan_rescan_interval_seconds")
    @classmethod
    def validate_orphan_rescan_interval_seconds(cls, v):
        if v is not None and not (60.0 <= v <= 86400.0):
            raise ValueError("orphan_rescan_interval_seconds must be between 60.0 and 86400.0")
        return v

    @field_validator("jobs_heartbeat_interval_seconds")
    @classmethod
    def validate_jobs_heartbeat_interval_seconds(cls, v):
        if v is not None and not (5.0 <= v <= 600.0):
            raise ValueError("jobs_heartbeat_interval_seconds must be between 5.0 and 600.0")
        return v

    @field_validator("jobs_lease_reclaim_timeout_seconds")
    @classmethod
    def validate_jobs_lease_reclaim_timeout_seconds(cls, v):
        if v is not None and not (15.0 <= v <= 3600.0):
            raise ValueError(
                "jobs_lease_reclaim_timeout_seconds must be between 15.0 and 3600.0"
            )
        return v

    @field_validator("jobs_max_attempts")
    @classmethod
    def validate_jobs_max_attempts(cls, v):
        if v is not None and not (1 <= v <= 20):
            raise ValueError("jobs_max_attempts must be between 1 and 20")
        return v

    @field_validator("jobs_stall_timeout_seconds")
    @classmethod
    def validate_jobs_stall_timeout_seconds(cls, v):
        # Same envelope as the Settings model (issue #1010).
        if v is not None and not (60.0 <= v <= 7200.0):
            raise ValueError(
                "jobs_stall_timeout_seconds must be between 60.0 and 7200.0"
            )
        return v

    @field_validator("reranker_top_n")
    @classmethod
    def validate_reranker_top_n(cls, v):
        if v is not None and v <= 0:
            raise ValueError("reranker_top_n must be a positive integer")
        return v

    @field_validator("model_context_tokens")
    @classmethod
    def validate_model_context_tokens(cls, v):
        if v is not None and v <= 0:
            raise ValueError("model_context_tokens must be a positive integer")
        return v

    @field_validator("prompt_reserve_output_tokens")
    @classmethod
    def validate_prompt_reserve_output_tokens(cls, v):
        if v is not None and v < 0:
            raise ValueError("prompt_reserve_output_tokens must be >= 0")
        return v

    @field_validator("redis_io_timeout_seconds")
    @classmethod
    def validate_redis_io_timeout_seconds(cls, v):
        if v is not None and v <= 0:
            raise ValueError("redis_io_timeout_seconds must be > 0")
        return v

    @field_validator("context_distiller_max_sentences")
    @classmethod
    def validate_context_distiller_max_sentences(cls, v):
        if v is not None and v <= 0:
            raise ValueError("context_distiller_max_sentences must be a positive integer")
        return v

    @field_validator("initial_retrieval_top_k")
    @classmethod
    def validate_initial_retrieval_top_k(cls, v):
        if v is not None and v <= 0:
            raise ValueError("initial_retrieval_top_k must be a positive integer")
        return v

    @field_validator("hybrid_alpha")
    @classmethod
    def validate_hybrid_alpha(cls, v):
        if v is not None and (v < 0 or v > 1):
            raise ValueError("hybrid_alpha must be between 0 and 1")
        return v

    @field_validator(
        "ollama_chat_url",
        "instant_chat_url",
        "editorial_chat_url",
        "reranker_url",
        mode="before",
    )
    @classmethod
    def validate_ollama_url(cls, v):
        # "" stays valid here: it is the "unconfigured" state of these lanes.
        return _validate_model_url_shape(v)

    @field_validator("ollama_embedding_url", mode="before")
    @classmethod
    def validate_ollama_embedding_url(cls, v):
        """Embedding has no "unconfigured" mode: an empty URL would be
        persisted and make EmbeddingService() fail at startup (issue #1245)."""
        v = _validate_model_url_shape(v)
        if v is not None and not v:
            raise ValueError("Embedding URL must not be empty")
        return v

    @field_validator("vector_metric")
    @classmethod
    def validate_vector_metric(cls, v):
        """Canonicalize the legacy aliases, then accept only LanceDB metrics
        (same rule as ``Settings.validate_vector_metric``, issue #1245)."""
        if v is None:
            return v
        v = canonicalize_vector_metric(v)
        if v not in VECTOR_METRICS:
            raise ValueError(
                "vector_metric must be one of: " + ", ".join(sorted(VECTOR_METRICS))
            )
        return v

    @field_validator(
        "embedding_model",
        "chat_model",
        "instant_chat_model",
        "reranker_model",
        mode="before",
    )
    @classmethod
    def validate_model_name(cls, v):
        if v is None:
            return v
        if not isinstance(v, str) or len(v) > 256:
            raise ValueError("Model name must be a string up to 256 characters")
        v = v.strip()
        if not v:
            raise ValueError("Model name must not be empty")
        # Check for control characters (ASCII 0-31 and 127)
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("Model name must not contain control characters")
        return v

    # ── Multimodal enrichment validators (issue #461) ─────────────────────
    @field_validator("multimodal_mode")
    @classmethod
    def validate_multimodal_mode(cls, v):
        if v is not None and v not in ("thinking", "instant"):
            raise ValueError("multimodal_mode must be 'thinking' or 'instant'")
        return v

    @field_validator(
        "multimodal_timeout_seconds",
        "multimodal_concurrency",
        "multimodal_max_assets_per_batch",
        "multimodal_max_asset_bytes",
        "multimodal_max_total_payload_bytes",
        "multimodal_max_pixels",
        "multimodal_max_attempts",
    )
    @classmethod
    def validate_multimodal_positive(cls, v):
        if v is not None and v <= 0:
            raise ValueError("multimodal limit must be a positive number")
        return v

    @field_validator("multimodal_chat_url", mode="before")
    @classmethod
    def validate_multimodal_url(cls, v):
        if v is None:
            return v
        if not isinstance(v, str) or len(v) > 2048:
            raise ValueError("multimodal_chat_url must be a string up to 2048 chars")
        v = v.strip()
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("multimodal_chat_url must start with http:// or https://")
        if "@" in v:
            raise ValueError("multimodal_chat_url must not contain credentials (@)")
        return v

    @field_validator("multimodal_model", mode="before")
    @classmethod
    def validate_multimodal_model(cls, v):
        if v is None:
            return v
        if not isinstance(v, str) or len(v) > 256:
            raise ValueError("multimodal_model must be a string up to 256 chars")
        v = v.strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("multimodal_model must not contain control characters")
        return v

    @field_validator(
        "multimodal_prompt_version", "multimodal_schema_version", "multimodal_impl_version"
    )
    @classmethod
    def validate_multimodal_version(cls, v):
        if v is not None and (not v.strip() or len(v) > 64 or any(ord(c) < 32 for c in v)):
            raise ValueError("multimodal version must be a non-empty short identifier")
        return v

    @model_validator(mode="after")
    def validate_chunk_overlap_less_than_size(self):
        chunk_overlap = self.chunk_overlap
        chunk_size = self.chunk_size
        if (
            chunk_overlap is not None
            and chunk_size is not None
            and chunk_overlap >= chunk_size
        ):
            raise ValueError("chunk_overlap must be less than chunk_size")
        return self

    @model_validator(mode="after")
    def _enforce_jobs_lease_coherence(self):
        """Reject an update that would leave the running process with a
        reclaim timeout <= 4x the heartbeat interval (issue #559 / R4-S16).

        setattr persistence onto the settings singleton bypasses the Settings
        model validators, so the PUT path must enforce the coherence rule
        here against the effective (body-value-else-current) pair."""
        from app.config import settings as _settings

        heartbeat = (
            self.jobs_heartbeat_interval_seconds
            if self.jobs_heartbeat_interval_seconds is not None
            else _settings.jobs_heartbeat_interval_seconds
        )
        reclaim = (
            self.jobs_lease_reclaim_timeout_seconds
            if self.jobs_lease_reclaim_timeout_seconds is not None
            else _settings.jobs_lease_reclaim_timeout_seconds
        )
        if reclaim <= 4 * heartbeat:
            raise ValueError(
                "jobs_lease_reclaim_timeout_seconds must be > 4x "
                "jobs_heartbeat_interval_seconds"
            )
        return self

    @model_validator(mode="after")
    def _enforce_jobs_stall_coherence(self):
        """Reject an update leaving the stall budget incoherent (issue #1010).

        setattr persistence onto the settings singleton bypasses the
        Settings model validators, so the PUT path enforces the same rules
        here against effective (body-value-else-current) values on EVERY
        body: the stall budget must exceed the reclaim timeout AND
        document_parse_timeout. A reclaim-only PUT that raises the reclaim
        timeout above the live stall budget would otherwise persist a pair
        the boot validator rejects — accepted live, then silently reverted
        by the startup replay (PR #1018 review F-001). This deliberately
        supersedes the pre-#1010 sibling-only acceptance contract; the #559
        heartbeat/reclaim pair check above still governs independently."""
        from app.config import settings as _settings

        stall = (
            float(self.jobs_stall_timeout_seconds)
            if self.jobs_stall_timeout_seconds is not None
            else float(_settings.jobs_stall_timeout_seconds)
        )
        reclaim = (
            float(self.jobs_lease_reclaim_timeout_seconds)
            if self.jobs_lease_reclaim_timeout_seconds is not None
            else float(_settings.jobs_lease_reclaim_timeout_seconds)
        )
        if stall <= reclaim:
            raise ValueError(
                "jobs_stall_timeout_seconds must be > "
                "jobs_lease_reclaim_timeout_seconds "
                f"(effective stall={stall:g}, reclaim={reclaim:g})"
            )
        parse_timeout = float(
            getattr(_settings, "document_parse_timeout", 0.0)
        )
        if stall <= parse_timeout:
            raise ValueError(
                "jobs_stall_timeout_seconds must be > document_parse_timeout"
            )
        return self

    @model_validator(mode="after")
    def _enforce_embedding_probe_budget(self):
        """Reject an update breaking the embedding probe-shape budget (#1245).

        Mirrors ``Settings.validate_embedding_probe_shape_budget`` against the
        effective (body-value-else-current) ``embedding_batch_max_chars`` and
        the live probe shape (env-only fields). setattr persistence bypasses
        the Settings model validators, so without this the save is accepted
        live and silently reverted by the startup replay (same rationale as
        ``_enforce_jobs_stall_coherence``)."""
        from app.config import settings as _settings

        max_chars = (
            self.embedding_batch_max_chars
            if self.embedding_batch_max_chars is not None
            else _settings.embedding_batch_max_chars
        )
        if (
            _settings.embedding_probe_batch_count
            * _settings.embedding_probe_batch_chars
            > max_chars
        ):
            raise ValueError(
                "embedding_probe_batch_count * embedding_probe_batch_chars must "
                "be <= embedding_batch_max_chars"
            )
        return self

    # ── Curator validators ────────────────────────────────────────────────
    @field_validator("wiki_llm_curator_temperature")
    @classmethod
    def validate_curator_temperature(cls, v):
        if v is not None and not (0.0 <= float(v) <= 1.0):
            raise ValueError("wiki_llm_curator_temperature must be between 0.0 and 1.0")
        return v

    @field_validator("wiki_llm_curator_max_input_chars")
    @classmethod
    def validate_curator_max_input_chars(cls, v):
        if v is not None and not (1000 <= int(v) <= 24000):
            raise ValueError(
                "wiki_llm_curator_max_input_chars must be between 1000 and 24000"
            )
        return v

    @field_validator("wiki_llm_curator_max_output_tokens")
    @classmethod
    def validate_curator_max_output_tokens(cls, v):
        if v is not None and not (1 <= int(v) <= 16384):
            raise ValueError(
                "wiki_llm_curator_max_output_tokens must be between 1 and 16384"
            )
        return v

    @field_validator("wiki_llm_curator_timeout_sec")
    @classmethod
    def validate_curator_timeout_sec(cls, v):
        if v is not None and not (10 <= float(v) <= 600):
            raise ValueError(
                "wiki_llm_curator_timeout_sec must be between 10 and 600"
            )
        return v

    @field_validator("wiki_llm_curator_concurrency")
    @classmethod
    def validate_curator_concurrency(cls, v):
        if v is not None and not (1 <= int(v) <= 4):
            raise ValueError("wiki_llm_curator_concurrency must be between 1 and 4")
        return v

    @field_validator("wiki_llm_curator_mode")
    @classmethod
    def validate_curator_mode(cls, v):
        if v is not None and v not in ("draft", "active_if_verified"):
            raise ValueError(
                "wiki_llm_curator_mode must be 'draft' or 'active_if_verified'"
            )
        return v

    @field_validator("wiki_llm_curator_url", mode="before")
    @classmethod
    def validate_curator_url(cls, v):
        if v is None:
            return v
        if not isinstance(v, str) or len(v) > 2048:
            raise ValueError("wiki_llm_curator_url must be a string up to 2048 chars")
        v = v.strip()
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("wiki_llm_curator_url must start with http:// or https://")
        if "@" in v:
            raise ValueError("wiki_llm_curator_url must not contain credentials (@)")
        return v

    @field_validator("wiki_llm_curator_model", mode="before")
    @classmethod
    def validate_curator_model(cls, v):
        if v is None:
            return v
        if not isinstance(v, str) or len(v) > 256:
            raise ValueError("wiki_llm_curator_model must be a string up to 256 chars")
        v = v.strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("wiki_llm_curator_model must not contain control characters")
        return v

    @field_validator("chat_api_key", "instant_api_key", "editorial_api_key")
    @classmethod
    def validate_api_key(cls, value: Optional[str]) -> Optional[str]:
        return _validate_api_key(value)


ALLOWED_FIELDS = [
    "maintenance_mode",
    "enable_model_validation",
    "chunk_size",
    "chunk_overlap",
    "max_context_chunks",
    "auto_scan_enabled",
    "auto_scan_interval_minutes",
    "rag_relevance_threshold",
    "vector_top_k",
    "chunk_size_chars",
    "chunk_overlap_chars",
    "retrieval_top_k",
    "vector_metric",
    "max_distance_threshold",
    "embedding_doc_prefix",
    "embedding_query_prefix",
    "retrieval_window",
    "embedding_batch_size",
    # Embedding batching / cache / near-dup / orphan rescan (issue #513)
    "embedding_batch_max_chars",
    "embedding_cache_max_entries",
    "near_dup_threshold",
    "orphan_rescan_interval_seconds",
    # Job-lease knobs (issue #559)
    "jobs_heartbeat_interval_seconds",
    "jobs_lease_reclaim_timeout_seconds",
    "jobs_max_attempts",
    # Reindex stall watchdog budget (issue #1010)
    "jobs_stall_timeout_seconds",
    "reranker_url",
    "reranker_model",
    "reranking_enabled",
    "reranker_top_n",
    "initial_retrieval_top_k",
    # Retrieval scheduling + prompt budget (issue #511)
    "retrieval_consolidated_rerank",
    "retrieval_kms_overlap",
    "prompt_budget_enabled",
    "model_context_tokens",
    "prompt_reserve_output_tokens",
    "redis_io_timeout_seconds",
    "context_distiller_max_sentences",
    "hybrid_search_enabled",
    "hybrid_alpha",
    "ollama_embedding_url",
    "ollama_chat_url",
    "embedding_model",
    "chat_model",
    # Instant mode (LM Studio)
    "instant_chat_url",
    "instant_chat_model",
    # Operator-supplied API keys (issue #622; write-only secrets)
    "chat_api_key",
    "instant_api_key",
    "editorial_api_key",
    "default_chat_mode",
    "ingestion_llm_mode",
    "instant_initial_retrieval_top_k",
    "instant_reranker_top_n",
    "instant_memory_context_top_k",
    "instant_max_tokens",
    "thinking_max_tokens",
    "assistant_message_max_chars",
    "instant_enable_thinking",
    "thinking_request_timeout_seconds",
    "editorial_request_timeout_seconds",
    "instant_request_timeout_seconds",
    # Chat-model topology + reasoning controls (unified hybrid model support)
    "llm_topology",
    "thinking_reasoning_control",
    "instant_reasoning_control",
    "thinking_reasoning_effort",
    # Editorial desk lane
    "editorial_chat_url",
    "editorial_chat_model",
    "editorial_enable_thinking",
    "editorial_reasoning_control",
    # Provider residency / context contracts (issue #571)
    "ollama_keep_alive",
    "ollama_num_ctx",
    "lm_studio_ttl",
    "lm_studio_context_length",
    "instant_skip_query_transformation",
    "instant_skip_retrieval_evaluation",
    "instant_skip_distillation_synthesis",
    "instant_skip_followup_rewrite",
    # Wiki / Knowledge Compiler
    "wiki_enabled",
    "wiki_compile_on_ingest",
    "wiki_compile_on_query",
    "wiki_compile_after_indexing",
    "wiki_lint_enabled",
    # Optional LLM Wiki Curator
    "wiki_llm_curator_enabled",
    "wiki_llm_curator_url",
    "wiki_llm_curator_model",
    "wiki_llm_curator_temperature",
    "wiki_llm_curator_max_input_chars",
    "wiki_llm_curator_max_output_tokens",
    "wiki_llm_curator_timeout_sec",
    "wiki_llm_curator_concurrency",
    "wiki_llm_curator_mode",
    "wiki_llm_curator_require_quote_match",
    "wiki_llm_curator_require_chunk_id",
    "wiki_llm_curator_run_on_ingest",
    "wiki_llm_curator_run_on_query",
    "wiki_llm_curator_run_on_manual",
    # KMS / Knowledge Management
    "kms_enabled",
    "kms_compile_on_ingest",
    # Draft Room
    "draft_room_enabled",
    "general_chat_enabled",
    "donsetch_url",
    "donsetch_api_key",
    # Multimodal artifact enrichment (issue #461)
    "multimodal_enrichment_enabled",
    "multimodal_allowed_model_origins",
    "multimodal_chat_url",
    "multimodal_model",
    "multimodal_mode",
    "multimodal_timeout_seconds",
    "multimodal_concurrency",
    "multimodal_max_assets_per_batch",
    "multimodal_max_asset_bytes",
    "multimodal_max_total_payload_bytes",
    "multimodal_max_pixels",
    "multimodal_max_attempts",
    "multimodal_prompt_version",
    "multimodal_schema_version",
    "multimodal_impl_version",
    "multimodal_query_vision_enabled",
]


# ── Persistence/replay contract (issue #494 CONFIG-003) ─────────────────────
# Single source of truth for which persisted settings must survive a restart:
# every ALLOWED_FIELDS entry the settings API persists into ``settings_kv``
# and the startup replay (app/lifespan.py ``_load_persisted_settings``)
# restores onto the Settings singleton. Exclusions would go here — a field
# that is saveable but intentionally NOT replayed at startup must be listed
# in ``_PERSISTED_REPLAY_EXCLUSIONS`` with a reason, so the drift that caused
# CONFIG-003 (21 saveable fields silently reverting to defaults on restart)
# cannot recur.
_PERSISTED_REPLAY_EXCLUSIONS: tuple[str, ...] = (
    # (none today — every saveable field is functional and replayable)
)

PERSISTED_FUNCTIONAL_FIELDS: list[str] = [
    field for field in ALLOWED_FIELDS if field not in _PERSISTED_REPLAY_EXCLUSIONS
]


# Curator fields that must be non-empty when wiki_llm_curator_enabled is true.
# Enforced at PUT-time so the backend never silently accepts a half-configured
# curator (which would then surface as a runtime error during compile).
_CURATOR_REQUIRED_WHEN_ENABLED = ("wiki_llm_curator_url", "wiki_llm_curator_model")
_URL_FIELDS_TO_VALIDATE = {
    "ollama_embedding_url": "embedding URL",
    "ollama_chat_url": "chat URL",
    "instant_chat_url": "instant chat URL",
    "editorial_chat_url": "editorial chat URL",
    "reranker_url": "reranker URL",
}

# Multimodal endpoint URL: validated for shape (strict origin) + SSRF at PUT-time,
# with exact-origin allowlist membership enforced separately at enqueue and
# immediately before every provider call (issue #461).
_MULTIMODAL_URL_FIELD = "multimodal_chat_url"


def _persist_settings(
    conn: sqlite3.Connection,
    update: SettingsUpdate,
    validated_values: Optional[dict[str, object]] = None,
) -> dict[str, object]:
    """Save changed settings to the settings_kv table.

    Persists the legacy→new-converted view (``apply_legacy_settings_conversion``):
    when a deprecated legacy field (e.g. chunk_size) is saved without its
    replacement, the derived replacement value (chunk_size_chars = x4) is
    persisted alongside it, so the saved state survives a restart consistently
    instead of reverting the conversion (issue #494 CONFIG-004).
    """
    try:
        values = (
            dict(validated_values)
            if validated_values is not None
            else apply_legacy_settings_conversion(
                {
                    field: getattr(update, field)
                    for field in ALLOWED_FIELDS
                    if getattr(update, field) is not None
                }
            )
        )
        _prepare_editorial_settings_write(conn, update, values)
        _prepare_donsetch_settings_write(conn, update, values)
        for field, value in values.items():
            conn.execute(
                "INSERT OR REPLACE INTO settings_kv (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                (field, json.dumps(value)),
            )
        conn.commit()
        return values
    except Exception:
        conn.rollback()
        raise


def _enforce_curator_required_when_enabled(update: SettingsUpdate) -> None:
    """Reject PUT bodies that enable the curator without URL+model.

    Reads the *effective post-update state*: if the body sets
    ``wiki_llm_curator_enabled=True`` but does not also supply (or already
    has) a non-empty url + model, raise 422. This prevents silent half-
    configured curators that fail at runtime instead of at save time.
    """
    # Effective enabled = body value if provided, else current setting.
    if update.wiki_llm_curator_enabled is not None:
        will_be_enabled = bool(update.wiki_llm_curator_enabled)
    else:
        will_be_enabled = bool(getattr(settings, "wiki_llm_curator_enabled", False))
    if not will_be_enabled:
        return

    missing: list[str] = []
    for field in _CURATOR_REQUIRED_WHEN_ENABLED:
        # Effective post-update value: body wins, else current setting.
        body_val = getattr(update, field)
        if body_val is not None:
            effective = body_val
        else:
            effective = getattr(settings, field, "")
        if not effective or (isinstance(effective, str) and not effective.strip()):
            missing.append(field)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=(
                "Curator is enabled but required fields are missing: "
                f"{', '.join(missing)}. Provide URL and model, or disable the curator."
            ),
        )


def _validate_updated_urls(update: SettingsUpdate) -> None:
    """Validate updated model URLs before mutating or persisting settings."""
    for field, label in _URL_FIELDS_TO_VALIDATE.items():
        value = getattr(update, field)
        if not value:
            continue
        try:
            assert_url_safe(value)
        except URLBlocked as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Unsafe {label}: {exc}",
            ) from exc

    # Multimodal endpoint: strict-origin shape + SSRF safety (the generic policy
    # shape check also rejects credentials/path/query/malformed). Exact-origin
    # allowlist membership is enforced at enqueue + immediately before each call.
    mm_url = getattr(update, _MULTIMODAL_URL_FIELD, None)
    if mm_url:
        try:
            _parse_strict_origin(mm_url, allow_path=True)
            assert_url_safe(mm_url)
        except (ProviderPolicyError, URLBlocked) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Unsafe multimodal chat URL: {exc}",
            ) from exc


def _validate_settings_update(
    update: SettingsUpdate, *, validate_urls: bool = True
) -> dict[str, object]:
    """Validate a settings update and return changed values.

    The returned dict applies the legacy→new conversion precedence (issue
    #494 CONFIG-004) via the SAME shared converter Settings construction uses
    (``app.config.apply_legacy_settings_conversion``): when a deprecated
    legacy field (chunk_size / chunk_overlap / vector_top_k) is provided
    without its replacement, the derived replacement value is included
    (chunk_size x4 → chunk_size_chars etc.) so ``_apply_validated_settings``
    applies it to the singleton; an explicit replacement field always wins.
    """
    if validate_urls:
        _validate_updated_urls(update)
    values: dict[str, object] = {}
    for field in ALLOWED_FIELDS:
        value = getattr(update, field)
        if value is not None:
            values[field] = value
    if (
        update.donsetch_url is not None
        and update.donsetch_url != settings.donsetch_url
        and update.donsetch_api_key is None
    ):
        values["donsetch_api_key"] = ""
    if not values:
        raise HTTPException(
            status_code=400, detail="No valid fields provided for update"
        )
    converted = apply_legacy_settings_conversion(values)
    # Issue #698: the legacy→new converter can DERIVE chunk_size_chars from a
    # legacy chunk_size PUT (x4) AFTER the SettingsUpdate field validators
    # have already run, so the derived value bypasses their bound. Re-check
    # the POST-conversion value here — persistence is a bare setattr on the
    # singleton, so an out-of-bounds value would otherwise poison live
    # ingest until restart. Same predicate as the field validators.
    derived_size = converted.get("chunk_size_chars")
    if derived_size is not None and (
        derived_size <= 0 or derived_size > EMBEDDING_MAX_TEXT_CHARS
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                f"chunk_size_chars must be between 1 and "
                f"{EMBEDDING_MAX_TEXT_CHARS} (the embedder's per-text cap); "
                f"the derived value {derived_size!r} is out of range "
                f"(legacy chunk_size is converted x4)"
            ),
        )
    # Issue #698 review: the modern pair has no cross-field rule anywhere,
    # while the legacy seam enforces chunk_overlap < chunk_size — an overlap
    # >= the resulting size passes every existing check and then fails EVERY
    # ingest in the chunker. Check the EFFECTIVE pair (updated value when
    # provided, current singleton value otherwise).
    effective_size = converted.get("chunk_size_chars", settings.chunk_size_chars)
    effective_overlap = converted.get(
        "chunk_overlap_chars", settings.chunk_overlap_chars
    )
    if (
        effective_size is not None
        and effective_overlap is not None
        and effective_overlap >= effective_size
    ):
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["body", "chunk_overlap_chars"],
                    "type": "value_error",
                    "msg": (
                        f"Value error, chunk_overlap_chars ({effective_overlap}) "
                        f"must be strictly less than chunk_size_chars ({effective_size})"
                    ),
                }
            ],
        )
    return converted


class SettingsResponse(BaseModel):
    """Public settings response - excludes secrets."""

    # Server config (safe to expose)
    port: int
    data_dir: str

    # Ollama config
    ollama_embedding_url: str
    ollama_chat_url: str

    # Model config
    embedding_model: str
    chat_model: str
    # Live-message cap (issue #991): the composer derives its client-side
    # bound from this value; not infra-sensitive, so members receive it too.
    chat_message_max_chars: int

    # Instant mode (operator-configured; no shipped default, issue #570)
    instant_chat_url: str = ""
    instant_chat_model: str = ""
    # Operator API keys (issue #622): write-only — the wire value is ALWAYS
    # empty; the *_set flags report presence and are themselves redacted
    # below admin. chat_configured / instant_configured are role-safe
    # signals computed server-side from the unredacted pairs (the first-login
    # banner consumes them; values stay hidden from every non-admin).
    chat_api_key: str = ""
    instant_api_key: str = ""
    editorial_api_key: str = ""
    donsetch_api_key: str = ""
    general_chat_embedded: bool = False
    # This mode flag lets admins hide embedded-only controls in standalone builds.
    chat_api_key_set: bool = False
    instant_api_key_set: bool = False
    editorial_api_key_set: bool = False
    donsetch_api_key_set: bool = False
    chat_configured: bool = False
    instant_configured: bool = False
    default_chat_mode: str = "thinking"
    ingestion_llm_mode: str = "instant"
    instant_initial_retrieval_top_k: int = 10
    instant_reranker_top_n: int = 4
    instant_memory_context_top_k: int = 2
    instant_max_tokens: int = 4096
    thinking_max_tokens: int = 32768
    assistant_message_max_chars: int
    instant_enable_thinking: bool = False
    thinking_request_timeout_seconds: float = 300.0
    editorial_request_timeout_seconds: float = 300.0
    instant_request_timeout_seconds: float = 120.0
    llm_topology: str = "split"
    thinking_reasoning_control: str = "auto"
    instant_reasoning_control: str = "auto"
    thinking_reasoning_effort: str = "high"
    editorial_chat_url: str = ""
    editorial_chat_model: str = ""
    editorial_enable_thinking: bool = False
    editorial_reasoning_control: str = "enable_thinking"
    ollama_keep_alive: str = "-1"
    ollama_num_ctx: int = 4096
    lm_studio_ttl: int = 86400
    lm_studio_context_length: int = 4096
    instant_skip_query_transformation: bool = True
    instant_skip_retrieval_evaluation: bool = True
    instant_skip_distillation_synthesis: bool = True
    instant_skip_followup_rewrite: bool = False

    # Document processing (user-configurable)
    chunk_size: Optional[int] = None  # Legacy, deprecated
    chunk_overlap: Optional[int] = None  # Legacy, deprecated
    max_context_chunks: int

    # RAG config (user-configurable)
    rag_relevance_threshold: Optional[float] = None  # Legacy, deprecated
    vector_top_k: Optional[int] = None  # Legacy, deprecated

    # New character-based fields
    chunk_size_chars: int
    chunk_overlap_chars: int
    retrieval_top_k: int
    vector_metric: str
    max_distance_threshold: Optional[float] = 0.75
    embedding_doc_prefix: str
    embedding_query_prefix: str
    retrieval_window: int

    # Feature flags
    maintenance_mode: bool
    auto_scan_enabled: bool
    auto_scan_interval_minutes: int
    enable_model_validation: bool

    # Embedding config
    embedding_batch_size: int
    # Embedding batching / cache / near-dup / orphan rescan (issue #513)
    embedding_batch_max_chars: int = 131072
    embedding_cache_max_entries: int = 50000
    near_dup_threshold: float = 0.96
    orphan_rescan_interval_seconds: float = 3600.0
    jobs_heartbeat_interval_seconds: float = 30.0
    jobs_lease_reclaim_timeout_seconds: float = 300.0
    jobs_max_attempts: int = 3
    jobs_stall_timeout_seconds: float = 900.0

    # Reranker config
    reranker_url: str = ""
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    reranking_enabled: bool = True
    reranker_top_n: int = 7
    initial_retrieval_top_k: int = 20

    # Hybrid search config
    hybrid_search_enabled: bool = True
    hybrid_alpha: float = 0.6

    # Retrieval scheduling + prompt budget (issue #511)
    retrieval_consolidated_rerank: bool = True
    retrieval_kms_overlap: bool = True
    prompt_budget_enabled: bool = False
    model_context_tokens: int = 8192
    prompt_reserve_output_tokens: int = 2048
    redis_io_timeout_seconds: float = 1.0
    context_distiller_max_sentences: int = 600

    # Wiki / Knowledge Compiler config
    wiki_enabled: bool = True
    wiki_compile_on_ingest: bool = True
    wiki_compile_on_query: bool = True
    wiki_compile_after_indexing: bool = True
    wiki_lint_enabled: bool = True

    # Optional LLM Wiki Curator config
    wiki_llm_curator_enabled: bool = False
    wiki_llm_curator_url: str = ""
    wiki_llm_curator_model: str = ""
    wiki_llm_curator_temperature: float = 0.0
    wiki_llm_curator_max_input_chars: int = 6000
    wiki_llm_curator_max_output_tokens: int = 2048
    wiki_llm_curator_timeout_sec: float = 120.0
    wiki_llm_curator_concurrency: int = 1
    wiki_llm_curator_mode: str = "draft"
    wiki_llm_curator_require_quote_match: bool = True
    wiki_llm_curator_require_chunk_id: bool = True
    wiki_llm_curator_run_on_ingest: bool = True
    wiki_llm_curator_run_on_query: bool = False
    wiki_llm_curator_run_on_manual: bool = True

    # KMS / Knowledge Management config
    kms_enabled: bool = True
    kms_compile_on_ingest: bool = True

    # Draft Room
    draft_room_enabled: bool = False
    general_chat_enabled: bool = False
    donsetch_url: str = ""

    # Multimodal artifact enrichment (issue #461)
    multimodal_enrichment_enabled: bool = False
    multimodal_allowed_model_origins: list[str] = []
    multimodal_chat_url: str = ""
    multimodal_model: str = ""
    multimodal_mode: str = "thinking"
    multimodal_timeout_seconds: float = 60.0
    multimodal_concurrency: int = 2
    multimodal_max_assets_per_batch: int = 4
    multimodal_max_asset_bytes: int = 10 * 1024 * 1024
    multimodal_max_total_payload_bytes: int = 40 * 1024 * 1024
    multimodal_max_pixels: int = 4_000_000
    multimodal_max_attempts: int = 3
    multimodal_prompt_version: str = "v1"
    multimodal_schema_version: str = "v1"
    multimodal_impl_version: str = "1"
    # Issue #462 — query-time retrieval-first VLM master switch (default off).
    multimodal_query_vision_enabled: bool = False

    # Limits (safe to expose)
    max_file_size_mb: int
    allowed_extensions: list[str]

    # CORS (safe to expose)
    backend_cors_origins: list[str]

    # Source map: per field, where the effective runtime value came from.
    # Values: "kv" (settings_kv override), "env" (matches an env variable),
    # "default" (Pydantic default). The Models tab uses this to label each
    # field instead of disabling inputs based on env presence (kv > env at
    # runtime in the actual lifespan order, so disabling on env presence
    # would lie). May be omitted on legacy clients that do not expect it.
    effective_sources: dict[str, str] = {}

    @field_validator("data_dir", mode="before")
    @classmethod
    def convert_path_to_str(cls, v):
        return str(v)


def _instant_endpoint_configured() -> bool:
    from app.services.llm_client import instant_endpoint_configured

    return instant_endpoint_configured(settings)


def _build_settings_dict() -> dict:
    """Build the public settings dict from the live ``settings`` singleton.

    Used by both GET /settings and the post-update response so the wire
    shape is identical regardless of code path.
    """
    base = {
        "port": settings.port,
        "data_dir": str(settings.data_dir),
        "ollama_embedding_url": settings.ollama_embedding_url,
        "ollama_chat_url": settings.ollama_chat_url,
        "embedding_model": settings.embedding_model,
        "chat_model": settings.chat_model,
        # Live-message cap (issue #991): exposed so the composer can derive
        # its client-side bound; not redacted for members.
        "chat_message_max_chars": settings.chat_message_max_chars,
        # Instant mode (LM Studio)
        "instant_chat_url": settings.instant_chat_url,
        "instant_chat_model": settings.instant_chat_model,
        # Operator API keys (issue #622): write-only — always empty on the
        # wire; only presence flags are exposed (and redacted below admin).
        "chat_api_key": "",
        "instant_api_key": "",
        "editorial_api_key": "",
        "donsetch_api_key": "",
        "chat_api_key_set": bool(settings.chat_api_key),
        "instant_api_key_set": bool(settings.instant_api_key),
        "editorial_api_key_set": bool(settings.editorial_api_key),
        "donsetch_api_key_set": bool(settings.donsetch_api_key),
        # Role-safe configured signals (server-computed from the unredacted
        # pairs; the first-login banner consumes these, gap G5).
        "chat_configured": bool(settings.ollama_chat_url and settings.chat_model),
        # Topology-aware: unified serves Instant from the Thinking pair.
        "instant_configured": _instant_endpoint_configured(),
        "default_chat_mode": settings.default_chat_mode,
        "ingestion_llm_mode": settings.ingestion_llm_mode,
        "instant_initial_retrieval_top_k": settings.instant_initial_retrieval_top_k,
        "instant_reranker_top_n": settings.instant_reranker_top_n,
        "instant_memory_context_top_k": settings.instant_memory_context_top_k,
        "instant_max_tokens": settings.instant_max_tokens,
        "thinking_max_tokens": settings.thinking_max_tokens,
        "assistant_message_max_chars": settings.assistant_message_max_chars,
        "instant_enable_thinking": settings.instant_enable_thinking,
        "thinking_request_timeout_seconds": settings.thinking_request_timeout_seconds,
        "editorial_request_timeout_seconds": settings.editorial_request_timeout_seconds,
        "instant_request_timeout_seconds": settings.instant_request_timeout_seconds,
        "llm_topology": settings.llm_topology,
        "thinking_reasoning_control": settings.thinking_reasoning_control,
        "instant_reasoning_control": settings.instant_reasoning_control,
        "thinking_reasoning_effort": settings.thinking_reasoning_effort,
        "editorial_chat_url": settings.editorial_chat_url,
        "editorial_chat_model": settings.editorial_chat_model,
        "editorial_enable_thinking": settings.editorial_enable_thinking,
        "editorial_reasoning_control": settings.editorial_reasoning_control,
        "ollama_keep_alive": settings.ollama_keep_alive,
        "ollama_num_ctx": settings.ollama_num_ctx,
        "lm_studio_ttl": settings.lm_studio_ttl,
        "lm_studio_context_length": settings.lm_studio_context_length,
        "instant_skip_query_transformation": settings.instant_skip_query_transformation,
        "instant_skip_retrieval_evaluation": settings.instant_skip_retrieval_evaluation,
        "instant_skip_distillation_synthesis": settings.instant_skip_distillation_synthesis,
        "instant_skip_followup_rewrite": settings.instant_skip_followup_rewrite,
        "chunk_size": settings.chunk_size,
        "chunk_overlap": settings.chunk_overlap,
        "max_context_chunks": settings.max_context_chunks,
        "rag_relevance_threshold": settings.rag_relevance_threshold,
        "vector_top_k": settings.vector_top_k,
        "chunk_size_chars": settings.chunk_size_chars,
        "chunk_overlap_chars": settings.chunk_overlap_chars,
        "retrieval_top_k": settings.retrieval_top_k,
        "vector_metric": settings.vector_metric,
        "max_distance_threshold": settings.max_distance_threshold,
        "embedding_doc_prefix": settings.embedding_doc_prefix,
        "embedding_query_prefix": settings.embedding_query_prefix,
        "retrieval_window": settings.retrieval_window,
        "embedding_batch_size": settings.embedding_batch_size,
        # Embedding batching / cache / near-dup / orphan rescan (issue #513)
        "embedding_batch_max_chars": settings.embedding_batch_max_chars,
        "embedding_cache_max_entries": settings.embedding_cache_max_entries,
        "near_dup_threshold": settings.near_dup_threshold,
        "orphan_rescan_interval_seconds": settings.orphan_rescan_interval_seconds,
        "jobs_heartbeat_interval_seconds": settings.jobs_heartbeat_interval_seconds,
        "jobs_lease_reclaim_timeout_seconds": settings.jobs_lease_reclaim_timeout_seconds,
        "jobs_max_attempts": settings.jobs_max_attempts,
        "jobs_stall_timeout_seconds": settings.jobs_stall_timeout_seconds,
        "maintenance_mode": settings.maintenance_mode,
        "auto_scan_enabled": settings.auto_scan_enabled,
        "auto_scan_interval_minutes": settings.auto_scan_interval_minutes,
        "enable_model_validation": settings.enable_model_validation,
        "max_file_size_mb": settings.max_file_size_mb,
        "allowed_extensions": settings.allowed_extensions,
        "backend_cors_origins": settings.backend_cors_origins,
        "reranker_url": settings.reranker_url,
        "reranker_model": settings.reranker_model,
        "reranking_enabled": settings.reranking_enabled,
        "reranker_top_n": settings.reranker_top_n,
        "initial_retrieval_top_k": settings.initial_retrieval_top_k,
        # Retrieval scheduling + prompt budget (issue #511)
        "retrieval_consolidated_rerank": settings.retrieval_consolidated_rerank,
        "retrieval_kms_overlap": settings.retrieval_kms_overlap,
        "prompt_budget_enabled": settings.prompt_budget_enabled,
        "model_context_tokens": settings.model_context_tokens,
        "prompt_reserve_output_tokens": settings.prompt_reserve_output_tokens,
        "redis_io_timeout_seconds": settings.redis_io_timeout_seconds,
        "context_distiller_max_sentences": settings.context_distiller_max_sentences,
        "hybrid_search_enabled": settings.hybrid_search_enabled,
        "hybrid_alpha": settings.hybrid_alpha,
        # Wiki / Knowledge Compiler
        "wiki_enabled": settings.wiki_enabled,
        "wiki_compile_on_ingest": settings.wiki_compile_on_ingest,
        "wiki_compile_on_query": settings.wiki_compile_on_query,
        "wiki_compile_after_indexing": settings.wiki_compile_after_indexing,
        "wiki_lint_enabled": settings.wiki_lint_enabled,
        # Optional LLM Wiki Curator
        "wiki_llm_curator_enabled": settings.wiki_llm_curator_enabled,
        "wiki_llm_curator_url": settings.wiki_llm_curator_url,
        "wiki_llm_curator_model": settings.wiki_llm_curator_model,
        "wiki_llm_curator_temperature": settings.wiki_llm_curator_temperature,
        "wiki_llm_curator_max_input_chars": settings.wiki_llm_curator_max_input_chars,
        "wiki_llm_curator_max_output_tokens": settings.wiki_llm_curator_max_output_tokens,
        "wiki_llm_curator_timeout_sec": settings.wiki_llm_curator_timeout_sec,
        "wiki_llm_curator_concurrency": settings.wiki_llm_curator_concurrency,
        "wiki_llm_curator_mode": settings.wiki_llm_curator_mode,
        "wiki_llm_curator_require_quote_match": settings.wiki_llm_curator_require_quote_match,
        "wiki_llm_curator_require_chunk_id": settings.wiki_llm_curator_require_chunk_id,
        "wiki_llm_curator_run_on_ingest": settings.wiki_llm_curator_run_on_ingest,
        "wiki_llm_curator_run_on_query": settings.wiki_llm_curator_run_on_query,
        "wiki_llm_curator_run_on_manual": settings.wiki_llm_curator_run_on_manual,
        # KMS / Knowledge Management
        "kms_enabled": settings.kms_enabled,
        "kms_compile_on_ingest": settings.kms_compile_on_ingest,
        # Draft Room
        "draft_room_enabled": settings.draft_room_enabled,
        "general_chat_enabled": settings.general_chat_enabled,
        "donsetch_url": settings.donsetch_url,
        "general_chat_embedded": os.getenv("GENERAL_CHAT_EMBEDDED") == "1",
        # Multimodal artifact enrichment (issue #461)
        "multimodal_enrichment_enabled": settings.multimodal_enrichment_enabled,
        "multimodal_allowed_model_origins": list(settings.multimodal_allowed_model_origins),
        "multimodal_chat_url": settings.multimodal_chat_url,
        "multimodal_model": settings.multimodal_model,
        "multimodal_mode": settings.multimodal_mode,
        "multimodal_timeout_seconds": settings.multimodal_timeout_seconds,
        "multimodal_concurrency": settings.multimodal_concurrency,
        "multimodal_max_assets_per_batch": settings.multimodal_max_assets_per_batch,
        "multimodal_max_asset_bytes": settings.multimodal_max_asset_bytes,
        "multimodal_max_total_payload_bytes": settings.multimodal_max_total_payload_bytes,
        "multimodal_max_pixels": settings.multimodal_max_pixels,
        "multimodal_max_attempts": settings.multimodal_max_attempts,
        "multimodal_prompt_version": settings.multimodal_prompt_version,
        "multimodal_schema_version": settings.multimodal_schema_version,
        "multimodal_impl_version": settings.multimodal_impl_version,
        "multimodal_query_vision_enabled": settings.multimodal_query_vision_enabled,
    }
    # NOTE: callers MUST set base["effective_sources"] explicitly with a
    # real DB connection. _compute_effective_sources(None) would silently
    # return an all-"env"/"default" map (no kv visibility), which would
    # mislead the Models tab badges. Forcing the assignment at the call
    # site keeps the contract honest.
    return base


# Fields that disclose deployment infrastructure or configuration when
# returned by GET /settings: data storage location, listening port, CORS and
# service origins, service URLs, and model identities. Blank them for callers
# below the admin role so viewers/members cannot map the deployment or its
# configured model inventory. Admins/superadmins (and admin-secret /
# service-account callers, which are hardcoded to the superadmin role) still
# see the real values so the Settings form is populated for them.
INFRA_REDACTED_FIELDS: tuple[str, ...] = (
    "donsetch_url",
    "donsetch_api_key",
    "donsetch_api_key_set",
    "data_dir",
    "port",
    "backend_cors_origins",
    "ollama_embedding_url",
    "ollama_chat_url",
    "instant_chat_url",
    "editorial_chat_url",
    "reranker_url",
    "wiki_llm_curator_url",
    "embedding_model",
    "chat_model",
    "instant_chat_model",
    "editorial_chat_model",
    "reranker_model",
    "wiki_llm_curator_model",
    "multimodal_chat_url",
    "multimodal_model",
    # The multimodal allowlist is itself a list of normalized scheme://host:port
    # origins and reveals deployment topology. A non-empty list also reveals
    # that a multimodal backend is configured.
    "multimodal_allowed_model_origins",
    # Operator API-key presence flags (issue #622): whether a keyed provider
    # is in use is itself a configuration fact a non-admin should not learn.
    "chat_api_key",
    "instant_api_key",
    "editorial_api_key",
    "chat_api_key_set",
    "instant_api_key_set",
    "editorial_api_key_set",
)

# Redaction blanking is type-aware: these response fields must become False
# (not "") below admin or SettingsResponse validation would fail.
_REDACT_TO_FALSE_FIELDS: frozenset[str] = frozenset(
    {
        "chat_api_key_set",
        "instant_api_key_set",
        "editorial_api_key_set",
        "donsetch_api_key_set",
    }
)

# These feature flags can reveal which optional services are configured. Hide
# them from non-admin responses alongside the related infrastructure fields,
# but keep them separate from the type-aware blanking set above.
_NON_ADMIN_HIDDEN_FEATURE_FLAG_FIELDS: frozenset[str] = frozenset(
    {
        "wiki_llm_curator_enabled",
        "multimodal_enrichment_enabled",
        "multimodal_query_vision_enabled",
        "general_chat_embedded",
    }
)


def _redact_infra_for_non_admin(settings_dict: dict, role: str) -> dict:
    """Blank deployment details for callers below the admin role.

    Also forces ``wiki_llm_curator_enabled`` to False for non-admins: the
    curator URL and model are redacted, so leaving the enable flag True would
    (a) disclose that a curator backend is wired up and (b) trip the frontend
    "Curator URL is required when curator is enabled" validator
    (``useSettingsStore.ts`` validateForm) with spurious errors on a form the
    caller cannot successfully submit anyway (POST/PUT are admin-gated).

    Finally, strips the redacted fields' entries from ``effective_sources`` so a
    non-admin cannot infer from the kv/env/default provenance map whether a given
    infra URL was configured (a one-bit topology hint per field). The remaining
    non-infra entries are left intact for the frontend badges that render them.

    Admins and superadmins are returned unchanged.
    """
    from app.api.deps import UserRole

    if UserRole.level(role) >= UserRole.level("admin"):
        return settings_dict
    for field in INFRA_REDACTED_FIELDS:
        if field in settings_dict:
            # Redaction must be type-aware: multimodal_allowed_model_origins is a
            # list[str] response field, so blank it to [] (not "") or SettingsResponse
            # validation would fail for every non-admin. The api-key presence
            # flags (issue #622) are bools and blank to False for the same reason.
            if field in {"multimodal_allowed_model_origins", "backend_cors_origins"}:
                settings_dict[field] = []
            elif field == "port":
                settings_dict[field] = 0
            elif field in _REDACT_TO_FALSE_FIELDS:
                settings_dict[field] = False
            else:
                settings_dict[field] = ""
    # Keep redacted feature flags consistent with their hidden infrastructure
    # and remove their provenance just as for the infrastructure fields.
    for field in _NON_ADMIN_HIDDEN_FEATURE_FLAG_FIELDS:
        settings_dict[field] = False
    # Drop the provenance hints for redacted fields so a non-admin cannot learn
    # from effective_sources whether an infra URL or feature gate was set (kv).
    effective_sources = settings_dict.get("effective_sources")
    if isinstance(effective_sources, dict):
        for field in (*INFRA_REDACTED_FIELDS, *_NON_ADMIN_HIDDEN_FEATURE_FLAG_FIELDS):
            effective_sources.pop(field, None)
        for field in tuple(effective_sources):
            if field.startswith("multimodal_"):
                del effective_sources[field]
    return settings_dict


def _read_effective_source_values(source_kind: str, source_factory) -> dict:
    """Read a Pydantic settings source without letting inspection break GET."""
    try:
        source = source_factory()
    except (SettingsError, OSError, UnicodeDecodeError):
        logger.warning("Unable to inspect %s settings source", source_kind)
        return {}
    try:
        return source()
    except (SettingsError, OSError, UnicodeDecodeError):
        logger.warning("Unable to inspect %s settings source", source_kind)
        return {}


def _compute_effective_sources(conn: Optional[sqlite3.Connection]) -> dict[str, str]:
    """Map each ALLOWED_FIELD to the source of its current effective value.

    Precedence reflects actual runtime behaviour from
    ``backend/app/lifespan.py``: settings_kv is loaded at startup and
    ``setattr(settings, key, value)`` overwrites env-derived values, so
    persistence wins after the first save. Values:
      - "kv":      a row exists in ``settings_kv`` for this field.
      - "env":     no kv row, and Pydantic resolved the field from its
                   environment or configured dotenv source.
      - "default": neither.

    Each Pydantic source is inspected best-effort: a SettingsError or OSError
    produces an empty map for only that source, preserving the other source and
    any kv badges. Fields unavailable from a non-kv source fall back to the
    existing ``default`` badge. The Models tab uses this to label inputs honestly
    without disabling them on env presence.
    """
    kv_keys: set[str] = set()
    if conn is not None:
        try:
            cursor = conn.execute("SELECT key FROM settings_kv")
            kv_keys = {row[0] for row in cursor.fetchall()}
        except sqlite3.Error:
            kv_keys = set()
    settings_cls = type(settings)
    env_values = _read_effective_source_values(
        "environment", lambda: EnvSettingsSource(settings_cls)
    )
    dotenv_values = _read_effective_source_values(
        "dotenv",
        lambda: DotEnvSettingsSource(
            settings_cls,
            env_file=getattr(
                settings, "_configured_env_file", settings_cls.model_config.get("env_file")
            ),
        ),
    )

    def source_badge(field: str) -> str:
        # EnvSettingsSource has higher precedence than DotEnvSettingsSource.
        # Keep the existing UI convention that an explicit empty source value
        # receives the default badge, even though selected settings use empty
        # strings as meaningful runtime values. Aliased fields (e.g.
        # editorial_chat_url <- DRAFT_EDITORIAL_CHAT_URL) are keyed by their
        # alias in the source maps.
        field_info = settings_cls.model_fields.get(field)
        alias = getattr(field_info, "alias", None)
        for values in (env_values, dotenv_values):
            for key in (field, alias):
                if key and key in values:
                    return "env" if values[key] != "" else "default"
        return "default"

    out: dict[str, str] = {}

    for field in ALLOWED_FIELDS:
        if field in kv_keys:
            out[field] = "kv"
        else:
            out[field] = source_badge(field)
    return out


# PR #1198 feedback F-08: post_settings/put_settings are sync handlers
# (threadpool) and _hot_rebind_llm_clients is the sole writer of the client
# slots on app.state; serialize concurrent saves so two racing first-time
# activations cannot both see `client is None` and wire divergent client
# objects into app.state / rag_engine / the health checker.
_HOT_REBIND_LOCK = threading.Lock()


def _hot_rebind_llm_clients(app, update: SettingsUpdate) -> None:
    """Serialize the rebind work (race note above); see the locked body."""
    with _HOT_REBIND_LOCK:
        _hot_rebind_llm_clients_locked(app, update)


# Settings whose change must reach the running Thinking client.
_THINKING_CLIENT_FIELDS = (
    "ollama_chat_url",
    "chat_model",
    "thinking_max_tokens",
    "chat_api_key",
    "thinking_reasoning_control",
    "thinking_reasoning_effort",
    "ollama_keep_alive",
    "ollama_num_ctx",
)
# Settings whose change must reach the running Instant client in either
# topology (llm_topology itself swaps the Instant endpoint).
_INSTANT_CLIENT_FIELDS = (
    "llm_topology",
    "instant_chat_url",
    "instant_chat_model",
    "instant_max_tokens",
    "instant_enable_thinking",
    "instant_api_key",
    "instant_reasoning_control",
    "chat_api_key",
    "lm_studio_ttl",
    "lm_studio_context_length",
)
# Settings whose change must reach the running multimodal enrichment client.
_MULTIMODAL_CLIENT_FIELDS = (
    "multimodal_chat_url",
    "multimodal_model",
    "multimodal_timeout_seconds",
    "multimodal_concurrency",
    "multimodal_mode",
)
# In unified topology the Instant lane runs on the Thinking pair and control.
_UNIFIED_INSTANT_CLIENT_FIELDS = (
    "ollama_chat_url",
    "chat_model",
    "thinking_reasoning_control",
)


def _update_touches(update: SettingsUpdate, fields: tuple[str, ...]) -> bool:
    return any(getattr(update, field, None) is not None for field in fields)


def _reconfigure_kwargs(client_settings: dict) -> dict:
    """Map factory kwargs to ``LLMClient.reconfigure`` semantics.

    ``reconfigure`` treats ``api_key=None`` as "leave unchanged"; the factory
    uses ``None`` for "no key", so a cleared key must travel as ``""``.
    """
    kwargs = dict(client_settings)
    kwargs["api_key"] = kwargs.get("api_key") or ""
    return kwargs


def _hot_rebind_llm_clients_locked(app, update: SettingsUpdate) -> None:
    """Apply live endpoint/policy updates to the running LLMClient instances.

    The ``settings`` singleton has already been mutated by
    ``_apply_settings_update`` before this is called, so we read the new
    values from settings directly. We do NOT recreate the httpx pools —
    ``LLMClient.reconfigure`` mutates the request policy in place,
    preserving every external reference (LLMHealthChecker,
    background_processor, keepalive task, RAGEngine). The policy comes from
    the same ``thinking_client_settings`` / ``instant_client_settings``
    helpers the factories use, so a live save and a restart produce the same
    client. ``reconfigure``'s own per-field diff check skips no-op updates.

    Topology (``llm_topology``): in unified topology the Instant client is
    re-pointed at the Thinking pair (and follows its later changes); switching
    back to split re-points it at the INSTANT_CHAT_* pair.

    Late activation (issue #570): when the app booted unconfigured (client
    is None) and this update completes the endpoint pair, the missing
    client is constructed here and wired into ``app.state`` and the
    RAGEngine overrides. Construction is synchronous on purpose —
    ``LLMClient._ensure_started`` lazily starts the transport on the first
    request's own event loop, so the sync settings handlers need no loop
    and no cross-loop handoff happens. Residency priming (keep_alive /
    num_ctx / LM Studio context_length) for late-activated or reconfigured
    clients resumes on the next restart.
    """
    from app.services.llm_client import (
        ModelNotConfiguredError,
        create_instant_client,
        create_thinking_client,
        instant_client_settings,
        instant_endpoint_configured,
        is_unified_topology,
        thinking_client_settings,
        thinking_endpoint_configured,
    )

    thinking_client = getattr(app.state, "thinking_llm_client", None)
    instant_client = getattr(app.state, "instant_llm_client", None)
    thinking_touched = _update_touches(update, _THINKING_CLIENT_FIELDS)
    instant_touched = _update_touches(update, _INSTANT_CLIENT_FIELDS) or (
        is_unified_topology(settings)
        and _update_touches(update, _UNIFIED_INSTANT_CLIENT_FIELDS)
    )

    if thinking_client is not None and thinking_touched:
        if not thinking_endpoint_configured(settings):
            # The update cleared the pair: de-activate rather than
            # reconfigure — reconfigure would run assert_url_safe("") on the
            # now-empty URL and 500. Requests are 409-guarded from here on.
            logger.info(
                "Thinking chat endpoints cleared; existing client parked "
                "(chat returns 409 until reconfigured)"
            )
        else:
            # Issue #622: always pass the current key so a saved key change
            # (set or cleared) reaches the live client; "" clears.
            thinking_client.reconfigure(**_reconfigure_kwargs(thinking_client_settings(settings)))
    elif (
        thinking_client is None
        and (update.ollama_chat_url is not None or update.chat_model is not None)
        and thinking_endpoint_configured(settings)
    ):
        # Late activation: the pair just became complete on a previously
        # unconfigured boot. Construct and wire the client (see docstring).
        try:
            thinking_client = create_thinking_client()
        except ModelNotConfiguredError as exc:
            logger.debug("Thinking activation skipped: %s", exc)
        except URLBlocked as exc:
            # #799 AC3 class sibling: the constructor runs the live-DNS
            # assert_url_safe; an SSRF-rejected endpoint must skip the
            # activation (the app keeps its degraded client) instead of
            # 500-ing the settings save.
            logger.warning("Thinking activation blocked by SSRF guard: %s", exc)
        else:
            app.state.thinking_llm_client = thinking_client
            if getattr(app.state, "llm_client", None) is None:
                app.state.llm_client = thinking_client
            rag_engine = getattr(app.state, "rag_engine", None)
            if rag_engine is not None:
                engine_kwargs = {"thinking_client": thinking_client}
                if getattr(rag_engine, "llm_client", None) is None:
                    engine_kwargs["llm_client"] = thinking_client
                rag_engine.rebind_clients(**engine_kwargs)
            # #1179 AC2: the health checker must see the new client too, or
            # /api/llm-health/modes keeps reporting the thinking mode
            # unavailable until restart. getattr no-op covers checker-less
            # test applications.
            health_checker = getattr(app.state, "llm_health_checker", None)
            if health_checker is not None:
                health_checker.rebind_clients(thinking_client=thinking_client)
            logger.info(
                "Thinking chat model configured; client activated live (no restart needed)"
            )
    if instant_client is not None and instant_touched:
        if not instant_endpoint_configured(settings):
            # Cleared pair: de-activate (see the thinking branch above).
            logger.info(
                "Instant chat endpoints cleared; existing client parked "
                "(instant mode returns 409 until reconfigured)"
            )
        else:
            # Issue #554: the no-think control is re-selected from the
            # (possibly just-swapped) model and reasoning-control setting, so
            # a runtime model or topology swap installs OR removes the
            # control, failing open (no control) for unrecognized families.
            instant_client.reconfigure(**_reconfigure_kwargs(instant_client_settings(settings)))
    elif instant_client is None and instant_touched and instant_endpoint_configured(settings):
        # Late activation: see the thinking branch above.
        try:
            instant_client = create_instant_client()
        except ModelNotConfiguredError as exc:
            logger.debug("Instant activation skipped: %s", exc)
        except URLBlocked as exc:
            # #799 AC3 class sibling (instant leg): SSRF-rejected endpoint
            # skips the activation instead of 500-ing the settings save.
            logger.warning("Instant activation blocked by SSRF guard: %s", exc)
        else:
            app.state.instant_llm_client = instant_client
            rag_engine = getattr(app.state, "rag_engine", None)
            if rag_engine is not None:
                rag_engine.rebind_clients(instant_client=instant_client)
            # #1179 AC2 (instant sibling): same wiring as the thinking
            # branch above.
            health_checker = getattr(app.state, "llm_health_checker", None)
            if health_checker is not None:
                health_checker.rebind_clients(instant_client=instant_client)
            logger.info(
                "Instant chat model configured; client activated live (no restart needed)"
            )
    def _effective_ingestion_client() -> "object | None":
        # The selected mode's endpoint pair must be COMPLETE for its client
        # to serve ingestion work; a cleared pair detaches the worker (PR
        # #619 final-critic Round 3: parking a client must also unhook it
        # from the background processor, or contextual chunking keeps
        # sending to the endpoint the operator removed).
        if settings.ingestion_llm_mode == "instant":
            if not instant_endpoint_configured(settings):
                return None
            return instant_client
        if settings.ingestion_llm_mode == "thinking":
            if not thinking_endpoint_configured(settings):
                return None
            return thinking_client
        return None

    background_processor = getattr(app.state, "background_processor", None)
    if background_processor is not None and (
        update.ingestion_llm_mode is not None
        or (settings.ingestion_llm_mode == "instant" and instant_touched)
        or (
            settings.ingestion_llm_mode == "thinking"
            and (
                update.ollama_chat_url is not None
                or update.chat_model is not None
            )
        )
    ):
        background_processor.set_llm_client(_effective_ingestion_client())
    mm_client = getattr(app.state, "multimodal_client", None)
    if mm_client is not None and _update_touches(update, _MULTIMODAL_CLIENT_FIELDS):
        # Issue #1249: timeout, concurrency and mode reach the live
        # enrichment client too, not only URL and model. Query-time vision
        # builds a fresh client per request from live settings, so it needs
        # no rebind.
        mm_client.reconfigure(
            base_url=settings.multimodal_chat_url,
            model=settings.multimodal_model,
            timeout=settings.multimodal_timeout_seconds,
            concurrency=settings.multimodal_concurrency,
            logical_mode=settings.multimodal_mode or "thinking",
        )


def _apply_validated_settings(values: dict[str, object]) -> SettingsResponse:
    """Apply already-validated settings to the live singleton."""
    with settings_publication_lock:
        if any(
            key in values and values[key] != getattr(settings, key)
            for key in (
                "general_chat_enabled",
                "donsetch_url",
                "donsetch_api_key",
            )
        ):
            from app.general_access import revoke

            revoke()
        for field, value in values.items():
            setattr(settings, field, value)
    return SettingsResponse.model_validate(_build_settings_dict())


def _effective_embedding_identity() -> tuple[str, str, str]:
    """(model, doc_prefix, query_prefix) as the vector store validates them.

    Prefixes use the same falsy-to-empty-string normalization as
    ``VectorStore._compute_embedding_prefix_hash`` so ``None`` and ``""``
    compare equal — a None<->"" write is not an identity change. This tuple
    must stay in lockstep with ``validate_schema``'s compared identity
    (model id, dim, prefix hash): ``embedding_dim`` is deliberately absent
    only because it is not a settings-updatable field (not in
    ALLOWED_FIELDS) — if that ever changes, this tuple must grow too.
    """
    return (
        settings.embedding_model,
        str(settings.embedding_doc_prefix or ""),
        str(settings.embedding_query_prefix or ""),
    )


def _prior_embedding_config() -> dict:
    """Full embedding config BEFORE a save overwrites it (issue #696).

    Captured next to ``_effective_embedding_identity`` (i.e. before
    ``_apply_validated_settings``) so the draining snapshot describes the
    configuration the live vector index was actually built under. Prefixes
    are the RESOLVED effective values (Qwen auto-prefix rule keyed on the
    CURRENT model name) and the embedding endpoint URL is included — the
    sidecar identity records neither, and both are required to keep querying
    the old generation with its own embedder while a staged rebuild runs.
    """
    from app.services.embeddings import resolve_effective_prefixes

    doc_prefix, query_prefix = resolve_effective_prefixes(
        settings.embedding_model,
        settings.embedding_doc_prefix,
        settings.embedding_query_prefix,
    )
    return {
        "model": str(settings.embedding_model or ""),
        "url": str(settings.ollama_embedding_url or ""),
        "doc_prefix": doc_prefix,
        "query_prefix": query_prefix,
    }


def _invalidate_vector_store_readiness(app, prior_config: dict) -> None:
    """Mark the live vector store not-ready after an embedding-identity change.

    Issue #695: a runtime ``embedding_model`` / prefix change silently
    mismatches new-model query vectors against document vectors embedded by
    the old model until the next restart (``validate_schema``). Mirror the
    restart-time mismatch handling here so ``require_model_ready`` returns
    503 until an all-vault reindex that begins after the change completes
    (since issue #736, a vault-scoped completion no longer lifts the
    gate while it is down — only an all-vault reindex does).

    Issue #696: additionally persist the PRIOR embedding config
    (``prior_config``, captured before the save applied) as the draining
    snapshot, write-if-absent — the first identity-changing flip wins because
    the snapshot must describe the config the live table was built under; it
    is cleared only at staged cutover (reindex completion). The snapshot is
    what lets a same-dimension staged rebuild keep serving the previous
    generation with its own query embedder instead of 503ing. Best-effort:
    a snapshot failure must never block the save.
    """
    store = getattr(app.state, "vector_store", None)
    if store is None or not hasattr(store, "_ready"):
        return
    # Same transition VectorStore.mark_ready(False) performs (vector_store.py);
    # executed synchronously because these route handlers run off the event
    # loop and mark_ready is a coroutine. The guard + epoch bump (issue #736)
    # make this flip mutually exclusive with a reindex completion's
    # epoch-recheck + mark_ready(True) critical section, so a save landing in
    # the completion's final window can never be overwritten by a stale lift.
    with readiness_guard(store):
        store._ready = False
        store._readiness_epoch = getattr(store, "_readiness_epoch", 0) + 1
    register = getattr(store, "register_draining_embedding_config", None)
    if callable(register):
        try:
            register(prior_config)
        except Exception:  # noqa: BLE001 - snapshot write is best-effort
            logger.warning(
                "Failed to persist the draining embedding config after an "
                "identity change: during the next staged rebuild, queries "
                "will be admitted with UNPINNED embedding identity (new "
                "model vs old index) until cutover",
                exc_info=True,
            )
    logger.warning(
        "Embedding identity changed via settings API; vector store marked "
        "not ready (admin reindex required)"
    )


def _apply_settings_update(update: SettingsUpdate) -> SettingsResponse:
    """Validate, apply, and return updated settings.

    Route handlers persist first and call ``_apply_validated_settings`` only
    after commit. This helper remains for direct internal tests and callers that
    intentionally apply only to the live singleton.
    """
    values = _validate_settings_update(update)
    return _apply_validated_settings(values)


def _clear_embedding_startup_degrade(app, update: SettingsUpdate) -> None:
    """Lift the startup embedding-config degrade after a saved embedding URL.

    The lifespan sets ``app.state.embedding_config_ok = False`` when the boot
    URL failed the startup check (issue #1245). A committed save of
    ``ollama_embedding_url`` has passed the same shape + SSRF checks, and the
    live service reads the URL per request, so readiness recovers without a
    restart. An absent attribute (lifespan not run) stays absent.
    """
    if update.ollama_embedding_url is None:
        return
    if getattr(app.state, "embedding_config_ok", None) is False:
        app.state.embedding_config_ok = True
        logger.info("Embedding endpoint saved; startup embedding-config degrade cleared")


# post_settings/put_settings run in threadpool workers; serialize the KMS
# worker's check-and-construct so two racing saves cannot start two workers
# competing for the same job leases (issue #1246).
_KMS_WORKER_START_LOCK = threading.Lock()
# Same bound lifespan uses for the boot start.
_KMS_WORKER_START_TIMEOUT = 10


def _start_kms_worker_if_enabled(app, update: SettingsUpdate) -> None:
    """Start the KMS compile worker when ``kms_enabled`` is saved true live.

    Lifespan starts the worker only when KMS is enabled at boot, so turning
    it on later reopened the KMS routes and ingest-time job creation with no
    worker to drain the queue until restart (issue #1246). The handlers are
    sync ``def`` routes in an anyio worker thread, so ``start()`` runs on the
    app's event loop via ``anyio.from_thread.run``.

    Like lifespan, a new processor is published to the slot before it is
    started and stays there when the start fails or times out. A processor
    in the slot that is not running (a failed boot or live start) is
    started again on the same object; ``start()`` is retryable and reuses
    an orphan reset that is still running. A start failure is logged and
    never fails the save; the next enabling save retries. Turning KMS off
    live does not stop a running worker: it drains its queue and is stopped
    at shutdown.
    """
    if update.kms_enabled is not True:
        return
    with _KMS_WORKER_START_LOCK:
        if not settings.kms_enabled:
            return
        processor = getattr(app.state, "kms_compile_processor", None)
        if processor is not None and processor.is_running:
            return
        if processor is not None and processor.is_stopped:
            # Lifespan shutdown stopped it; a save racing shutdown must not
            # start a new poll task after stop().
            return
        if processor is None and getattr(app.state, "db_pool", None) is None:
            logger.warning(
                "KMS enabled but no database pool is available; "
                "KMSCompileProcessor not started (starts at next restart)"
            )
            return
        try:
            if processor is None:
                processor = KMSCompileProcessor(pool=app.state.db_pool)
                app.state.kms_compile_processor = processor

            async def _start() -> None:
                await asyncio.wait_for(
                    processor.start(), timeout=_KMS_WORKER_START_TIMEOUT
                )

            anyio.from_thread.run(_start)
        # CancelledError is a BaseException: it reaches this thread when the
        # loop cancels the start task (shutdown), and must not fail the save.
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            logger.warning(
                "KMSCompileProcessor live start failed (the next save that "
                "enables KMS, or a restart, retries): %s",
                exc,
            )
            return
        logger.info("KMS enabled; KMSCompileProcessor started live (no restart needed)")


def _reconcile_file_watcher(request: Request) -> None:
    """Reconcile the running FileWatcher with the saved auto-scan settings.

    Issue #494 CONFIG-001: the watcher used to be started once at app startup
    and never re-evaluated, so saving ``auto_scan_enabled`` /
    ``auto_scan_interval_minutes`` had no effect until a restart. Lifespan
    stores the watcher on ``app.state.file_watcher``; ``FileWatcher.reconcile``
    is thread-safe (it marshals lifecycle transitions onto the event loop that
    owns the watch task), so it is safe to call from these sync handlers.
    Failures must never fail the save itself — the persisted value still
    applies on the next startup.
    """
    watcher = getattr(request.app.state, "file_watcher", None)
    if watcher is None:
        return
    try:
        watcher.reconcile(settings)
    except Exception:
        logger.exception(
            "FileWatcher reconcile failed after settings save (saved values "
            "still apply at next startup)"
        )


@router.get("/settings/", response_model=SettingsResponse, include_in_schema=False)
@router.get("/settings", response_model=SettingsResponse)
def get_settings(
    user: dict = Depends(get_current_active_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    """Return current public settings dict (including embedding_batch_size).

    Infra-URL and model-name fields are redacted for callers below the admin
    role (see ``_redact_infra_for_non_admin``); admin/superadmin callers
    receive the full values to populate the Settings form.
    """
    settings_dict = _build_settings_dict()
    settings_dict["effective_sources"] = _compute_effective_sources(conn)
    settings_dict = _redact_infra_for_non_admin(
        settings_dict, user.get("role", "viewer")
    )
    return SettingsResponse.model_validate(settings_dict)


# Settings writes run in worker threads of a single app process. Keep validation
# against live settings, the SQLite commit, and publication in writer order.
_SETTINGS_SAVE_LOCK = threading.Lock()


def _editorial_origin(url: str) -> tuple[str, bytes, int] | None:
    if not url:
        return None
    scheme, _, port = _parse_strict_origin(url, allow_path=True)
    # Use the same hostname normalization as the HTTP transport.
    return scheme, httpx.URL(url).raw_host.rstrip(b"."), port


def _same_editorial_origin(left: str, right: str) -> bool:
    try:
        return _editorial_origin(left) == _editorial_origin(right)
    except (ProviderPolicyError, ValueError, httpx.InvalidURL):
        return False


_DONSETCH_API_KEY_BINDING_SETTING = "donsetch_api_key_url"


def _prepare_donsetch_settings_write(
    conn: sqlite3.Connection, update: SettingsUpdate, values: dict
) -> None:
    """Keep the write-only Donsetch key bound to its exact submitted URL."""
    if update.donsetch_url is None and update.donsetch_api_key is None:
        return
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    stored = dict(
        conn.execute(
            "SELECT key, value FROM settings_kv WHERE key IN "
            "('donsetch_url', 'donsetch_api_key', ?) ",
            (_DONSETCH_API_KEY_BINDING_SETTING,),
        )
    )

    def decode(field: str):
        raw = stored.get(field)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw

    current_url = settings.donsetch_url
    destination = current_url if update.donsetch_url is None else update.donsetch_url
    submitted_key = update.donsetch_api_key
    stored_url = decode("donsetch_url")
    stored_key = decode("donsetch_api_key")
    raw_bound_url = stored.get(_DONSETCH_API_KEY_BINDING_SETTING)
    try:
        bound_url = json.loads(raw_bound_url) if raw_bound_url is not None else None
    except (TypeError, ValueError):
        bound_url = None

    if submitted_key:
        if update.donsetch_url is None or not destination:
            raise HTTPException(
                status_code=422,
                detail="Submit donsetch_url with the Donsetch API key.",
            )
        conn.execute(
            "INSERT OR REPLACE INTO settings_kv (key, value, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP)",
            (_DONSETCH_API_KEY_BINDING_SETTING, json.dumps(destination)),
        )
        return

    if submitted_key == "":
        values["donsetch_api_key"] = ""
        binding_value = ""
    else:
        endpoint_changed = (
            destination != stored_url
            if "donsetch_url" in stored and isinstance(stored_url, str)
            else destination != current_url or "donsetch_url" in stored
        )
        stored_key_set = bool(stored_key)
        binding_changed = stored_key_set and bound_url != destination
        runtime_key_mismatch = bool(settings.donsetch_api_key) and destination != current_url
        if not endpoint_changed and not binding_changed and not runtime_key_mismatch:
            return
        # The endpoint was rotated without a replacement key, or the persisted
        # key was bound elsewhere. Persist an explicit blank to shadow any env
        # key on this URL and on every later reload.
        values["donsetch_api_key"] = ""
        binding_value = ""

    conn.execute(
        "INSERT OR REPLACE INTO settings_kv (key, value, updated_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        (_DONSETCH_API_KEY_BINDING_SETTING, json.dumps(binding_value)),
    )


def _prepare_editorial_settings_write(
    conn: sqlite3.Connection, update: SettingsUpdate, values: dict
) -> None:
    """Keep credential and endpoint updates ordered across SQLite writers."""
    if update.editorial_chat_url is None and update.editorial_api_key is None:
        return
    if not conn.in_transaction:
        # Serialize the origin read and write across independent SQLite connections.
        conn.execute("BEGIN IMMEDIATE")
    stored = dict(conn.execute(
        "SELECT key, value FROM settings_kv WHERE key IN "
        "('editorial_chat_url', 'editorial_api_key')"
    ))
    stored_url = None
    if "editorial_chat_url" in stored:
        raw_url = stored["editorial_chat_url"]
        try:
            stored_url = json.loads(raw_url)
        except (TypeError, ValueError):
            stored_url = raw_url

    current_url = settings.editorial_chat_url
    destination = current_url if update.editorial_chat_url is None else update.editorial_chat_url
    if update.editorial_api_key and not destination:
        raise HTTPException(
            status_code=422,
            detail="Configure the Editorial endpoint before saving its API key.",
        )
    if update.editorial_api_key and update.editorial_chat_url is None:
        if stored_url is not None and (
            not isinstance(stored_url, str)
            or not _same_editorial_origin(stored_url, current_url)
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "The saved Editorial provider changed. Reload settings and verify "
                    "the saved endpoint before entering its key again. If this conflict "
                    "persists, ask your operator to restart the stale worker before retrying."
                ),
            )
        # Persist the current destination with the key so an environment
        # change on a later boot cannot redirect the credential.
        values["editorial_chat_url"] = current_url if stored_url is None else stored_url

    if not update.editorial_chat_url or update.editorial_api_key is not None:
        return
    raw_key = stored.get("editorial_api_key")
    try:
        stored_key_set = bool(json.loads(raw_key)) if raw_key is not None else False
    except (TypeError, ValueError):
        stored_key_set = True
    if (
        settings.editorial_api_key and not _same_editorial_origin(destination, current_url)
    ) or (
        stored_key_set and (
            not isinstance(stored_url, str)
            or not _same_editorial_origin(destination, stored_url)
        )
    ):
        raise HTTPException(
            status_code=422,
            detail="Replace or clear the Editorial API key when changing provider.",
        )


def _save_settings(
    update: SettingsUpdate, request: Request, conn: sqlite3.Connection
) -> SettingsResponse:
    _validate_updated_urls(update)
    with _SETTINGS_SAVE_LOCK:
        _enforce_curator_required_when_enabled(update)
        values = _validate_settings_update(update, validate_urls=False)
        prior_embedding_identity = _effective_embedding_identity()
        prior_embedding_config = _prior_embedding_config()
        values = _persist_settings(conn, update, values)
        _apply_validated_settings(values)
        if _effective_embedding_identity() != prior_embedding_identity:
            # The database is already committed. Invalidate readiness before
            # a client rebind can fail (issue #695).
            _invalidate_vector_store_readiness(request.app, prior_embedding_config)
        _clear_embedding_startup_degrade(request.app, update)

    # KMS startup can wait for work on the app loop. Release the write lock
    # before it, and retain its ordering before the fallible rebind (#1246).
    _start_kms_worker_if_enabled(request.app, update)
    with _SETTINGS_SAVE_LOCK:
        _hot_rebind_llm_clients(request.app, update)
        if (
            update.auto_scan_enabled is not None
            or update.auto_scan_interval_minutes is not None
        ):
            _reconcile_file_watcher(request)
        return SettingsResponse.model_validate(
            {**_build_settings_dict(), "effective_sources": _compute_effective_sources(conn)}
        )


@router.post("/settings/", response_model=SettingsResponse, include_in_schema=False)
@router.post("/settings", response_model=SettingsResponse)
@limiter.limit(settings.admin_rate_limit)
def post_settings(
    update: SettingsUpdate,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    _role: dict = Depends(require_role("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Apply settings update and persist to database."""
    return _save_settings(update, request, conn)


@router.put("/settings/", response_model=SettingsResponse, include_in_schema=False)
@router.put("/settings", response_model=SettingsResponse)
@limiter.limit(settings.admin_rate_limit)
def put_settings(
    update: SettingsUpdate,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    _role: dict = Depends(require_role("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Update settings (upserts into settings_kv)."""
    return _save_settings(update, request, conn)


@router.get("/csrf-token")
def get_csrf_token(
    response: Response,
    csrf_manager: CSRFManager = Depends(get_csrf_manager),
):
    token = issue_csrf_token(response, csrf_manager)
    return {"csrf_token": token}


def _embedding_probe_payload(url: str) -> dict:
    """Build the minimal embedding request for the connectivity probe.

    Mirrors ``EmbeddingService._build_payload``'s provider dialects (issue
    #494 OPS-007): embedding endpoints are POST-only, so the probe must speak
    the same body shape the service itself sends —
      - OpenAI ``/v1/embeddings`` and modern Ollama ``/api/embed``:
        ``{"model", "input"}``;
      - native TEI ``/embed``: ``{"inputs"}`` (single-model server, no model
        field);
      - legacy Ollama ``/api/embeddings`` and bare hosts: per-item
        ``{"model", "prompt"}``.
    """
    path = urlparse(url).path
    if "/v1/embeddings" in path or path.rstrip("/").endswith("/api/embed"):
        return {"model": settings.embedding_model, "input": "ping"}
    if path.rstrip("/").endswith("/embed"):
        # Native TEI serves a single model, so no model field is sent.
        return {"inputs": "ping"}
    if "/api/embeddings" in path:
        return {"model": settings.embedding_model, "prompt": "ping"}
    # No explicit path: mirror _detect_provider_mode's PORT-based resolution
    # (review F6, PR #576) — bare :8080 is TEI, bare :1234 is LM Studio
    # OpenAI; anything else defaults to the legacy Ollama dialect.
    port = urlparse(url).port
    if port == 8080:
        return {"inputs": "ping"}
    if port == 1234:
        return {"model": settings.embedding_model, "input": "ping"}
    return {"model": settings.embedding_model, "prompt": "ping"}


@router.get("/settings/connection")
@limiter.limit(settings.admin_rate_limit)
async def test_connection(request: Request, user: dict = Depends(get_current_active_user)):
    """Test connectivity to Ollama endpoints and reranker.

    The embeddings target is probed with a minimal POST embedding request
    (embedding endpoints are POST-only; a GET probe made every healthy
    provider answer 405 and report disconnected — issue #494 OPS-007).
    Any 2xx response means the endpoint is ready. Chat and reranker targets
    keep the GET probe. Result fields distinguish failure modes: an
    ``error`` entry prefixed ``transport failure`` means the endpoint was
    unreachable; an HTTP status with ``ok=False`` means the request was
    served but the probe failed (e.g. inference error on the embeddings
    POST).

    Callers below the admin role (issue #660) receive the target name
    instead of the configured URL, no local-mode ``model`` entry, and — on
    the two except-site branches — error details reduced to the exception
    type name after the classification prefix (``SSRF blocked:
    URLBlocked``, ``transport failure: ConnectError``), so no configured
    host, resolved address, or URL fragment is disclosed. The
    ``embedding inference failed (HTTP N)`` message carries no
    configuration values and is kept verbatim. Admin/superadmin responses
    are unchanged.
    """
    targets = {
        "embeddings": settings.ollama_embedding_url,
        "chat": settings.ollama_chat_url,
    }
    reranker_url = (settings.reranker_url or "").strip()
    if reranker_url:
        targets["reranker"] = reranker_url

    # Role-aware redaction (issue #660): callers below the admin role must not
    # learn the deployment's inference topology. Applied to the finished
    # result dict just before returning, mirroring _redact_infra_for_non_admin.
    from app.api.deps import UserRole

    redact = UserRole.level(user.get("role", "viewer")) < UserRole.level("admin")

    async with httpx.AsyncClient(
        timeout=5.0,
        follow_redirects=False,
        transport=SSRFSafeTransport(),
    ) as client:
        results = {}
        error_types: dict[str, str] = {}
        for name, url in targets.items():
            try:
                try:
                    assert_url_safe(url)
                except URLBlocked as exc:
                    error_types[name] = type(exc).__name__
                    results[name] = {
                        "url": url,
                        "status": None,
                        "ok": False,
                        "error": f"SSRF blocked: {exc}",
                    }
                    continue
                if name == "embeddings":
                    # POST-only endpoint: probe with a real (minimal)
                    # embedding request so 2xx == actually ready to embed.
                    response = await client.post(
                        url, json=_embedding_probe_payload(url)
                    )
                    result = {
                        "url": url,
                        "status": response.status_code,
                        "ok": response.status_code < 300,
                    }
                    if response.status_code >= 300:
                        result["error"] = (
                            "embedding inference failed "
                            f"(HTTP {response.status_code})"
                        )
                    results[name] = result
                else:
                    response = await client.get(url)
                    results[name] = {
                        "url": url,
                        "status": response.status_code,
                        "ok": response.status_code < 300,
                    }
            except Exception as exc:
                error_types[name] = type(exc).__name__
                results[name] = {
                    "url": url,
                    "status": None,
                    "ok": False,
                    "error": f"transport failure: {exc}",
                }

        # Only add local mode result if reranker wasn't tested (i.e., reranker_url was not set)
        if "reranker" not in results:
            results["reranker"] = {
                "url": "local (sentence-transformers)",
                "ok": True,
                "status": "local",
                "model": settings.reranker_model,
            }

    if redact:
        for name, entry in results.items():
            if name in targets:
                # Fail-closed: every probed entry carries the configured URL
                # today; replace unconditionally so future drift cannot dodge
                # redaction.
                entry["url"] = name
            # Loop-level, OUTSIDE the guard: the local-mode entry exists only
            # when "reranker" is NOT in targets (reranker_url falsy), so a
            # guarded pop would skip exactly the entry that carries the model
            # disclosure.
            entry.pop("model", None)
            if name in error_types and entry.get("error"):
                # Type-level error summary for non-admins: keep the
                # classification prefix verbatim, swap the detail for the
                # exception type name. Invariant: today every
                # error_types[name] entry also carries an "error" key (both
                # except sites set it); the .get() guard keeps this safe if a
                # future branch records a type without an error. Converse
                # hazard: an error string built OUTSIDE the two except sites
                # (the chat/reranker GET >=300 branches set no error today)
                # would bypass this rewrite entirely — route any future error
                # construction through an except site or extend error_types.
                entry["error"] = (
                    entry["error"].split(":", 1)[0] + ": " + error_types[name]
                )
    return results


class _ProbeBody(BaseModel):
    """Operator-supplied endpoint probe (issue #622 first-setup wizard).

    The wizard validates just-typed values BEFORE saving, so unlike
    ``GET /settings/connection`` this takes the candidate endpoint as input.
    ``target`` is advisory metadata for the response contract; ``api_key``
    is optional (keyed remote providers) and never persisted or logged.
    """

    target: str
    base_url: str
    model: str
    api_key: Optional[str] = None

    @field_validator("model")
    @classmethod
    def _reject_control_characters(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and any(ord(c) < 32 or ord(c) == 127 for c in v):
            raise ValueError("must not contain control characters")
        return v

    @field_validator("base_url")
    @classmethod
    def _bound_base_url(cls, v: str) -> str:
        if len(v) > 2048:
            raise ValueError("base_url must be at most 2048 characters")
        return v

    @field_validator("model")
    @classmethod
    def _bound_model(cls, v: str) -> str:
        if len(v) > 256:
            raise ValueError("model must be at most 256 characters")
        return v

    @field_validator("api_key")
    @classmethod
    def _bound_api_key(cls, v: Optional[str]) -> Optional[str]:
        return _validate_api_key(v)


@router.post("/settings/probe")
@limiter.limit(settings.admin_rate_limit)
async def probe_model_endpoint(
    request: Request,
    body: _ProbeBody,
    _role: dict = Depends(require_role("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Probe an operator-supplied {base_url, model} pair (issue #622, AC3).

    Admin-gated like PUT /settings (an arbitrary-URL probe is an SSRF
    surface) and CSRF-protected as a POST. Validates the pair is complete
    (422 otherwise — a filled request NEVER yields ``not_configured``),
    runs the same ``assert_url_safe`` gate as the settings validator (422
    ``Unsafe probe URL: ...``), then maps the ModelChecker dialect-chain
    result onto ``{status: ok|unreachable|model_mismatch, detail}``.
    Transport is mocked-fake friendly: the checker receives the client this
    handler constructs, so tests can stand in for httpx wholesale.
    """
    target = (body.target or "").strip().lower()
    if target not in ("thinking", "instant"):
        raise HTTPException(
            status_code=422,
            detail="target must be 'thinking' or 'instant'",
        )
    base_url = (body.base_url or "").strip()
    model = (body.model or "").strip()
    if not base_url or not model:
        raise HTTPException(
            status_code=422,
            detail="base_url and model are required",
        )
    try:
        assert_url_safe(base_url)
    except URLBlocked as exc:
        raise HTTPException(
            status_code=422, detail=f"Unsafe probe URL: {exc}"
        ) from exc

    from app.services.model_checker import ModelChecker

    checker = ModelChecker()
    headers = {"Authorization": f"Bearer {body.api_key}"} if body.api_key else None
    # follow_redirects=False + SSRFSafeTransport mirror check_models: a 30x
    # must not bypass the SSRF gate, and the resolved IP is re-validated at
    # request time (DNS-rebinding TOCTOU).
    async with httpx.AsyncClient(
        timeout=checker.timeout,
        follow_redirects=False,
        transport=SSRFSafeTransport(),
        headers=headers,
    ) as client:
        return await checker.check_endpoint(client, base_url, model)


class _CuratorTestBody(BaseModel):
    """Optional inline override for the curator test endpoint.

    When the body is empty, the test uses the persisted curator settings
    (typical case after Save). The frontend sends an inline override so
    the operator can validate a URL/model BEFORE saving. Validation rules
    mirror SettingsUpdate.validate_curator_url / validate_curator_model.
    """

    url: Optional[str] = None
    model: Optional[str] = None

    @field_validator("url", mode="before")
    @classmethod
    def _validate_url(cls, value):
        return SettingsUpdate.validate_curator_url(value)

    @field_validator("model", mode="before")
    @classmethod
    def _validate_model(cls, value):
        return SettingsUpdate.validate_curator_model(value)


@router.post("/settings/curator/test")
@limiter.limit(settings.admin_rate_limit)
async def test_curator_connection(
    request: Request,
    body: Optional[_CuratorTestBody] = None,
    _role: dict = Depends(require_role("admin")),
    _csrf_token: str = Depends(csrf_protect),
):
    """Validate the curator endpoint by issuing a tiny JSON-only ping.

    SSRF-guarded: rejects RFC1918 / loopback / link-local destinations
    unless ``ALLOW_LOCAL_CURATOR=1`` is set. The ping uses
    ``max_tokens=16`` and ``temperature=0`` so it is cheap even when
    pointed at a real model. We never follow redirects.

    Returns ``{ok, model, latency_ms, error?}`` shape — never throws to
    the client; errors are surfaced in the body so the UI can render
    them inline.
    """
    from app.services.curator_ssrf import (
        CuratorURLBlocked,
        assert_curator_url_safe,
        local_curator_opt_in_enabled,
    )

    url = (body.url if body and body.url is not None else settings.wiki_llm_curator_url) or ""
    model = (
        body.model if body and body.model is not None else settings.wiki_llm_curator_model
    ) or ""

    if not url.strip() or not model.strip():
        return {
            "ok": False,
            "model": model,
            "latency_ms": None,
            "error": "Curator URL and model are required.",
        }

    # SSRF guard. It resolves DNS (blocking getaddrinfo), so it runs off the
    # event loop (issue #1251).
    try:
        await asyncio.to_thread(assert_curator_url_safe, url)
    except CuratorURLBlocked as e:
        return {
            "ok": False,
            "model": model,
            "latency_ms": None,
            "error": str(e),
        }

    import time as _time

    base = url.rstrip("/")
    endpoint = base if base.endswith("/v1/chat/completions") else (
        base + "/v1/chat/completions"
    )
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a JSON-only echo. Reply with the literal JSON "
                    'object {"ok": true} and nothing else.'
                ),
            },
            {"role": "user", "content": '{"ping": true}'},
        ],
        "temperature": 0.0,
        "max_tokens": 16,
        "stream": False,
    }
    from app.services.llm_client import family_no_think_template_kwargs

    _probe_no_think = family_no_think_template_kwargs(model)
    if _probe_no_think:
        payload["chat_template_kwargs"] = _probe_no_think
    timeout = float(settings.wiki_llm_curator_timeout_sec or 10.0)
    timeout = min(max(timeout, 1.0), 30.0)  # cap test calls at 30s

    started = _time.monotonic()
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            # Same ALLOW_LOCAL_CURATOR opt-in as the guard above (issue #1251).
            transport=SSRFSafeTransport(opt_in_enabled=local_curator_opt_in_enabled),
        ) as client:
            resp = await client.post(endpoint, json=payload)
        latency_ms = int((_time.monotonic() - started) * 1000)
        if not 200 <= resp.status_code < 300:
            logger.debug(
                "Curator probe error body (HTTP %d): %s",
                resp.status_code,
                resp.text,
            )
            return {
                "ok": False,
                "model": model,
                "latency_ms": latency_ms,
                # Issue #982: the admin response keeps only a bounded summary.
                "error": (
                    f"Curator returned HTTP {resp.status_code} "
                    f"(body_len={len(resp.text)})"
                ),
            }
        try:
            content = resp.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            content = None
        ok = isinstance(content, str) and bool(content.strip())
        return {
            "ok": ok,
            "model": model,
            "latency_ms": latency_ms,
            "error": None if ok else "Curator returned no usable model reply.",
        }
    except httpx.TimeoutException:
        latency_ms = int((_time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "model": model,
            "latency_ms": latency_ms,
            "error": f"Curator endpoint timed out after {timeout}s.",
        }
    except Exception as e:  # broad: surface any transport error to the UI
        latency_ms = int((_time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "model": model,
            "latency_ms": latency_ms,
            "error": str(e)[:300],
        }
