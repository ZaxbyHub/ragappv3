"""
Evaluation API routes for RAG pipeline metrics.

NOTE: the heuristic evaluation route computes deterministic heuristic metrics,
NOT metrics from any external library: ``faithfulness`` is a claim-level
support ratio (see ``eval_support``), the diagnostics under
``details.lexical_overlap`` are **lexical-overlap approximations** (bigram/
trigram overlap, keyword overlap, query/ground-truth word-set overlap), and
``answer_similarity`` is an optional embedding cosine. The canonical route is
``POST /eval/heuristic``
(issue #343 recorded this rename); ``POST /eval/ragas`` remains as a
deprecated alias for API stability. ``answer_similarity`` is a raw cosine on
``[-1, 1]`` — anti-correlated embeddings are valid and score negative. The
``ragas`` package is intentionally NOT a runtime dependency (it is absent
from all requirements files); the endpoints are gated solely on
``settings.eval_enabled``.
"""

import logging
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.api.deps import get_embedding_service, get_rag_engine, require_admin_role
from app.config import settings
from app.security import csrf_protect
from app.services.admission import (
    AdmissionClass,
    AdmissionRejected,
    bounded_embedding_deadline,
    get_admission_controller,
    mark_embedding_admission,
)
from app.services.embeddings import EmbeddingService
from app.services.rag_engine import RAGEngine

router = APIRouter()
logger = logging.getLogger(__name__)


class HeuristicEvaluationRequest(BaseModel):
    """Request model for the heuristic evaluation endpoint.

    The metrics computed here are deterministic heuristics, not values from any
    external evaluation library: ``faithfulness`` is a claim-level support
    ratio, ``answer_similarity`` is an embedding cosine, and the remaining
    metrics are lexical-overlap approximations.
    """

    query: str = Field(
        ...,
        min_length=1,
        max_length=4000,
        description="User query to evaluate",
    )
    answer: str = Field(
        ...,
        max_length=20000,
        description="Generated answer to evaluate",
    )
    contexts: List[Annotated[str, StringConstraints(max_length=20000)]] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Retrieved context chunks (issue #718: bounded per request)",
    )
    ground_truth: Optional[str] = Field(
        None,
        max_length=20000,
        description="Ground truth answer for comparison",
    )


class HeuristicMetrics(BaseModel):
    """Deterministic heuristic metrics (not library-computed).

    ``faithfulness`` is NOT an overlap score: it is the ratio of answer claims
    affirmatively supported by the deterministic claim-level verdict layer
    (see ``details.claim_verdicts`` / ``details.support_state``), and it reads
    0.0 for an unscored answer the same as for a fully unsupported one. Its
    denominator is ``details.claims_checked`` plus
    ``details.claims_unevaluated`` for the request work budget. Skipped sentences
    and claims with unresolvable citation labels are excluded, so faithfulness
    can be 1.0 while ``details.support_state`` is ``partial``.
    Consult the state and verdicts for the answer-level assessment. The
    ``answer_relevancy`` and ``context_*`` fields are lexical-overlap
    approximations (keyword/word-set overlap).
    ``answer_similarity`` is a raw embedding cosine on [-1, 1]: 1.0 = identical
    direction, 0.0 = orthogonal or zero-norm vector, -1.0 = anti-correlated — a
    negative value is a valid measurement of semantic disagreement, not an
    error.
    """

    faithfulness: float = Field(
        0.0,
        ge=0.0,
        le=1.0,
        description=(
            "Supported / (details.claims_checked + details.claims_unevaluated); "
            "excludes skipped sentences and unresolvable citations. "
            "See details.support_state for the answer-level assessment. "
            "This is a deterministic lexical heuristic, not an entailment judge, "
            "and it can overstate support (for example for range endpoints or "
            "plan qualifiers)."
        ),
    )
    answer_relevancy: float = Field(
        0.0, ge=0.0, le=1.0, description="Answer relevant to query"
    )
    context_precision: float = Field(
        0.0, ge=0.0, le=1.0, description="Retrieval precision"
    )
    context_recall: float = Field(0.0, ge=0.0, le=1.0, description="Retrieval recall")
    context_relevancy: float = Field(
        0.0, ge=0.0, le=1.0, description="Context relevance to query"
    )
    answer_similarity: Optional[float] = Field(
        None,
        ge=-1.0,
        le=1.0,
        description="Embedding cosine to ground truth on [-1, 1]; negative means anti-correlated",
    )


