"""Structured trace instrumentation for RAG queries (P3.1).

A :class:`RAGTrace` accumulates the per-query observability data that the
engine emits at each pipeline stage: query transformation, retrieval,
fusion, reranking, distillation, packing, parent-window expansion, and
generation/citation validation.

Traces are always built (cheap; just a dict). They are emitted to the
logger at INFO level for any query, and surfaced in the streaming
``done`` event's ``trace`` field when ``settings.rag_trace_in_response``
is true. The default keeps trace data out of normal user-visible
metadata — operators flip the flag on for evaluation runs.

The logged form never contains user-derived query or answer text: ``log()``
emits ``to_log_dict()``, an ALLOWLIST projection of the trace — only the
fields allowlisted in ``_LOG_SAFE_FIELDS`` flow verbatim (counts, statuses,
ids, labels, timing), each of the user-derived fields listed in
``_REDACTED_FIELDS`` is emitted as an explicit length/hash/count summary
written per field in ``to_log_dict()``, and any field neither set names is
excluded from the log form by default. ``to_dict()`` (which keeps the
raw text fields) is reserved for the streaming ``done`` event's ``trace``
field behind ``settings.rag_trace_in_response``.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Fields safe to log verbatim: counts, statuses, identifiers, labels, timing
# and flags — never user/LLM-derived free text. The logged form is an
# allowlist: a field is emitted only if explicitly listed here. The fields in
# _REDACTED_FIELDS (below) are the classification counterpart — they name the
# user-derived text fields whose summaries to_log_dict() emits explicitly
# instead of iterating this set. Adding a trace field therefore requires an
# explicit classification decision — enforced by
# tests/test_no_query_text_in_default_logs.py (allowlist parity guard, issue
# #710), which fails until a new field joins one of the two sets.
_LOG_SAFE_FIELDS: frozenset = frozenset(
    {
        "fts_status",
        "fts_exceptions",
        "fused_hits",
        "reranked_hits",
        "rerank_status",
        "filtered_hits",
        "distance_threshold",
        "distillation_before",
        "distillation_after",
        "parent_windows_expanded",
        "token_pack_included",
        "token_pack_skipped",
        "token_pack_truncated",
        "final_sources",
        "final_memories",
        "cited_sources",
        "cited_memories",
        "invalid_citations",
        "citation_confidence",
        "answer_supported",
        "exact_match_promoted",
        "multi_scale_used",
        "dense_hits_per_variant",
        "wiki_candidates_total",
        "wiki_injected",
        "wiki_cited",
        "wiki_filtered",
        "answer_source_mode",
        "fusion_used",
        "ab_experiment_id",
        "ab_variant",
        "prompt_version",
        "artifact_sources_retrieved",
        "vision_eligible",
        "vision_selected",
        "vision_deduped",
        "vision_capped",
        "vision_used",
        "vision_proxy_only",
        "vision_policy_blocked",
        "vision_asset_missing",
        "vision_provider_unavailable",
        "vision_empty_response",
        "vision_latency_ms",
        "vision_payload_bytes",
        "finish_reason",
        # Issue #1343: stage latencies in ms (numbers only).
        "timings",
    }
)

# User-derived text fields: the raw chat input, its transforms/rewrites, the
# LLM-generated query plan, dropped query variants, and answer sentences with
# no supporting citation. These carry the same (or LLM-rewritten) user text as
# original_query and must never reach the default (INFO) log verbatim; the
# log form keeps only count / length+hash summaries (issue #710, contract
# from #287: no raw user/query text at default log level).
_REDACTED_FIELDS: frozenset = frozenset(
    {
        "original_query",
        "transformed_queries",
        "variants_dropped",
        "wiki_query",
        "followup_rewrite",
        "query_plan",
        "unverifiable_claims",
        # Issue #1343: the evidence ledger (chunk/file ids per stage) and the
        # pronoun-reference analysis (entity names from the conversation).
        # The log form keeps per-stage counts / status only.
        "evidence",
        "reference",
    }
)


@dataclass
class RAGTrace:
    """Aggregated observability snapshot for a single RAG query."""

    original_query: str = ""
    transformed_queries: List[str] = field(default_factory=list)
    variants_dropped: List[str] = field(default_factory=list)
    dense_hits_per_variant: List[int] = field(default_factory=list)
    fts_status: str = "disabled"
    fts_exceptions: int = 0
    fused_hits: int = 0
    reranked_hits: Optional[int] = None
    rerank_status: str = "disabled"
    filtered_hits: int = 0
    distance_threshold: Optional[float] = None
    distillation_before: Optional[int] = None
    distillation_after: Optional[int] = None
    parent_windows_expanded: int = 0
    token_pack_included: int = 0
    token_pack_skipped: int = 0
    token_pack_truncated: int = 0
    final_sources: List[str] = field(default_factory=list)
    final_memories: List[str] = field(default_factory=list)
    cited_sources: List[str] = field(default_factory=list)
    cited_memories: List[str] = field(default_factory=list)
    invalid_citations: List[str] = field(default_factory=list)
    # FR-004: per-citation confidence scores (label -> Jaccard overlap [0,1])
    citation_confidence: Dict[str, float] = field(default_factory=dict)
    # FR-004: answer sentences with no citation and low source overlap
    unverifiable_claims: List[str] = field(default_factory=list)
    answer_supported: Optional[bool] = None
    exact_match_promoted: bool = False
    multi_scale_used: bool = False
    # Wiki retrieval fields
    wiki_query: str = ""
    wiki_candidates_total: int = 0
    wiki_injected: int = 0
    wiki_cited: List[str] = field(default_factory=list)
    wiki_filtered: List[str] = field(default_factory=list)
    answer_source_mode: str = "documents"
    # Set when a short/referential follow-up is rewritten before retrieval.
    followup_rewrite: Optional[str] = None
    # FR-002 part 1: LLM-generated sub-query plan from QueryPlanner.
    # Populated by RAGEngine._run_query_plan() during query processing.
    # Consumed by task 3.2 (orchestration/fusion). Empty list means
    # the planner was not invoked or returned no plan.
    query_plan: List[str] = field(default_factory=list)
    # FR-002 part 2: Set True when sub-query RRF fusion was applied.
    fusion_used: bool = False
    # FR-007 part 3: A/B experiment observability.
    ab_experiment_id: Optional[int] = None
    ab_variant: Optional[str] = None  # 'control' | 'challenger' | None
    # SC-015: effective prompt version label used for this query (e.g. 'v1', 'v3.5-org-override')
    prompt_version: Optional[str] = None
    # --- Multi-modal query-time vision aggregates (issue #462) ---
    # Safe counts/aggregates only — never bytes, paths, prompts, or model bodies.
    artifact_sources_retrieved: int = 0
    vision_eligible: int = 0
    vision_selected: int = 0
    vision_deduped: int = 0
    vision_capped: int = 0
    vision_used: int = 0
    vision_proxy_only: int = 0
    vision_policy_blocked: int = 0
    vision_asset_missing: int = 0
    vision_provider_unavailable: int = 0
    vision_empty_response: int = 0  # issue #480 (B2)
    vision_latency_ms: Optional[float] = None
    vision_payload_bytes: int = 0
    # Issue #511 B2 (FULL-ENH-01): provider-reported generation stop reason
    # (e.g. "length" — the answer was cut by the output-token budget) read
    # from the active LLM client's last_metrics after generation. Additive
    # field: None when the provider did not report one.
    finish_reason: Optional[str] = None
    # Issue #1343: request-scoped evidence ledger (EvidenceLedger.to_dict()),
    # stage latencies measured from query() entry, and the pronoun-reference
    # analysis (status, candidates, resolved entity) for the question.
    evidence: Dict[str, Any] = field(default_factory=dict)
    timings: Dict[str, float] = field(default_factory=dict)
    reference: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "original_query": self.original_query,
            "transformed_queries": list(self.transformed_queries),
            "variants_dropped": list(self.variants_dropped),
            "dense_hits_per_variant": list(self.dense_hits_per_variant),
            "fts_status": self.fts_status,
            "fts_exceptions": self.fts_exceptions,
            "fused_hits": self.fused_hits,
            "reranked_hits": self.reranked_hits,
            "rerank_status": self.rerank_status,
            "filtered_hits": self.filtered_hits,
            "distance_threshold": self.distance_threshold,
            "distillation_before": self.distillation_before,
            "distillation_after": self.distillation_after,
            "parent_windows_expanded": self.parent_windows_expanded,
            "token_pack_included": self.token_pack_included,
            "token_pack_skipped": self.token_pack_skipped,
            "token_pack_truncated": self.token_pack_truncated,
            "final_sources": list(self.final_sources),
            "final_memories": list(self.final_memories),
            "cited_sources": list(self.cited_sources),
            "cited_memories": list(self.cited_memories),
            "invalid_citations": list(self.invalid_citations),
            "citation_confidence": dict(self.citation_confidence),
            "unverifiable_claims": list(self.unverifiable_claims),
            "answer_supported": self.answer_supported,
            "exact_match_promoted": self.exact_match_promoted,
            "multi_scale_used": self.multi_scale_used,
            "wiki_query": self.wiki_query,
            "wiki_candidates_total": self.wiki_candidates_total,
            "wiki_injected": self.wiki_injected,
            "wiki_cited": list(self.wiki_cited),
            "wiki_filtered": list(self.wiki_filtered),
            "answer_source_mode": self.answer_source_mode,
            "followup_rewrite": self.followup_rewrite,
            "query_plan": list(self.query_plan),
            "fusion_used": self.fusion_used,
            "ab_experiment_id": self.ab_experiment_id,
            "ab_variant": self.ab_variant,
            "prompt_version": self.prompt_version,
            # Multi-modal query-time vision aggregates (issue #462)
            "artifact_sources_retrieved": self.artifact_sources_retrieved,
            "vision_eligible": self.vision_eligible,
            "vision_selected": self.vision_selected,
            "vision_deduped": self.vision_deduped,
            "vision_capped": self.vision_capped,
            "vision_used": self.vision_used,
            "vision_proxy_only": self.vision_proxy_only,
            "vision_policy_blocked": self.vision_policy_blocked,
            "vision_asset_missing": self.vision_asset_missing,
            "vision_provider_unavailable": self.vision_provider_unavailable,
            "vision_empty_response": self.vision_empty_response,
            "vision_latency_ms": self.vision_latency_ms,
            "vision_payload_bytes": self.vision_payload_bytes,
            "finish_reason": self.finish_reason,
            "evidence": dict(self.evidence),
            "timings": dict(self.timings),
            "reference": dict(self.reference) if self.reference is not None else None,
        }

    @staticmethod
    def _text_hash(value: str) -> str:
        """SHA-1 truncated to 12 hex chars — enough to correlate logs to a
        specific query without persisting the query text itself.

        ``usedforsecurity=False``: this is a correlation id for log
        correlation, never a security primitive, and it must keep working on
        FIPS-enabled interpreters where plain SHA-1 is unavailable.
        """
        digest = hashlib.sha1(value.encode("utf-8"), usedforsecurity=False)
        return digest.hexdigest()[:12]

    def to_log_dict(self) -> Dict[str, Any]:
        """Return a redaction-safe dict for the LOG path.

        An allowlist projection of :meth:`to_dict`: fields listed in
        ``_LOG_SAFE_FIELDS`` flow verbatim; each user-derived field listed in
        ``_REDACTED_FIELDS`` is emitted as an explicit non-reversible summary
        (length+hash for strings, counts for lists) assigned per field below;
        and any field neither set names is EXCLUDED from the log form by
        default, so a future text-bearing field cannot reintroduce the
        #287/#710 leak. The emitted key set and every redacted value's shape
        are asserted by tests/test_no_query_text_in_default_logs.py, so a
        deleted summary or a verbatim emission fails there. The full values
        remain available via :meth:`to_dict`, which is reserved for the
        in-response trace behind the ``rag_trace_in_response`` setting.
        """
        data = self.to_dict()
        loggable: Dict[str, Any] = {
            key: value for key, value in data.items() if key in _LOG_SAFE_FIELDS
        }
        query = self.original_query or ""
        loggable["original_query"] = f"<redacted len={len(query)} hash={self._text_hash(query)}>"
        # List-shaped user text -> count-only summaries.
        loggable["transformed_queries"] = f"<redacted count={len(self.transformed_queries)}>"
        loggable["variants_dropped"] = f"<redacted count={len(self.variants_dropped)}>"
        loggable["query_plan"] = f"<redacted count={len(self.query_plan)}>"
        loggable["unverifiable_claims"] = f"<redacted count={len(self.unverifiable_claims)}>"
        # String-shaped user text -> length+hash when present, empty/None kept.
        for attr in ("wiki_query", "followup_rewrite"):
            value = getattr(self, attr)
            if value:
                loggable[attr] = f"<redacted len={len(value)} hash={self._text_hash(value)}>"
            else:
                loggable[attr] = value
        # Evidence ledger -> per-stage counts; reference -> status + count.
        stages = self.evidence.get("stages") or {}
        counts = ",".join(f"{name}:{len(rows)}" for name, rows in stages.items())
        loggable["evidence"] = f"<redacted stage_counts={counts}>"
        if self.reference is None:
            loggable["reference"] = None
        else:
            loggable["reference"] = (
                f"<redacted status={self.reference.get('status')} "
                f"candidates={len(self.reference.get('candidates') or [])}>"
            )
        return loggable

    def log(self) -> None:
        """Emit the trace to the application logger.

        Uses INFO so that production deployments capture the structured
        signal without flipping debug logging globally. Reasoning text and
        every other user-derived text field are never persisted to the
        default log — only counts, identifiers, statuses and non-reversible
        length/hash summaries (see :meth:`to_log_dict`).
        """
        try:
            logger.info("RAG trace: %s", self.to_log_dict())
        except Exception:  # pragma: no cover — defensive
            logger.warning("Failed to emit RAG trace")


__all__ = ["RAGTrace"]
