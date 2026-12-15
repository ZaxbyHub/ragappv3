"""Live-pipeline evaluation adapter (FR-001).

Provides a bridge between the offline eval harness (MRR/nDCG/recall) and the
live RAG retrieval pipeline, enabling benchmark-driven retrieval quality
measurement without requiring pre-supplied curated JSONL contexts.

Architecture
------------
``score_run(benchmark, retrieved_per_query)`` is the core pure function:
  - Takes a benchmark (list of {query, relevant_ids}) and pre-computed
    retrieved-rankings per query.
  - Delegates all metric math to ``eval_metrics`` (MRR/nDCG/recall).
  - Is pure w.r.t. metric computation — no RAG-stack dependencies.
  - Metadata envelope (release_id/timestamp/uuid) is injected when provided;
    unit tests should pass a fixed ``release_id`` to keep results deterministic.

``run_live(benchmark, rag_engine)`` orchestrates the live retrieval loop:
  - For each query, calls ``RAGEngine.query_retrieve_only()`` to obtain the
    ordered list of retrieved file_ids.
  - Collects results and calls ``score_run`` for metric computation.
  - Persists the run record (timestamp, release_id, per-query metrics,
    aggregate metrics) as JSONL to ``data/eval-runs/``.

Progress-Event Contract (shared with task 4.5 SSE stage events)
--------------------------------------------------------------
Pipeline stages: Searching | Reading | Drafting

``ProgressEvent`` shape::
{
    "stage": str,          # "Searching" | "Reading" | "Drafting"
    "query_id": str,       # Benchmark item id
    "timestamp": str,      # ISO 8601 UTC
}

Shared pipeline-stage vocabulary. The eval adapter emits Searching + Reading
only; Drafting is emitted by the chat answer-generation path (task 4.5).
Kept here as the canonical contract so task 4.5 can import without creating
a cross-domain dependency on the eval adapter.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence

from app.config import settings

# Metric primitives — imported at top level so the pure eval functions are
# available before any service class is instantiated.
from app.services.eval_compare import environment_fingerprint, load_run_report
from app.services.eval_metrics import FILE_RANK_METRIC_VERSION
from app.services.eval_metrics import mean_reciprocal_rank as _mrr
from app.services.eval_metrics import ndcg_at_k as _ndcg
from app.services.eval_metrics import recall_at_k as _recall
from app.services.evidence_trace import EvidenceLedger, bind_ledger, first_divergence

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Progress-event vocabulary (shared with task 4.5)
# ---------------------------------------------------------------------------

STAGE_SEARCHING = "Searching"
STAGE_READING = "Reading"
STAGE_DRAFTING = "Drafting"

#: Canonical pipeline stages used by both the eval adapter and task 4.5 SSE.
#: The eval adapter emits only Searching and Reading (eval skips LLM drafting).
#: Drafting is emitted by the chat answer-generation path (task 4.5).
ALL_STAGES = (STAGE_SEARCHING, STAGE_READING, STAGE_DRAFTING)


@dataclass(frozen=True)
class ProgressEvent:
    """Immutable progress event emitted during live eval runs.

    Attributes:
        stage: Pipeline stage (Searching | Reading | Drafting).
        query_id: Benchmark item id this event pertains to.
        timestamp: ISO 8601 UTC timestamp when the event was emitted.
    """

    stage: str
    query_id: str
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> Dict[str, str]:
        return {"stage": self.stage, "query_id": self.query_id, "timestamp": self.timestamp}


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class BenchmarkItem:
    """A single benchmark query with ground-truth relevant document identifiers.

    Attributes:
        id: Stable identifier for this benchmark item.
        query: Natural-language query string.
        relevant_ids: Set of ground-truth file_ids (or doc identifiers) relevant
            to the query. Used for MRR/nDCG/recall computation.
    """

    id: str
    query: str
    relevant_ids: Sequence[str] = field(default_factory=list)


@dataclass
class RetrievedRanking:
    """The ordered list of file_ids retrieved for a query.

    Attributes:
        query_id: Benchmark item id this ranking pertains to.
        retrieved_ids: Ordered list of file_ids (rank 1 = most relevant).
    """

    query_id: str
    retrieved_ids: List[str] = field(default_factory=list)
    artifact_ids: List[str] = field(default_factory=list)
    status: str = "ok"  # "ok" | "partial" | "unavailable"
    file_rank_slots: tuple[str | None, ...] | None = None
    # Issue #1343: serialized per-query evidence ledger (None = none recorded).
    evidence: Optional[Dict[str, Any]] = None


@dataclass
class RetrievalOutcome:
    """Rich retrieval-only result with explicit status + artifact ids (issue #462).

    Distinguishes "retrieved nothing relevant" (ok, empty) from a retrieval
    outage (unavailable) or a partial failure (partial), so eval never conflates
    an outage with empty recall.
    """

    status: str = "ok"  # "ok" | "partial" | "unavailable"
    retrieved_ids: List[str] = field(default_factory=list)
    artifact_ids: List[str] = field(default_factory=list)
    # Preserve chunk positions, including chunks without a file ID. The
    # filtered IDs above remain available to legacy retrieval consumers.
    file_rank_slots: tuple[str | None, ...] | None = None


@dataclass
class QueryMetrics:
    """Per-query metric breakdown."""

    query_id: str
    recall_at_k: Optional[float] = None
    mrr: Optional[float] = None
    ndcg_at_k: Optional[float] = None
    # Issue #462 — surfaced artifact ids + explicit retrieval status (observation).
    artifact_ids: List[str] = field(default_factory=list)
    status: str = "ok"  # "ok" | "partial" | "unavailable"
    effective_top_k: int | None = None
    # Issue #1343: the retrieved file ids (top_k) and the serialized evidence
    # ledger, so a later run can attribute a regression against this one.
    retrieved_ids: List[str] = field(default_factory=list)
    evidence: Optional[Dict[str, Any]] = None


# Issue #718: module-level persistence lock — one lock per adapter instance
# (adapters are created per request) serialized nothing across requests.
_PERSIST_LOCK = asyncio.Lock()


@dataclass
class RunResult:
    """Result of a complete eval run.

    Attributes:
        run_id: Unique identifier for this run.
        timestamp: ISO 8601 UTC when the run started.
        release_id: Git short hash of the running commit, or a fallback string.
        top_k: Requested cutoff for recall and nDCG.
        query_metrics: Per-query metric records.
        mrr_mean: Mean Reciprocal Rank across all queries.
        ndcg_mean: Mean nDCG@k across all queries.
        recall_mean: Mean recall@k across all queries.
        progress_events: Optional list of progress events emitted during the run.
    """

    run_id: str
    timestamp: str
    release_id: Optional[str]
    top_k: int
    query_metrics: List[QueryMetrics] = field(default_factory=list)
    mrr_mean: Optional[float] = None
    ndcg_mean: Optional[float] = None
    recall_mean: Optional[float] = None
    progress_events: List[ProgressEvent] = field(default_factory=list)
    metric_version: str = FILE_RANK_METRIC_VERSION
    # Issue #1343: the vault the live run retrieved from (None = all vaults);
    # a baseline comparison is only meaningful within the same scope.
    vault_id: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "vault_id": self.vault_id,
            "timestamp": self.timestamp,
            "release_id": self.release_id,
            "top_k": self.top_k,
            "metric_version": self.metric_version,
            "query_metrics": [qm.__dict__ for qm in self.query_metrics],
            "mrr_mean": self.mrr_mean,
            "ndcg_mean": self.ndcg_mean,
            "recall_mean": self.recall_mean,
            "progress_events": [e.to_dict() for e in self.progress_events],
        }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

#: Sub-directory under data_dir where run records are appended.
_EVAL_RUNS_SUBDIR = "eval-runs"


def _get_runs_dir() -> Path:
    """Return the eval-runs directory, creating it if necessary."""
    runs_dir = settings.data_dir / _EVAL_RUNS_SUBDIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    return runs_dir


def _get_release_id() -> Optional[str]:
    """Return the git short commit hash, or an env-var override, or ``None``.

    Returns ``None`` when no real release id can be determined (git failed AND
    no env override) rather than a synthetic ``"unknown"`` marker. Callers that
    cache the result (``quality_reports._config_ref``, issue #800 AC4) must treat
    ``None`` as "retry next call" so a transient git failure is never cached for
    the life of the process — that was the defect AC4 was written to close.
    Containerized deployments pass the id via ``APP_RELEASE_ID``/``APP_VERSION``.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=settings.data_dir.parent,  # repo root
        )
        # A successful git with non-empty output is the release id. An empty
        # output (checked-out detached/short form produced nothing) is NOT a
        # hit — fall through to the env overrides rather than shadowing them.
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception as exc:
        logger.warning("Failed to get git commit hash: %s", exc)
    # Env-var fallback for containerized deployments (stable config — safe to cache).
    for env_key in ("APP_RELEASE_ID", "APP_VERSION"):
        val = os.environ.get(env_key)
        if val:
            return val
    # No real release id available: signal failure so the caller retries rather
    # than caching a synthetic marker.
    return None


# ---------------------------------------------------------------------------
# LiveEvalAdapter
# ---------------------------------------------------------------------------


class RAGEngineRetrieveOnly(Protocol):
    """Protocol describing the retrieval-only query interface required by run_live.

    callers can pass a real RAGEngine instance (which implements the method)
    or a mock in tests.
    """

    async def query_retrieve_only(
        self, query: str, vault_id: Optional[int] = None, top_k: Optional[int] = None
    ) -> List[str]:
        """Return ordered list of retrieved file_ids for a query.

        Args:
            query: Natural-language query.
            vault_id: Optional vault scope.
            top_k: Maximum number of results to return (defaults to engine setting).

        Returns:
            Ordered list of file_ids (rank 1 = most relevant).
        """
        ...

    async def retrieve_eval_results(
        self, query: str, vault_id: Optional[int] = None, top_k: Optional[int] = None
    ) -> RetrievalOutcome:
        """Return rich retrieval outcome (status + ranked file_ids + artifact_ids).

        Preferred over ``query_retrieve_only`` for eval so retrieval outages are
        represented as ``partial``/``unavailable`` rather than an empty list.
        """
        ...


class LiveEvalAdapter:
    """Adapter that runs retrieval-quality benchmarks against the live RAG pipeline.

    This service is the bridge between the offline eval harness and the live
    retrieval pipeline. It supports two modes:

    1. ``score_run`` — Pure evaluation with injected rankings. Fully testable
       without any live services (embeddings, vector store, LLM).

    2. ``run_live`` — Orchestrates live retrieval via ``RAGEngine.query_retrieve_only``
       then delegates to ``score_run`` for metric computation and persistence.

    Usage::

        adapter = LiveEvalAdapter(top_k=5)

        # Mode 1: unit-testable with injected rankings
        result = adapter.score_run(benchmark, retrieved_rankings)

        # Mode 2: live retrieval + persistence
        result = await adapter.run_live(benchmark, rag_engine)

    Attributes:
        top_k: Default k for recall@k and nDCG@k. Can be overridden per-call.
    """

    def __init__(self, top_k: int = 5) -> None:
        self.top_k = top_k
        # Issue #718: share the MODULE-level lock; a per-instance lock
        # (one adapter per request) never serialized cross-request writes.
        self.last_persist_report: Optional[Path] = None
        self._persist_lock = _PERSIST_LOCK

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def score_run(
        self,
        benchmark: Sequence[BenchmarkItem],
        retrieved_per_query: Sequence[RetrievedRanking],
        progress_events: Optional[List[ProgressEvent]] = None,
        top_k_override: Optional[int] = None,
        release_id: Optional[str] = None,
    ) -> RunResult:
        """Compute retrieval metrics for a benchmark given injected retrieved rankings.

        Pure w.r.t. metric computation (no RAG-stack deps). Metadata envelope
        (release_id/timestamp/uuid) is injected when provided; unit tests should
        pass a fixed ``release_id`` to keep results fully deterministic.

        Args:
            benchmark: Sequence of ``BenchmarkItem`` with ground-truth relevant_ids.
            retrieved_per_query: Per-query retrieved-id rankings in the same order
                as ``benchmark`` (or at least covering all benchmark ids).
            progress_events: Optional progress events to carry through to the result.
            top_k_override: If set, use this k for nDCG@/recall@ computation and
                record it as the result's top_k instead of self.top_k.
            release_id: Optional git commit hash or build identifier. When None,
                falls back to ``_get_release_id()`` (subprocess call).

        Returns:
            ``RunResult`` with per-query metrics and aggregate means.
        """
        requested_top_k = top_k_override if top_k_override is not None else self.top_k

        # EVAL-002 (issue #237): association below is keyed by id, so duplicate
        # ids must fail loudly here — silently keeping the last entry mis-scores
        # every other item sharing the id.
        seen_benchmark_ids: set = set()
        for item in benchmark:
            if item.id in seen_benchmark_ids:
                raise ValueError(
                    f"duplicate benchmark item id: {item.id!r} — benchmark ids must be unique"
                )
            seen_benchmark_ids.add(item.id)
        seen_query_ids: set = set()
        for ranking in retrieved_per_query:
            if ranking.query_id in seen_query_ids:
                raise ValueError(
                    f"duplicate query_id in retrieved rankings: {ranking.query_id!r} — "
                    "ranking ids must be unique"
                )
            seen_query_ids.add(ranking.query_id)

        retrieved_map: Dict[str, RetrievedRanking] = {
            r.query_id: r for r in retrieved_per_query
        }

        query_metrics: List[QueryMetrics] = []
        mrr_vals: List[float] = []
        ndcg_vals: List[float] = []
        recall_vals: List[float] = []

        for item in benchmark:
            ranking = retrieved_map.get(item.id)
            slots: Sequence[str | None] = ranking.retrieved_ids if ranking else []
            if ranking and ranking.file_rank_slots is not None:
                slots = ranking.file_rank_slots

            mrr = _mrr(slots, item.relevant_ids)
            # Keep the requested cutoff for ideal DCG. A short result list
            # has missing gains; lowering the ideal would hide that loss.
            ndcg = _ndcg(slots, item.relevant_ids, requested_top_k)
            recall = _recall(slots, item.relevant_ids, requested_top_k)

            # Only record a metric when we have ground-truth AND retrieval was not
            # a total outage. Plan F: "denominators exclude `unavailable`" so an
            # outage is recorded as a status, not folded into the means as a 0.0
            # that would conflate outage with genuine zero recall.
            has_expected = bool(item.relevant_ids)
            # A missing ranking is recorded as an outage (status="unavailable"), so
            # it must be treated as one here too — otherwise `None != "unavailable"`
            # evaluates True and a 0.0 (no-retrieval) query is folded into the means,
            # conflating outage with genuine zero recall (Plan F).
            not_outage = (ranking.status if ranking else "unavailable") != "unavailable"
            query_metrics.append(
                QueryMetrics(
                    query_id=item.id,
                    mrr=mrr if has_expected else None,
                    ndcg_at_k=ndcg if has_expected else None,
                    recall_at_k=recall if has_expected else None,
                    artifact_ids=list(ranking.artifact_ids) if ranking else [],
                    status=ranking.status if ranking else "unavailable",
                    effective_top_k=min(len(slots), requested_top_k) if not_outage else None,
                    retrieved_ids=list(ranking.retrieved_ids[:requested_top_k]) if ranking else [],
                    evidence=ranking.evidence if ranking else None,
                )
            )

            if has_expected and not_outage:
                mrr_vals.append(mrr)
                ndcg_vals.append(ndcg)
                recall_vals.append(recall)

        # Aggregate means
        mrr_mean = sum(mrr_vals) / len(mrr_vals) if mrr_vals else None
        ndcg_mean = sum(ndcg_vals) / len(ndcg_vals) if ndcg_vals else None
        recall_mean = sum(recall_vals) / len(recall_vals) if recall_vals else None

        timestamp = datetime.now(timezone.utc).isoformat()
        run_id = str(uuid.uuid4())[:8]

        return RunResult(
            run_id=run_id,
            timestamp=timestamp,
            release_id=release_id if release_id is not None else _get_release_id(),
            top_k=requested_top_k,
            query_metrics=query_metrics,
            mrr_mean=mrr_mean,
            ndcg_mean=ndcg_mean,
            recall_mean=recall_mean,
            progress_events=progress_events or [],
        )

    async def run_live(
        self,
        benchmark: Sequence[BenchmarkItem],
        rag_engine: RAGEngineRetrieveOnly,
        vault_id: Optional[int] = None,
        top_k: Optional[int] = None,
        progress_events: Optional[List[ProgressEvent]] = None,
    ) -> RunResult:
        """Run the live retrieval pipeline for a benchmark and compute metrics.

        For each query in ``benchmark``, calls ``rag_engine.query_retrieve_only``
        to obtain the ordered retrieved file_ids, then delegates to ``score_run``
        for metric computation and persistence.

        Args:
            benchmark: Sequence of ``BenchmarkItem`` with ground-truth relevant_ids.
            rag_engine: ``RAGEngine`` (or test mock) providing ``query_retrieve_only``.
            vault_id: Optional vault scope for all queries.
            top_k: Override the default top_k for this run.
            progress_events: Optional progress events to carry through to the result.

        Returns:
            ``RunResult`` with per-query metrics and aggregate means.
        """
        requested_top_k = top_k if top_k is not None else self.top_k
        all_events = list(progress_events or [])

        retrieved_per_query: List[RetrievedRanking] = []

        for item in benchmark:
            # Emit Searching event
            all_events.append(ProgressEvent(stage=STAGE_SEARCHING, query_id=item.id))

            # Prefer the rich outcome (status + artifact ids) so a retrieval
            # outage is never misrepresented as empty recall (issue #462). Fall
            # back to the legacy file_ids call for mocks that only implement it.
            outcome = getattr(rag_engine, "retrieve_eval_results", None)
            file_rank_slots = None
            # Issue #1343: the retrieval records its stages into this
            # per-query ledger (bound around a single non-yielding await).
            ledger = EvidenceLedger()
            if outcome is not None:
                with bind_ledger(ledger):
                    res = await outcome(
                        query=item.query,
                        vault_id=vault_id,
                        top_k=requested_top_k,
                    )
                retrieved_ids = list(res.retrieved_ids)
                artifact_ids = list(res.artifact_ids)
                status = res.status
                raw_slots = getattr(res, "file_rank_slots", None)
                if isinstance(raw_slots, tuple):
                    file_rank_slots = raw_slots
            else:
                with bind_ledger(ledger):
                    retrieved_ids = await rag_engine.query_retrieve_only(
                        query=item.query,
                        vault_id=vault_id,
                        top_k=requested_top_k,
                    )
                artifact_ids = []
                status = "ok"

            all_events.append(ProgressEvent(stage=STAGE_READING, query_id=item.id))

            retrieved_per_query.append(
                RetrievedRanking(
                    query_id=item.id,
                    retrieved_ids=retrieved_ids,
                    artifact_ids=artifact_ids,
                    status=status,
                    file_rank_slots=file_rank_slots,
                    evidence=ledger.to_dict() if ledger.stages or ledger.gate else None,
                )
            )

        # Compute release_id off the event loop (subprocess/git call). A
        # total failure (git unavailable AND no env override) yields None
        # from _get_release_id; the persistence/fingerprint path needs a
        # string, so fall back to the 'unknown' marker HERE (this path does
        # not cache — issue #800 AC4 is the quality-report _config_ref only).
        release_id = await asyncio.to_thread(_get_release_id) or "unknown"

        # Score at the requested cutoff and report observed depth per query.
        result = self.score_run(
            benchmark=benchmark,
            retrieved_per_query=retrieved_per_query,
            progress_events=all_events,
            top_k_override=requested_top_k,
            release_id=release_id,
        )

        result.vault_id = vault_id

        # Persist; surface the outcome so the route can report
        # ``persisted`` (issue #718: a silent persistence failure must not
        # read as success).
        self.last_persist_report = await self._persist_run(result)

        return result

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    async def _persist_run(self, result: RunResult) -> Optional[Path]:
        """Append a run record as JSONL and write a per-run report file.

        Thread/async-safe via the module-level lock to prevent interleaved
        writes (issue #718: the old per-instance lock serialized nothing
        across requests). Returns the per-run report path on success and
        None on failure (still logged) so callers can surface
        ``persisted``. The record carries the ``load_run_report`` envelope
        (top-level ``environment`` via ``eval_compare.environment_fingerprint``
        and a ``metrics`` dict of the run's ``*_mean`` fields) — issue #718:
        the documented operator workflow feeds persisted runs to
        ``eval_compare.compare_runs``, which requires those keys. The
        per-run single-object report file exists because
        ``load_run_report`` parses a whole file as one JSON object and
        cannot read a multi-line runs.jsonl once a second record exists;
        runs.jsonl stays the append-only audit log.
        """
        try:
            async with self._persist_lock:
                runs_dir = _get_runs_dir()
                run_file = runs_dir / "runs.jsonl"
                record = result.to_dict()
                # Issue #718 review: model_identity must carry the actual
                # embedding model (a release-id-only dict made model_hash
                # information-equal to code_hash), and the record needs a
                # top-level `resources` key — load_run_report defaults it to
                # [], leaving compare_runs' matched_resources permanently
                # empty. Benchmark item ids are the run's resource set,
                # matching the run_eval.py harness envelope.
                benchmark_ids = sorted(
                    qm.query_id for qm in result.query_metrics
                )
                record["environment"] = environment_fingerprint(
                    release_id=result.release_id,
                    model_identity={
                        "model": settings.embedding_model,
                        "release_id": result.release_id,
                    },
                    config_snapshot={"top_k": result.top_k},
                    resource_ids=benchmark_ids,
                )
                record["resources"] = benchmark_ids
                record["metrics"] = {
                    key: value
                    for key, value in (
                        ("mrr_mean", result.mrr_mean),
                        ("ndcg_mean", result.ndcg_mean),
                        ("recall_mean", result.recall_mean),
                    )
                    if value is not None
                }
                line = json.dumps(record, sort_keys=True)
                with run_file.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
                report_file = runs_dir / f"runs-{result.run_id}.json"
                with report_file.open("w", encoding="utf-8") as f:
                    json.dump(record, f, indent=2, sort_keys=True)
                logger.info(
                    "Eval run %s persisted to %s and %s (MRR=%.3f, nDCG=%.3f, recall=%.3f)",
                    result.run_id,
                    run_file,
                    report_file,
                    result.mrr_mean or 0.0,
                    result.ndcg_mean or 0.0,
                    result.recall_mean or 0.0,
                )
                return report_file
        except Exception as exc:
            logger.error("Failed to persist eval run %s: %s", result.run_id, exc)
            return None


# ---------------------------------------------------------------------------
# Baseline regression attribution (issue #1343)
# ---------------------------------------------------------------------------

#: Shape of a run id minted by ``score_run`` (``uuid4()`` prefix).
_RUN_ID_RE = re.compile(r"[0-9a-f]{8}")


class InvalidRunId(ValueError):
    """The run id does not have the shape ``score_run`` mints."""


class BaselineScopeMismatch(ValueError):
    """The stored run retrieved from a different vault scope."""


def load_run_query_metrics(
    run_id: str, *, vault_id: Optional[int] = None
) -> Dict[str, Dict[str, Any]]:
    """Per-query metric records of a stored run, keyed by benchmark item id.

    Raises ``InvalidRunId`` for an id that is not 8 lowercase hex characters
    (so it can never name a path outside the runs directory) and
    ``FileNotFoundError`` when no ``runs-<run_id>.json`` report exists.
    ``load_run_report`` validates the report envelope first. Raises
    ``BaselineScopeMismatch`` when the stored run records a different
    ``vault_id`` (a record from before #1343 has none and no ledgers, so it
    loads and attributes nothing).
    """
    if not _RUN_ID_RE.fullmatch(run_id):
        raise InvalidRunId(run_id)
    path = _get_runs_dir() / f"runs-{run_id}.json"
    if not path.is_file():
        raise FileNotFoundError(path.name)
    load_run_report(path)
    report = json.loads(path.read_text(encoding="utf-8"))
    if "vault_id" in report and report["vault_id"] != vault_id:
        raise BaselineScopeMismatch(run_id)
    records = report.get("query_metrics") or []
    return {
        str(record["query_id"]): record
        for record in records
        if isinstance(record, dict) and "query_id" in record
    }


def _ledger(record: Optional[Dict[str, Any]]) -> Optional[EvidenceLedger]:
    evidence = record.get("evidence") if record else None
    if not isinstance(evidence, dict):
        return None
    try:
        return EvidenceLedger.from_dict(evidence)
    except (AttributeError, KeyError, TypeError, ValueError):
        logger.warning("eval baseline: unreadable evidence ledger ignored")
        return None


def attribute_regressions(
    benchmark: Sequence[BenchmarkItem],
    baseline: Dict[str, Dict[str, Any]],
    candidate: RunResult,
) -> Dict[str, Optional[List[Dict[str, Optional[str]]]]]:
    """Attribute each baseline-to-candidate retrieval regression to a stage.

    For every benchmark item present in both runs, each relevant id the
    baseline retrieved (within its top_k) and the candidate did not gets
    ``{"file_id", "stage"}``, the stage from :func:`first_divergence`
    (``None`` when the ledgers agree). An item missing from the baseline, or
    without a ledger on either side, maps to ``None``.
    """
    candidates = {query.query_id: query for query in candidate.query_metrics}
    attributed: Dict[str, Optional[List[Dict[str, Optional[str]]]]] = {}
    for item in benchmark:
        record = baseline.get(item.id)
        query = candidates.get(item.id)
        if query is None:
            continue
        base_ledger = _ledger(record)
        cand_ledger = _ledger({"evidence": query.evidence})
        if base_ledger is None or cand_ledger is None:
            attributed[item.id] = None
            continue
        base_ids = {str(file_id) for file_id in record.get("retrieved_ids") or []}
        attributed[item.id] = [
            {
                "file_id": file_id,
                "stage": first_divergence(base_ledger, cand_ledger, file_id=file_id),
            }
            for file_id in dict.fromkeys(item.relevant_ids)
            if file_id in base_ids and file_id not in query.retrieved_ids
        ]
    return attributed


__all__ = [
    "ALL_STAGES",
    "BenchmarkItem",
    "InvalidRunId",
    "LiveEvalAdapter",
    "ProgressEvent",
    "QueryMetrics",
    "RetrievedRanking",
    "RunResult",
    "STAGE_DRAFTING",
    "STAGE_READING",
    "STAGE_SEARCHING",
    "attribute_regressions",
    "load_run_query_metrics",
]