class HeuristicEvaluationResponse(BaseModel):
    """Response model for the heuristic evaluation endpoint.

    Note: ``metrics`` are deterministic heuristics, not library-computed
    reference metrics. ``faithfulness`` is a claim-level support ratio,
    ``answer_similarity`` is an embedding cosine, and the other metrics are
    lexical-overlap approximations.
    """

    metrics: HeuristicMetrics
    evaluation_time_ms: int
    details: Dict[str, Any] = Field(default_factory=dict)


def _calculate_faithfulness(answer: str, contexts: List[str]) -> float:
    """
    Calculate faithfulness score (answer grounded in context).

    Simple heuristic: check what proportion of answer sentences
    have n-gram overlap with context.
    """
    import re

    if not answer or not contexts:
        return 0.0

    # Combine all contexts
    combined_context = " ".join(contexts).lower()

    # Split answer into sentences
    sentences = re.split(r"(?<=[.!?])\s+", answer)
    if not sentences:
        return 0.0

    supported_count = 0
    for sentence in sentences:
        sentence = sentence.strip().lower()
        if len(sentence) < 5:  # Skip very short sentences
            continue

        # Extract key phrases (2-3 word n-grams)
        words = sentence.split()
        if len(words) < 2:
            continue

        # Check for n-gram overlap
        found_overlap = False
        for i in range(len(words) - 1):
            bigram = f"{words[i]} {words[i + 1]}"
            if bigram in combined_context:
                found_overlap = True
                break

            if i < len(words) - 2:
                trigram = f"{words[i]} {words[i + 1]} {words[i + 2]}"
                if trigram in combined_context:
                    found_overlap = True
                    break

        if found_overlap:
            supported_count += 1

    total_sentences = len([s for s in sentences if len(s.strip()) >= 5])
    return supported_count / total_sentences if total_sentences > 0 else 0.0


def _calculate_answer_relevancy(query: str, answer: str) -> float:
    """
    Calculate answer relevancy score.

    Simple heuristic: check keyword overlap between query and answer.
    """
    if not query or not answer:
        return 0.0

    query_words = set(query.lower().split())
    answer_words = set(answer.lower().split())

    # Remove common stop words
    stop_words = {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "must",
        "shall",
        "can",
        "need",
        "dare",
        "ought",
        "used",
        "to",
        "of",
        "in",
        "for",
        "on",
        "with",
        "at",
        "by",
        "from",
        "as",
        "into",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "between",
        "under",
        "and",
        "but",
        "or",
        "yet",
        "so",
        "if",
        "because",
        "although",
        "though",
        "while",
        "where",
        "when",
        "that",
        "which",
        "who",
        "whom",
        "whose",
        "what",
        "this",
        "these",
        "those",
        "i",
        "you",
        "he",
        "she",
        "it",
        "we",
        "they",
        "me",
        "him",
        "her",
        "us",
        "them",
        "my",
        "your",
        "his",
        "her",
        "its",
        "our",
        "their",
        "mine",
        "yours",
        "hers",
        "ours",
        "theirs",
        "myself",
        "yourself",
        "himself",
        "herself",
        "itself",
        "ourselves",
        "yourselves",
        "themselves",
    }

    query_words = query_words - stop_words
    answer_words = answer_words - stop_words

    if not query_words:
        return 1.0  # Query has no meaningful words

    overlap = query_words & answer_words
    return len(overlap) / len(query_words)


def _calculate_context_precision(contexts: List[str], query: str) -> float:
    """
    Calculate context precision score.

    Measures how many retrieved chunks are actually relevant to the query.
    """
    if not contexts or not query:
        return 0.0

    query_words = set(query.lower().split()) - {
        "the",
        "a",
        "an",
        "is",
        "are",
        "in",
        "of",
        "and",
        "to",
    }

    if not query_words:
        return 1.0

    relevant_count = 0
    for context in contexts:
        context_words = set(context.lower().split())
        overlap = query_words & context_words
        # Consider context relevant if it shares at least 20% of query terms
        if len(overlap) >= max(1, len(query_words) * 0.2):
            relevant_count += 1

    return relevant_count / len(contexts)


def _calculate_context_recall(
    contexts: List[str], ground_truth: Optional[str]
) -> float:
    """
    Calculate context recall score.

    Measures how much of the ground truth is covered by the retrieved contexts.
    """
    if not contexts or not ground_truth:
        return 1.0  # No ground truth to compare, assume perfect

    combined_context = " ".join(contexts).lower()
    ground_truth_words = set(ground_truth.lower().split())

    # Remove stop words
    stop_words = {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "in",
        "of",
        "and",
        "to",
        "for",
        "on",
        "with",
        "at",
        "by",
    }
    ground_truth_words = ground_truth_words - stop_words

    if not ground_truth_words:
        return 1.0

    found_in_context = sum(1 for word in ground_truth_words if word in combined_context)
    return found_in_context / len(ground_truth_words)


def _calculate_context_relevancy(contexts: List[str], query: str) -> float:
    """
    Calculate average context relevancy to query.

    Measures semantic relevance of each context chunk to the query.
    """
    if not contexts or not query:
        return 0.0

    query_words = set(query.lower().split())
    stop_words = {
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "in",
        "of",
        "and",
        "to",
        "for",
        "on",
        "with",
        "at",
        "by",
    }
    query_words = query_words - stop_words

    if not query_words:
        return 1.0

    total_relevancy = 0.0
    for context in contexts:
        context_words = set(context.lower().split())
        overlap = query_words & context_words
        relevancy = len(overlap) / len(query_words) if query_words else 0.0
        total_relevancy += min(1.0, relevancy * 2)  # Scale up but cap at 1.0

    return total_relevancy / len(contexts)


async def _calculate_answer_similarity(
    answer: str, ground_truth: Optional[str], embedding_service: EmbeddingService
) -> Optional[float]:
    """
    Calculate semantic similarity between answer and ground truth.

    Uses embeddings to compare semantic meaning.
    """
    if not ground_truth or not answer:
        return None

    try:
        async with get_admission_controller().admit(
            AdmissionClass.EMBEDDING,
            deadline=bounded_embedding_deadline(
                settings.admission_deadline_seconds
            ),
        ) as lease:
            with mark_embedding_admission(lease):
                answer_embedding = await embedding_service.embed_single(answer)
                truth_embedding = await embedding_service.embed_single(ground_truth)

        # Calculate cosine similarity
        import math

        dot_product = sum(a * b for a, b in zip(answer_embedding, truth_embedding))
        norm1 = math.sqrt(sum(a * a for a in answer_embedding))
        norm2 = math.sqrt(sum(b * b for b in truth_embedding))

        if norm1 == 0 or norm2 == 0:
            return 0.0

        # Issue #718: clamp to [-1, 1] — IEEE-754 rounding makes identical
        # vectors compute e.g. 1.0000000000000002, above
        # HeuristicMetrics.answer_similarity's le=1.0 bound, which turned a
        # near-perfect score into an HTTP 500.
        similarity = dot_product / (norm1 * norm2)
        return max(-1.0, min(1.0, similarity))
    except (AdmissionRejected, TimeoutError) as e:
        logger.warning("Embedding admission unavailable for evaluation: %s", e)
        return None
    except Exception as e:
        logger.warning("Failed to calculate answer similarity: %s", e)
        return None


@router.post(
    "/eval/ragas",
    response_model=HeuristicEvaluationResponse,
    deprecated=True,
    description="Deprecated alias of /eval/heuristic (kept for API stability; see issue #343).",
)
@router.post(
    "/eval/heuristic",
    response_model=HeuristicEvaluationResponse,
    description=(
        "Lexical-overlap diagnostics and deterministic claim-level verification; "
        "faithfulness is the claim-support ratio, not an independent judge."
    ),
)
async def heuristic_evaluation(
    request: HeuristicEvaluationRequest,
    embedding_service: EmbeddingService = Depends(get_embedding_service),
    user: dict = Depends(require_admin_role),
    _csrf_token: str = Depends(csrf_protect),
):
    """
    Evaluate RAG output with lexical-overlap metrics and claim-level checks.

    NOTE: these are **hand-rolled deterministic heuristics** (lexical-overlap
    diagnostics, a claim-level support ratio and an optional embedding
    cosine), NOT metrics computed by any external evaluation library (none is
    a dependency). Faithfulness is the ratio of claims supported by
    deterministic lexical relation checks; it is not an independent
    claim-level judge or entailment model. The original overlap diagnostics
    remain labeled in ``details.lexical_overlap``.
    The canonical route is ``/eval/heuristic``; ``/eval/ragas`` is a deprecated
    alias returning identical results.

    Calculates (lexical-overlap approximations, except faithfulness and
    answer similarity, which are noted below):
    - Faithfulness (a claim-level support ratio, NOT an overlap score):
      supported / (claims checked + claims left unevaluated by the
      work budget); skipped sentences and unresolvable citations are excluded
      (see support_state)
    - Answer Relevancy: keyword overlap between query and answer
    - Context Precision: query/contexts word-set overlap
    - Context Recall: ground-truth/contexts word-set overlap
    - Context Relevancy: average query/contexts word-set overlap
    - Answer Similarity: embedding cosine to ground truth on [-1, 1]
      (if provided; negative = anti-correlated, which is valid)

    Args:
        request: HeuristicEvaluationRequest containing query, answer, contexts

    Returns:
        HeuristicEvaluationResponse with computed metrics and evaluation details

    Raises:
        HTTPException: 400 if request validation fails, 500 on evaluation error
    """
    from app.config import settings

    if not settings.eval_enabled:
        raise HTTPException(
            status_code=501,
            detail="Evaluation endpoint is disabled. Set EVAL_ENABLED=true to enable.",
        )

    # NOTE: no external evaluation library is imported here. The route
    # previously gated on an ``import ragas`` install-presence check, but the
    # library was never called and is absent from all requirements files.
    # The metrics here are deterministic heuristics (a claim-support ratio,
    # lexical-overlap diagnostics, an embedding cosine); the gate is solely
    # ``eval_enabled`` (see module docstring).

    import time

    start_time = time.time()

    try:
        # Preserve the historical overlap computation as an honest diagnostic
        # and keep its exception path inside this route's sanitization boundary.
        lexical_faithfulness = _calculate_faithfulness(request.answer, request.contexts)
        from app.services.eval_support import score_support_with_budget

        (
            claim_verdicts,
            claims_checked,
            support_state,
            skipped_sentences,
            _work_budget_exhausted,
        ) = score_support_with_budget(request.answer, request.contexts)
        supported_count = sum(
            verdict.verdict == "supported" for verdict in claim_verdicts
        )
        claims_unevaluated = sum(
            verdict.verdict == "unevaluated" for verdict in claim_verdicts
        )
        faithfulness_denominator = claims_checked + claims_unevaluated
        faithfulness = (
            supported_count / faithfulness_denominator
            if faithfulness_denominator
            else 0.0
        )
        if claims_checked == 0 and claims_unevaluated:
            support_state = "partial"
        answer_relevancy = _calculate_answer_relevancy(request.query, request.answer)
        context_precision = _calculate_context_precision(
            request.contexts, request.query
        )
        context_recall = _calculate_context_recall(
            request.contexts, request.ground_truth
        )
        context_relevancy = _calculate_context_relevancy(
            request.contexts, request.query
        )
        answer_similarity = await _calculate_answer_similarity(
            request.answer, request.ground_truth, embedding_service
        )

        evaluation_time_ms = int((time.time() - start_time) * 1000)

        metrics = HeuristicMetrics(
            faithfulness=faithfulness,
            answer_relevancy=answer_relevancy,
            context_precision=context_precision,
            context_recall=context_recall,
            context_relevancy=context_relevancy,
            answer_similarity=answer_similarity,
        )

        details = {
            "query_length": len(request.query),
            "answer_length": len(request.answer),
            "context_count": len(request.contexts),
            "ground_truth_provided": request.ground_truth is not None,
            # Labels the ``lexical_overlap`` diagnostics below (and the
            # relevancy/context_* metrics), NOT the whole response:
            # ``metrics.faithfulness`` is a claim-level support ratio and
            # ``answer_similarity`` is an embedding cosine.
            "metric_kind": "lexical-overlap",
            "lexical_overlap": {
                "faithfulness": lexical_faithfulness,
                "answer_relevancy": answer_relevancy,
                "context_precision": context_precision,
                "context_recall": context_recall,
                "context_relevancy": context_relevancy,
            },
            "claim_verdicts": [verdict.as_dict() for verdict in claim_verdicts],
            "claims_checked": claims_checked,
            "claims_unevaluated": claims_unevaluated,
            "support_state": support_state,
            # N-02: non-refusal sentences below the checkability threshold are
            # reported instead of silently leaving the denominator; a non-empty
            # list is why support_state reads "partial" with all verdicts
            # "supported".
            "skipped_sentences": skipped_sentences,
            "skipped_count": len(skipped_sentences),
            "work_budget_exhausted": claims_unevaluated > 0,
        }

        logger.info(
            "Heuristic evaluation completed: faithfulness=%.3f, relevancy=%.3f, precision=%.3f, "
            "recall=%.3f, time_ms=%d",
            faithfulness,
            answer_relevancy,
            context_precision,
            context_recall,
            evaluation_time_ms,
        )

        return HeuristicEvaluationResponse(
            metrics=metrics, evaluation_time_ms=evaluation_time_ms, details=details
        )

    except Exception:
        logger.exception("Heuristic evaluation failed")
        raise HTTPException(status_code=500, detail="Internal server error")


# ---------------------------------------------------------------------------
# Live retrieval benchmark endpoint (FR-001)
# ---------------------------------------------------------------------------


class LiveBenchmarkItem(BaseModel):
    """A single benchmark query with ground-truth relevant document identifiers.

    Mirrors ``eval_adapter.BenchmarkItem``.
    """

    id: str = Field(..., min_length=1, description="Stable benchmark item id")
    query: str = Field(..., min_length=1, description="Natural-language query")
    relevant_ids: List[str] = Field(
        default_factory=list,
        description="Ground-truth file_ids relevant to the query",
    )


class LiveEvalRequest(BaseModel):
    """Request model for live retrieval benchmark endpoint.

    Benchmark item ids must be unique: the adapter associates retrieved
    rankings by id, so a duplicate id would silently score one item against
    another's ranking (issue #237, EVAL-002).
    """

    benchmark: List[LiveBenchmarkItem] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Benchmark set: queries with ground-truth relevant_ids (issue #718: bounded per request)",
    )
    vault_id: Optional[int] = Field(
        None, description="Vault scope for all queries (optional)"
    )
    top_k: Optional[int] = Field(
        None,
        ge=1,
        le=200,
        description="Override recall@k / nDCG@k k value (issue #718: ceiling)",
    )
    baseline_run_id: Optional[str] = Field(
        None,
        description=(
            "Issue #1343: a stored run to compare against; each relevant id it "
            "retrieved and this run did not is attributed to the first "
            "evidence-ledger stage where the two runs diverge"
        ),
    )

    @model_validator(mode="after")
    def _reject_duplicate_benchmark_ids(self) -> "LiveEvalRequest":
        seen: set = set()
        for item in self.benchmark:
            if item.id in seen:
                raise ValueError(
                    f"duplicate benchmark item id: {item.id!r} — benchmark ids must be unique"
                )
            seen.add(item.id)
        return self


class LiveEvalResponse(BaseModel):
    """Response model for live retrieval benchmark endpoint."""

    run_id: str = Field(description="Unique run identifier")
    timestamp: str = Field(description="ISO 8601 UTC run timestamp")
    release_id: str = Field(description="Git short commit hash or fallback")
    top_k: int = Field(description="Requested cutoff for recall and nDCG")
    metric_version: str = Field(description="Version of the file-ranking metrics")
    query_metrics: List[Dict[str, Any]] = Field(
        description=(
            "Per-query metrics including effective_top_k (scored rank slots), "
            "retrieved_ids, the evidence ledger and, with baseline_run_id, "
            "divergence"
        )
    )
    mrr_mean: Optional[float] = Field(None, description="Mean Reciprocal Rank")
    ndcg_mean: Optional[float] = Field(None, description="Mean nDCG@k")
    recall_mean: Optional[float] = Field(None, description="Mean recall@k")
    persisted: bool = Field(
        True, description="Issue #718: False when writing the run record failed"
    )


@router.post("/eval/live", response_model=LiveEvalResponse)
async def live_eval(
    request: LiveEvalRequest,
    rag_engine: RAGEngine = Depends(get_rag_engine),
    user: dict = Depends(require_admin_role),
    _csrf_token: str = Depends(csrf_protect),
):
    """Run a live retrieval benchmark against the RAG pipeline (FR-001).

    For each item in the supplied ``benchmark``, this endpoint:
    1. Calls ``RAGEngine.query_retrieve_only`` to obtain the ranked list of
       retrieved file_ids from the live vector store + reranker pipeline.
    2. Computes MRR, nDCG@k, and recall@k against the ground-truth ``relevant_ids``.
    3. Persists the run record (timestamp, release_id, per-query and aggregate
       metrics) as JSONL to ``data/eval-runs/runs.jsonl``, plus a per-run
       single-object report ``runs-<run_id>.json`` carrying the
       ``load_run_report`` envelope — the documented ``compare_runs`` input.

    This bridges the offline eval harness (which consumes pre-supplied JSONL
    contexts) with the live retrieval pipeline, enabling production retrieval
    quality measurement without curated benchmark files.

    **Access**: Admin-gated via ``require_admin_role``.
    **Feature flag**: Requires ``settings.eval_enabled=True`` (defaults to False).

    Args:
        request: LiveEvalRequest containing the benchmark set and optional overrides.

    Returns:
        LiveEvalResponse with run metadata and computed metrics.

    With ``baseline_run_id``, each per-query record also carries
    ``divergence``: for every relevant id the baseline run retrieved and this
    run did not, ``{"file_id", "stage"}`` with the first evidence-ledger stage
    where the two runs diverge (``stage`` is null when the ledgers agree).
    ``divergence`` is null for an item missing from the baseline run or
    without a ledger on either side.

    Raises:
        HTTPException: 501 if eval is disabled, 400 for a malformed or
        unreadable baseline run, 404 for an unknown one, 500 on internal
        failure.
    """
    from app.config import settings
    from app.services.eval_adapter import (
        BaselineScopeMismatch,
        BenchmarkItem,
        InvalidRunId,
        LiveEvalAdapter,
        attribute_regressions,
        load_run_query_metrics,
    )

    if not settings.eval_enabled:
        raise HTTPException(
            status_code=501,
            detail=(
                "Live evaluation endpoint is disabled. "
                "Set EVAL_ENABLED=true to enable."
            ),
        )

    baseline: Optional[Dict[str, Dict[str, Any]]] = None
    if request.baseline_run_id is not None:
        try:
            baseline = load_run_query_metrics(
                request.baseline_run_id, vault_id=request.vault_id
            )
        except InvalidRunId:
            raise HTTPException(status_code=400, detail="Invalid baseline_run_id")
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Baseline run not found")
        except BaselineScopeMismatch:
            raise HTTPException(
                status_code=400, detail="Baseline run used a different vault_id"
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Baseline run report is unreadable")

    try:
        # Build the adapter
        adapter = LiveEvalAdapter(top_k=request.top_k or 5)

        # Convert request model to adapter types
        benchmark_items = [
            BenchmarkItem(id=item.id, query=item.query, relevant_ids=item.relevant_ids)
            for item in request.benchmark
        ]

        # Run live evaluation
        result = await adapter.run_live(
            benchmark=benchmark_items,
            rag_engine=rag_engine,
            vault_id=request.vault_id,
            top_k=request.top_k,
        )

        logger.info(
            "Live eval run %s completed: MRR=%.3f, nDCG=%.3f, recall=%.3f",
            result.run_id,
            result.mrr_mean or 0.0,
            result.ndcg_mean or 0.0,
            result.recall_mean or 0.0,
        )

        persisted = adapter.last_persist_report is not None
        if not persisted:
            logger.warning(
                "Live eval run %s completed but the run record was NOT persisted",
                result.run_id,
            )
        query_metrics = [dict(qm.__dict__) for qm in result.query_metrics]
        if baseline is not None:
            divergence = attribute_regressions(benchmark_items, baseline, result)
            for record in query_metrics:
                if record["query_id"] in divergence:
                    record["divergence"] = divergence[record["query_id"]]
        return LiveEvalResponse(
            run_id=result.run_id,
            timestamp=result.timestamp,
            release_id=result.release_id,
            top_k=result.top_k,
            metric_version=result.metric_version,
            query_metrics=query_metrics,
            mrr_mean=result.mrr_mean,
            ndcg_mean=result.ndcg_mean,
            recall_mean=result.recall_mean,
            persisted=persisted,
        )

    except Exception:
        logger.exception("Live eval failed")
        raise HTTPException(status_code=500, detail="Internal server error")
