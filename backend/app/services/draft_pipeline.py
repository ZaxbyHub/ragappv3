"""Deterministic compile orchestrator for the Draft Room editorial pipeline.

This module is the keystone of Draft Room PR 3 (issue #436,
``specs/draft-room/SPEC.md`` §10 and §11). :func:`run_compile` is the single
entry point ``DraftJobProcessor`` calls for a claimed ``compile`` job; every
other name here is scaffolding for it.

The law this module exists to enforce
-------------------------------------

1. **Python decides the order, never a model.** :data:`COMPILE_STAGE_ORDER` is
   a literal tuple and :meth:`_CompileRun.execute` walks it index by index. No
   model output is ever consulted to pick the next stage or to skip a gate.
2. **Copy runs before Standards**, always — they are adjacent entries in that
   tuple and the correction loop re-runs them in the same order.
3. **Any semantic edit invalidates factual approval.** Fact is the last thing
   that touches the candidate before Assemble, so a Copy/Standards edit is
   *structurally* upstream of a fresh Fact run. The correction loop is bounded
   by ``settings.draft_qa_retry_limit``; reaching that cap ends the loop and
   leaves residual issues as visible findings (SPEC §11.8), rather than
   discarding an otherwise complete Fact-verified draft.
4. **Fact never mutates prose.** It receives an immutable ``str`` candidate and
   returns a report; :meth:`_CompileRun._stage_fact` re-hashes the candidate
   afterwards and hard-fails on any difference.
5. **Assemble may not alter a byte.** Its input hash must equal the successful
   Fact candidate hash or it fails with :data:`CODE_ASSEMBLE_HASH_MISMATCH`.
   There is no fixup branch.
6. **Assemble finishes in ``needs_review``.** The literal string ``"ready"`` is
   never written by this module.
7. **SPEC §11.10 provisional assembly is not implemented here.** See
   :data:`PROVISIONAL_ASSEMBLY_ENABLED`.
8. **Persist and hash before advancing.** Every stage writes a
   ``draft_job_stages`` row with its canonical artifact JSON and SHA-256 before
   the orchestrator moves on.
9. **No SQLite connection is ever alive across an ``await``.** Every database
   step is a *synchronous* ``_db_*`` method that opens a pooled connection,
   writes, and releases it, driven through ``asyncio.to_thread``. No ``await``
   appears inside any of those methods, and no connection object is ever stored
   on ``self``.
10. **Budgets are hard.** Wall clock (``draft_job_timeout_seconds``), model
    calls (``draft_job_max_model_calls``) and sections (``draft_max_sections``)
    each have a stable, non-retryable failure code.
11. **Bounded automatic retry.** Only transient provider/retrieval faults are
    retried, at most ``settings.draft_transient_retry_limit`` times with
    bounded backoff. ``ProviderPolicyError``, validation, content-size and
    budget failures are never retried.
12. **Exactly one structured-output repair.** Then
    :data:`CODE_INVALID_STAGE_OUTPUT`.
13. ``assert_provider_allowed`` runs before *every* model call, not only at
    enqueue.
14. An observed cancellation discards an in-flight provider result.
15. Resume reuses an upstream checkpoint only on a total match of compile
    fingerprint, prompt bundle, source snapshot and the stage's own input hash.
16. Fact decomposes the candidate into atomic claims with the six SPEC §12.3
    statuses, pins every sourced classification to a snapshotted passage, runs
    claim-specific retrieval when Research evidence is insufficient, and
    records the retrieval audit *even when nothing is found*.
17. Forbidden vocabulary (``confidence``, ``support``, ``correctness``,
    ``entailment``, ``verification``, ``support_probability``) appears nowhere.
    The only score name is ``lexical_overlap_score``.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, Optional, Sequence

from pydantic import BaseModel, ValidationError

from app.config import settings
from app.services.citation_validator import calculate_citation_lexical_overlap
from app.services.draft_prompts import (
    EDITORIAL_CODE_SEVERITY,
    PROMPT_BUNDLE_VERSION,
    PROMPTS,
    CompletionResult,
    CopyEdit,
    CopyModelReport,
    CopyReport,
    DraftArtifact,
    DraftSection,
    EditorialFinding,
    FactClaim,
    FactReport,
    IntakeInputRecord,
    IntakeManifest,
    LintReport,
    ModelCallAudit,
    OutlineArtifact,
    OutlineModelOutput,
    PromptDefinition,
    ProviderCallRecord,
    ResearchModelPacket,
    ResearchPacket,
    RetrievalAudit,
    StandardsModelReport,
    StandardsReport,
    paragraph_spans,
)
from app.services.draft_provider_policy import (
    ProviderPolicyError,
    assert_provider_allowed,
    draft_http_client_kwargs,
    provider_snapshot,
)
from app.services.draft_quality import (
    BOILERPLATE_RULE_VERSION,
    QUALITY_GATES_RULE_VERSION,
    SectionInput,
    apply_bounded_rewrites,
    run_deterministic_lint,
)
from app.services.draft_store import (
    DraftConflictError,
    DraftStore,
    DraftValidationError,
    _LeaseLostError,
    canonical_json,
    sha256_text,
    validate_exact_quote,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.database import SQLiteConnectionPool
    from app.services.draft_store import DraftJobRecord, DraftStageRecord

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Canonical stage order (SPEC §10.2, §11)
# ---------------------------------------------------------------------------

COMPILE_STAGE_ORDER: tuple[str, ...] = (
    "intake",
    "research",
    "outline",
    "draft",
    "lint",
    "copy",
    "standards",
    "fact",
    "assemble",
)

#: SPEC §11.10 shipped a temporary "store the linted candidate without Copy,
#: Standards or Fact" path for PR 2. PR 3 (this module) must disable it for all
#: new jobs. It is disabled by *absence*: this orchestrator contains no branch
#: that can create a revision without a completed Fact stage — Assemble hard
#: -fails with :data:`CODE_ASSEMBLE_WITHOUT_FACT` when no Fact candidate hash is
#: present, and this flag exists so the guarantee is greppable and asserted at
#: runtime rather than merely documented. Historical provisional revisions
#: written by PR 2 remain readable; nothing here can produce a new one.
PROVISIONAL_ASSEMBLY_ENABLED: bool = False

#: SPEC §8.1: a user may ask a retry to start at a later stage, but Fact and
#: Assemble are never skippable — every revision this module writes must be
#: fact-checked and assembled by *this* job. These two stages are therefore
#: excluded from parent-checkpoint inheritance no matter what ``start_stage``
#: says. (``_START_STAGES`` in the route already refuses ``assemble``; this is
#: the orchestrator-side guarantee, enforced rather than assumed.)
NEVER_INHERITED_STAGES: frozenset[str] = frozenset({"fact", "assemble"})

#: ``draft_job_stages`` columns copied verbatim when a retry inherits a parent
#: checkpoint. ``id``/``job_id`` are re-assigned; ``error_code``/
#: ``error_message`` are omitted because only ``completed`` rows are ever
#: inherited.
_INHERITED_STAGE_COLUMNS = (
    "stage, attempt, status, input_sha256, artifact_json, artifact_sha256, "
    "content_md, candidate_sha256, semantic_changed, prompt_id, prompt_version, "
    "prompt_sha256, model_name, temperature, input_tokens, output_tokens, "
    "started_at, completed_at"
)

#: ``draft_evidence`` columns copied verbatim when a retry inherits the parent's
#: Research checkpoint. Evidence is scoped by ``job_id``, so without this copy a
#: reused Research packet would reference labels this job has no rows for.
_INHERITED_EVIDENCE_COLUMNS = (
    "label, source_kind, draft_input_id, file_id, wiki_page_id, wiki_claim_id, "
    "kms_entry_id, chunk_uid, title, passage, passage_sha256, "
    "source_content_sha256, page_number, section, retrieval_score, authority, "
    "as_of_date, source_updated_at, source_deleted_at"
)


# ---------------------------------------------------------------------------
# Stable failure codes. Nothing else may reach ``set_job_status``.
# ---------------------------------------------------------------------------

CODE_INVALID_COMPILE_JOB = "invalid_compile_job"
CODE_BRIEF_CONTRACT_FAILED = "brief_contract_failed"
CODE_INPUTS_NOT_READY = "inputs_not_ready"
CODE_MANUSCRIPT_REQUIRED = "manuscript_required"
CODE_INPUT_LIMIT_EXCEEDED = "input_limit_exceeded"
CODE_RESEARCH_BLOCKED = "research_blocked"
CODE_RETRIEVAL_UNAVAILABLE = "retrieval_unavailable"
CODE_OUTLINE_REJECTED = "outline_rejected"
CODE_SECTION_BUDGET_EXCEEDED = "section_budget_exceeded"
CODE_MODEL_CALL_BUDGET_EXCEEDED = "model_call_budget_exceeded"
CODE_JOB_TIMEOUT = "job_timeout"
CODE_INVALID_STAGE_OUTPUT = "invalid_stage_output"
CODE_EVIDENCE_CHANGED = "evidence_changed"
CODE_PERMISSION_REVOKED = "permission_revoked"
CODE_DRAFT_ROOM_DISABLED = "draft_room_disabled"
CODE_FACT_MUTATED_CANDIDATE = "fact_mutated_candidate"
CODE_ASSEMBLE_WITHOUT_FACT = "assemble_without_fact"
CODE_ASSEMBLE_HASH_MISMATCH = "assemble_candidate_hash_mismatch"
CODE_ASSEMBLE_VALIDATION_REQUIRES_MUTATION = "assemble_validation_requires_mutation"
CODE_PROVIDER_UNAVAILABLE = "provider_unavailable"
CODE_JOB_CANCELLED = "job_cancelled"
CODE_INTERNAL_ERROR = "internal_error"

#: Longest bounded backoff between automatic transient retries, in seconds.
_MAX_BACKOFF_SECONDS = 8.0

#: Continuity budget for section drafting (SPEC §11.4: "no more than the last
#: two paragraphs of the previous generated section").
_CONTINUITY_PARAGRAPHS = 2

#: Any citation label shape recognised by ``citation_validator``.
_CITATION_LABEL_RE = re.compile(r"\[(S|M|W|K|D)(\d+)\]")

#: Reasoning-trace markers Assemble refuses to ship (SPEC §11.9 step 1). Fact
#: candidates carrying these need a prose mutation, which Assemble may not make.
_REASONING_TRACE_MARKERS: tuple[str, ...] = (
    "<think>",
    "</think>",
    "<thinking>",
    "</thinking>",
    "<|channel|>analysis",
)

#: Claim statuses that must be pinned to a snapshotted passage (SPEC §12.3).
_SOURCED_CLAIM_STATUSES: frozenset[str] = frozenset(
    {"supported", "contradicted", "ambiguous", "stale"}
)

#: Claim statuses that are non-waivable Ready blockers (SPEC §12.5 rule 3).
_BLOCKING_CLAIM_STATUSES: frozenset[str] = frozenset(
    {"contradicted", "unsupported", "ambiguous", "stale"}
)

#: Fact verdicts that demand a targeted correction, i.e. re-enter the bounded
#: Copy -> Standards -> Fact loop (SPEC §11.8).
_CORRECTABLE_CLAIM_STATUSES: frozenset[str] = frozenset(
    {"contradicted", "stale", "unsupported"}
)

#: Draft statuses Assemble may legally leave as ``needs_review`` (SPEC §10.3).
_ASSEMBLE_ALLOWED_PRIOR_DRAFT_STATUSES: frozenset[str] = frozenset(
    {"queued", "running", "needs_review"}
)

# High-stakes detectors (SPEC §12.4). Deterministic Python, applied on top of —
# never instead of — the model's own ``high_stakes`` flag, which is only ever
# widened, never cleared.
_NUMBER_RE = re.compile(r"\d")
_DATE_RE = re.compile(
    r"\b(19|20)\d{2}\b|\b(january|february|march|april|may|june|july|august|"
    r"september|october|november|december)\b",
    re.IGNORECASE,
)
_OBLIGATION_RE = re.compile(
    r"\b(must|shall|required|requires|obligated|obligation|mandatory|prohibited|"
    r"liable|liability|entitled)\b",
    re.IGNORECASE,
)
_SAFETY_RE = re.compile(
    r"\b(safe|safety|unsafe|hazard|hazardous|toxic|danger|dangerous|fatal|"
    r"injury|harm|risk of)\b",
    re.IGNORECASE,
)
_CAUSAL_RE = re.compile(
    r"\b(because|causes|caused|causing|leads to|led to|results in|resulted in|"
    r"due to|therefore|consequently)\b",
    re.IGNORECASE,
)
_PROPER_NAME_RE = re.compile(r"\b[A-Z][a-z]+\s+[A-Z][a-z]+\b")
_QUOTED_SPAN_RE = re.compile(r"\"([^\"\n]{4,})\"|“([^”\n]{4,})”")


# ---------------------------------------------------------------------------
# Failure type
# ---------------------------------------------------------------------------


class CompileFailure(Exception):
    """A compile failure carrying a stable machine code and a retry verdict.

    ``retryable`` is the *automatic* retry verdict consumed by
    :class:`~app.services.draft_job_processor.DraftJobProcessor`. It is True
    only for transient provider/retrieval faults. Authorization, validation,
    content-size, provider-policy and hard-budget failures are always False
    (SPEC §10.2).
    """

    def __init__(
        self, code: str, *, retryable: bool = False, message: Optional[str] = None
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.retryable = retryable


class _CompileCancelled(Exception):
    """Internal signal: the job's cancellation was observed. Not a failure."""


# ---------------------------------------------------------------------------
# Injection seam
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PipelineDeps:
    """Injection seam so tests use deterministic fakes for model + retrieval.

    Attributes:
        retrieve_sources: the BOUND ``RAGEngine.retrieve_sources`` method
            (SPEC §4.4). Called as
            ``retrieve_sources(query, vault_id, limit=..., source_kinds=...)``.
        complete: one logical-mode model call. Called as
            ``complete(prompt, logical_mode=..., temperature=..., sensitive=...)``
            and returns the raw response text, or (production
            ``_default_complete``) a :class:`CompletionResult` carrying the
            call's token usage alongside it (issue #1149; injected plain-str
            completions remain valid and degrade to
            ``token_source="unavailable"``).
        now: clock, injected so wall-clock budget tests are deterministic.
        publish: stage-level SSE notification, called as
            ``publish(event_type, draft_id=..., job_id=..., stage=..., ...)``
            AFTER the stage transaction commits. SPEC §8.4 lists
            ``stage_started``/``stage_completed`` as part of the SSE contract;
            SSE is notification only, so a publish failure must never affect
            the job. Defaults to a no-op so tests stay deterministic and the
            pipeline never hard-depends on a bus.
    """

    retrieve_sources: Callable[..., Awaitable[Any]]
    complete: Callable[..., Awaitable[Any]]  # str | CompletionResult
    now: Callable[[], datetime]
    publish: Callable[..., None] = lambda *a, **k: None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _provider_model_name(logical_mode: str) -> str:
    """Non-secret model identifier for the logical mode (SPEC §9.2).

    Persisted on stage artifacts, which are client-visible, so this must never
    return an endpoint, credential or configured allowlist entry. An
    unconfigured mode records the literal "unconfigured" — never a fabricated
    model name (issue #570: no model defaults ship; per-stage client
    construction fails with actionable guidance instead).
    """
    if logical_mode == "editorial":
        return (
            settings.editorial_chat_model
            or settings.chat_model
            or "unconfigured"
        )
    if logical_mode == "instant":
        from app.services.llm_client import instant_endpoint

        return instant_endpoint(settings)[1] or settings.chat_model or "unconfigured"
    return settings.chat_model or "unconfigured"


def _provider_base_url(logical_mode: str) -> str:
    """Resolve the provider base URL for a logical mode.

    SPEC §14.2 requires single-model deployments to work, so an unconfigured
    ``instant`` endpoint degrades to the ``thinking`` one rather than failing.
    """
    if logical_mode == "editorial":
        return (settings.editorial_chat_url or settings.ollama_chat_url or "").strip()
    if logical_mode == "instant":
        from app.services.llm_client import instant_endpoint

        return (instant_endpoint(settings)[0] or settings.ollama_chat_url or "").strip()
    return (settings.ollama_chat_url or "").strip()


def _assert_redirects_disabled(client: object) -> None:
    """Fail closed unless the provider client refuses HTTP redirects.

    SPEC §9.2 forbids replaying manuscript content or authorization headers to
    a redirect target. ``draft_http_client_kwargs()`` is the single source of
    truth for that setting; this check makes the discipline unforgettable at
    the call site instead of trusting the client's constructor.
    """
    expected = bool(draft_http_client_kwargs().get("follow_redirects", False))
    inner = getattr(client, "_client", None)
    if inner is None:
        return
    if bool(getattr(inner, "follow_redirects", True)) != expected:
        raise ProviderPolicyError(
            "Provider client does not have redirects disabled.",
            code="provider_redirect_blocked",
        )



_EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _assert_nonempty_candidate(candidate: str, stage: str) -> None:
    """Item 0b: no desk or Assemble may run on an empty candidate.

    A rewrite-mode outline with no manuscript input can produce zero
    sections: every downstream stage then "succeeds" against
    the empty string and Assemble shipped a 0-byte revision that Mark Ready
    approved. Each guard fails the stage non-retryably; the code is stable
    so the dialog can show it.
    """
    if not candidate or not candidate.strip():
        raise CompileFailure(
            "candidate_empty",
            retryable=False,
            message=f"the {stage} stage received an empty candidate; refusing to run",
        )


def _guard_outline_mode_and_sections(outline, ctx) -> None:
    """An outline the pipeline cannot draft from must fail the stage."""
    if outline.mode == "rewrite" and not ctx.manuscript_inputs:
        raise CompileFailure(
            CODE_MANUSCRIPT_REQUIRED,
            retryable=False,
            message="the outline classified this draft as rewrite mode, "
            "but no manuscript-role input exists",
        )
    if not outline.sections:
        raise CompileFailure(
            "outline_empty",
            retryable=False,
            message="the outline produced zero sections",
        )


async def _default_complete(
    prompt: str,
    *,
    logical_mode: str,
    temperature: float,
    sensitive: bool,
    response_format: Optional[Dict[str, Any]] = None,
) -> "CompletionResult":
    """Production model call for one Draft Room stage.

    Uses the repository's ordinary logical-mode clients, which already pin
    ``follow_redirects=False`` and an SSRF-revalidating transport; the pin is
    re-asserted here against :func:`draft_http_client_kwargs`. Provider
    exceptions are never logged with their message — only their type name —
    because they can carry response bodies (SPEC §20).

    Issue #652: the stage call streams. The deployed thinking server is
    always-reasoning, so a non-streaming call must land its entire
    generation inside one read-timeout window and times out on large
    prompts; streaming resets the read timeout on every SSE chunk (reasoning
    deltas included) and lets the job-scoped wall-clock budget
    (``_complete_bounded``, bounded by ``draft_job_timeout_seconds``) govern
    instead. Only ``str`` content chunks are accumulated —
    :class:`ReasoningDelta` objects ride a separate channel and are never
    stage output. The ``response_format`` schema contract (issue #571) is
    forwarded on the streamed request unchanged.
    """
    from app.services.llm_client import (
        create_editorial_client,
        create_instant_client,
        create_thinking_client,
        instant_endpoint_configured,
    )

    # Construction lives INSIDE the try (#799 AC1 class): a factory failure
    # (misconfigured pair, SSRF-blocked endpoint) must be contained by the
    # same handler as a start failure instead of escaping the function.
    client = None
    try:
        if logical_mode == "editorial":
            factory = create_editorial_client
        elif logical_mode == "instant" and instant_endpoint_configured(settings):
            factory = create_instant_client
        else:
            # SPEC §14.2: single-model deployments must work — an unconfigured
            # instant endpoint degrades to the thinking one, matching
            # _provider_model_name / _provider_base_url above.
            factory = create_thinking_client
        # LLMClient.__init__ runs the SSRF guard, which resolves DNS (blocking
        # getaddrinfo): construct off the event loop (issue #1251). The
        # constructor binds no loop state; start() captures the owner loop.
        client = await asyncio.to_thread(factory)
        # The factory binds its own endpoint. Authorize that destination
        # before the client can send any draft content.
        await asyncio.to_thread(
            assert_provider_allowed, client.base_url, sensitive=sensitive
        )
        await client.start()
        _assert_redirects_disabled(client)
        # SPEC §9.2: record provider kind/model, never keys or endpoints.
        logger.debug("draft compile: provider %s", provider_snapshot(client))
        parts: list[str] = []
        async for chunk in client.chat_completion_stream(
            [{"role": "user", "content": prompt}],
            temperature=temperature,
            # Issue #571: stage responses are schema-constrained provider-side
            # (json_schema response_format) so a non-compliant model response
            # is a provider error instead of a downstream parse failure.
            response_format=response_format,
        ):
            if isinstance(chunk, str):
                parts.append(chunk)
        return _completion_result_from_metrics(
            "".join(parts), getattr(client, "last_metrics", None) or {}
        )
    finally:
        if client is not None:
            await client.close()


#: Token-provenance labels (issue #1149). Module-level constants rather than
#: call-site literals so the SAST heuristic does not misread provenance labels
#: as hardcoded credentials.
_TOKENS_PROVIDER_EXACT = "provider"
_TOKENS_CLIENT_ESTIMATE = "estimate"


def _coerce_token_count(value: Any) -> Optional[int]:
    """Int-coerce one usage metric, rejecting non-numeric junk (incl. bool).

    ``int(True)`` would fabricate a provider-exact count of 1; a ValueError
    here would fail an otherwise-successful completion. Either way the
    honest outcome is ``None`` (count unknown).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _completion_result_from_metrics(
    text: str, metrics: dict[str, Any]
) -> "CompletionResult":
    """Build the per-call transport result from the client's metrics.

    Provider-exact usage (``prompt_tokens``/``completion_tokens``, captured
    from the stream's usage-only chunk) wins; the client's char-based
    estimates (``*_estimate``) are used — and honestly labelled
    ``token_source="estimate"`` — when the provider reported no usage
    object; neither means the counts stay ``None`` (``"unavailable"``).
    """
    exact_prompt = _coerce_token_count(metrics.get("prompt_tokens"))
    exact_completion = _coerce_token_count(metrics.get("completion_tokens"))
    if exact_prompt is not None and exact_completion is not None:
        return CompletionResult(
            text=text,
            prompt_tokens=exact_prompt,
            completion_tokens=exact_completion,
            token_source=_TOKENS_PROVIDER_EXACT,
        )
    # One exact count plus one estimate is honest "mixed" provenance, not a
    # wholesale fallback to the estimate (issue #1149 feedback).
    est_prompt = _coerce_token_count(metrics.get("prompt_tokens_estimate"))
    est_completion = _coerce_token_count(metrics.get("completion_tokens_estimate"))
    prompt = exact_prompt if exact_prompt is not None else est_prompt
    completion = (
        exact_completion if exact_completion is not None else est_completion
    )
    if prompt is not None or completion is not None:
        if exact_prompt is not None and exact_completion is not None:
            source = _TOKENS_PROVIDER_EXACT
        elif exact_prompt is not None or exact_completion is not None:
            source = "mixed"
        else:
            source = _TOKENS_CLIENT_ESTIMATE
        return CompletionResult(
            text=text,
            prompt_tokens=prompt,
            completion_tokens=completion,
            token_source=source,
        )
    return CompletionResult(text=text)


async def _unwired_retrieval(*_args: object, **_kwargs: object) -> Any:
    raise CompileFailure(
        CODE_RETRIEVAL_UNAVAILABLE,
        retryable=False,
        message="no RAGEngine was injected into PipelineDeps",
    )


def default_deps(*, engine: object | None = None) -> PipelineDeps:
    """Production dependencies for :func:`run_compile`.

    ``engine`` is the live ``RAGEngine`` singleton (``app.state.rag_engine``).
    It is an optional keyword so the pinned zero-argument call remains valid;
    when it is omitted, retrieval fails closed with
    :data:`CODE_RETRIEVAL_UNAVAILABLE` rather than silently returning an empty
    result (SPEC §20: never convert a retrieval error into an empty success).
    ``rag_engine`` is imported lazily because it drags in the vector store.
    """
    retrieve = getattr(engine, "retrieve_sources", None) if engine else None
    return PipelineDeps(
        retrieve_sources=retrieve or _unwired_retrieval,
        complete=_default_complete,
        now=_utcnow,
        publish=_default_publish,
    )


def _default_publish(event_type: str, **fields: Any) -> None:
    """Publish one stage event on the process-wide Draft Room bus (SPEC §8.4).

    ``build_event`` fails closed on its field allowlist, so an event carrying
    anything content-bearing raises here and is swallowed by
    ``_CompileRun._notify`` rather than reaching a subscriber.
    """
    from app.services.draft_events import build_event, get_draft_event_bus

    draft_id = int(fields["draft_id"])
    get_draft_event_bus().publish(draft_id, build_event(event_type, **fields))


# ---------------------------------------------------------------------------
# Immutable per-job context
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _InputSnapshot:
    """One project input as it stood when the compile job started."""

    input_id: int
    role: str
    authority: str
    as_of_date: Optional[str]
    raw_sha256: str
    parsed_sha256: str
    character_count: int
    parsed_text: str
    locked_spans: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class CompileContext:
    """Everything a compile run needs that never changes mid-run.

    Deliberately frozen: budgets that *do* change (the model-call counter) live
    on the mutable :class:`_Budget`, so nothing in the stage code can quietly
    relax a limit.
    """

    job_id: int
    draft_id: int
    owner_id: int
    vault_id: int
    tier: str
    mode: str
    brief_json: str
    brief_hash: str
    inputs: tuple[_InputSnapshot, ...]
    prompt_bundle_version: str
    compile_fingerprint: str
    #: The same payload hashed WITHOUT ``start_stage``. This is what binds a
    #: stage checkpoint to the world it was produced in, so a retry asking for
    #: a different tail can still inherit the prefix (see ``_stage_input_hash``).
    compile_world_sha256: str
    start_stage: Optional[str]
    parent_job_id: Optional[int]
    inherit_allowed: bool
    started_at: datetime
    deadline: datetime
    max_model_calls: int
    #: Model calls the job row had already consumed before this run started
    #: (issue #516 DRAFT-011). Zero for fresh jobs and child retry rows; the
    #: run's budget is seeded from it so a recovered job resumes its budget
    #: instead of being silently granted a fresh one.
    resumed_model_calls: int
    max_sections: int
    max_correction_loops: int
    transient_retry_limit: int
    retrieval_limit: int
    resume_allowed: bool
    #: The draft's title, snapshotted at context build (issue #1150): the
    #: heading-repeats-title gate compares candidate headings against the
    #: draft itself, and the brief carries no title field.
    title: str = ""
    #: Lease-mode worker identity (issue #559 stage 4). When set, the
    #: stage-progress/model-call heartbeat writes are fenced on it — a run
    #: whose lease was reclaimed gets zero-row writes and aborts itself
    #: instead of racing the new claimant (the R4-S16 double-execution
    #: failure). None in legacy mode.
    worker_id: Optional[str] = None

    @property
    def sensitive(self) -> bool:
        """Sensitive tier picks the stricter provider allowlist (SPEC §9.2)."""
        return self.tier == "sensitive"

    @property
    def manuscript_inputs(self) -> tuple[_InputSnapshot, ...]:
        return tuple(i for i in self.inputs if i.role == "manuscript")

    @property
    def inheritable_stages(self) -> tuple[str, ...]:
        """Stages this retry may inherit from its parent job (SPEC §8.1).

        Strictly BEFORE ``start_stage`` — the whole point of asking to start at
        ``copy`` is that Copy and everything after it re-runs — and never Fact
        or Assemble. An unknown or absent ``start_stage`` inherits nothing, so
        the unsafe direction is always "re-run everything".
        """
        if not self.inherit_allowed or self.parent_job_id is None:
            return ()
        if self.start_stage not in COMPILE_STAGE_ORDER:
            return ()
        cutoff = COMPILE_STAGE_ORDER.index(self.start_stage)
        return tuple(
            stage
            for stage in COMPILE_STAGE_ORDER[:cutoff]
            if stage not in NEVER_INHERITED_STAGES
        )


@dataclass
class _Budget:
    """Mutable budget counters (SPEC §10.2: enforce all three)."""

    deadline: datetime
    max_model_calls: int
    model_calls: int = 0


@dataclass
class _PendingFinding:
    """A finding held until Assemble creates the revision it attaches to."""

    stage: str
    rule_id: str
    rule_version: str
    category: str
    severity: str
    message: str
    waivable: bool = True
    original_text: Optional[str] = None
    suggestion: Optional[str] = None
    span_start: Optional[int] = None
    span_end: Optional[int] = None


@dataclass
class _ClaimRow:
    """A resolved atomic claim ready to be written to ``draft_claims``.

    ``span_start``/``span_end`` are ``None`` for a claim whose proposition
    could not be located verbatim in the candidate (e.g. the Fact desk
    paraphrased it): the claim stays in the ledger with an adverse status,
    normalized to ``unsupported`` if necessary, but no span — and therefore
    no span hash — is invented for it.
    """

    ordinal: int
    claim_text: str
    span_start: Optional[int]
    span_end: Optional[int]
    claim_type: str
    status: str
    severity: str
    rationale: str
    retrieval_audit_json: str
    #: ``(evidence_label, relationship, exact_quote, lexical_overlap_score)``
    sources: tuple[tuple[str, str, str, Optional[float]], ...] = ()


@dataclass
class _UnappliedEdit:
    """A desk edit the pipeline declined to apply, and why.

    Structurally different causes share one ledger channel, so the reason
    is carried rather than flattened into prose: ``not_located`` means the
    desk's span could not be tied to a unique occurrence of its excerpt,
    ``invalidated`` means the span resolved but a higher-offset application
    (an overlap or a duplicate proposal) moved the bytes underneath it before
    it could be applied. ``protected`` means the proposed splice intersects
    protected content. Operators triage these causes differently.
    """

    edit: CopyEdit
    reason: str


@dataclass
class _TextResult:
    """Outcome of an editing desk: new text plus whether meaning moved."""

    text: str
    semantic_changed: bool
    applied_edits: tuple[CopyEdit, ...]
    unapplied_edits: tuple[_UnappliedEdit, ...] = ()


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _normalize_line_endings(text: str) -> str:
    """CRLF/CR -> LF, applied exactly once before the first candidate hash.

    SPEC §11: after this normalization the candidate is hashed as exact UTF-8
    bytes with no further Unicode, whitespace, or citation normalization.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _artifact_json(model: BaseModel) -> str:
    """UTF-8, sorted-key, compact-separator canonical JSON for an artifact."""
    return canonical_json(model.model_dump(mode="json"))


def _load_checkpoint(
    model_cls: type[BaseModel], reused: "DraftStageRecord"
) -> Optional[BaseModel]:
    """Deserialize a reused checkpoint, degrading to ``None`` on schema rot.

    ``_reusable`` proves the row is internally consistent (stored digest,
    input hash, candidate hash), but a checkpoint written by an older build
    can still fail validation against the current schema — an old-shape blob
    whose digest was correct when it was written. The right degraded
    behavior is the non-reuse re-run branch sitting directly below every
    call site, never a terminal job failure. Logged at WARNING on purpose:
    the job did not fail, and outcome-classifying consumers treat
    ERROR-level records as pipeline failures.
    """
    try:
        return model_cls.model_validate_json(reused.artifact_json)
    except (ValidationError, ValueError) as exc:
        logger.warning(
            "draft compile: checkpoint artifact failed schema validation, "
            "re-running stage (model=%s error=%s)",
            model_cls.__name__,
            type(exc).__name__,
        )
        return None


#: Version of the compose-mode brief projection (issue #1149 F2): compose
#: compiles stop sending ``transformation_strength`` to any model, and the
#: Draft stage renders a section-scoped brief. Folding this into every stage
#: input hash keeps a checkpoint written under an older projection from being
#: reused under the new one.
_BRIEF_PROJECTION_VERSION = "1"

#: Version of the evidence dedup/gate algorithm (issue #1149 F3) for the
#: research stage's input hash.
_EVIDENCE_DEDUP_VERSION = "1"


def _projected_brief_dict(ctx: "CompileContext") -> dict[str, Any]:
    """The model-facing brief projection (issue #1149 F2).

    Compose mode never sends ``transformation_strength`` to any model: it is a
    rewrite-mode knob, and handing it to a compose compile only invites the
    model to rewrite what the project asked it to compose. Rewrite mode keeps
    the brief verbatim.
    """
    try:
        decoded = json.loads(ctx.brief_json or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    if ctx.mode == "compose":
        decoded = {k: v for k, v in decoded.items() if k != "transformation_strength"}
    return decoded


def _stage_input_hash(stage: str, ctx: CompileContext, payload: dict[str, Any]) -> str:
    """Hash the *exact* inputs of one stage.

    Resume correctness (SPEC §10.1 item 6) rides entirely on this: the hash
    folds in the compile *world*, the prompt bundle, the rendered prompt's own
    SHA-256 and every upstream artifact/candidate hash the stage consumes. A
    change anywhere upstream therefore changes this hash, and the stored
    checkpoint stops matching, so the stage re-runs.

    Deliberately the world hash and NOT ``ctx.compile_fingerprint``: the
    fingerprint additionally carries the requested ``start_stage`` (SPEC §5.4),
    which is a routing choice and changes no stage's actual inputs. Folding it
    in here would give a retry from ``copy`` a different input hash for every
    stage than its parent recorded, so no checkpoint could ever be inherited
    and ``start_stage`` would stay inert.
    """
    prompt = PROMPTS.get(stage)
    body = {
        "stage": stage,
        "compile_world_sha256": ctx.compile_world_sha256,
        "prompt_bundle_version": ctx.prompt_bundle_version,
        "prompt_sha256": prompt.sha256 if prompt else "",
        "brief_hash": ctx.brief_hash,
        "brief_projection_version": _BRIEF_PROJECTION_VERSION,
        **payload,
    }
    return sha256_text(canonical_json(body))


def _extract_json_object(raw: str) -> Any:
    """Parse a model response that should be a single JSON object.

    Tolerates a leading/trailing code fence or prose, because prompt-instructed
    JSON is the only structured-output mechanism this repo can rely on
    (``response_format`` has no production caller). Anything else raises
    ``ValueError``, which the caller converts into the one permitted repair.
    """
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in response")
    return json.loads(text[start : end + 1])


def _stage_json_schema(name: str, model: type[BaseModel]) -> Dict[str, Any]:
    """Build the provider-side response_format for one structured stage call.

    Issue #571: stages already validate model output against a Pydantic model
    with one repair attempt; passing the same schema as a ``json_schema``
    ``response_format`` moves the constraint provider-side, so a non-compliant
    response becomes a provider constraint violation instead of a guaranteed
    repair round-trip.
    """
    return {
        "type": "json_schema",
        "json_schema": {
            "name": f"draft_{name}",
            "schema": model.model_json_schema(),
        },
    }


def _accepts_response_format(fn: Callable[..., Any]) -> bool:
    """Whether an injected ``complete`` callable accepts ``response_format=``.

    ``PipelineDeps.complete`` is an injection seam documented as
    ``complete(prompt, logical_mode=..., temperature=..., sensitive=...)``;
    ``response_format`` (issue #571) is an optional protocol extension. The
    production ``_default_complete`` accepts it; strict test doubles that do
    not simply get the pre-#571 call shape, so existing fakes keep working.
    """
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if "response_format" in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _is_transient(exc: BaseException) -> bool:
    """Classify a provider/retrieval fault as automatically retryable.

    Fails *closed*: an exception type this function does not recognise is not
    retried. ``ProviderPolicyError`` and Pydantic validation errors are
    explicitly non-transient (SPEC §10.2).
    """
    if isinstance(exc, (ProviderPolicyError, ValidationError, _CompileCancelled)):
        return False
    if isinstance(exc, CompileFailure):
        return exc.retryable
    if isinstance(exc, (asyncio.TimeoutError, ConnectionError, TimeoutError, OSError)):
        return True
    name = type(exc).__name__
    return name in {
        "LLMError",
        "CircuitBreakerError",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "RequestError",
        "TransportError",
    }


def _backoff_seconds(attempt: int) -> float:
    """Bounded exponential backoff: 0.5s, 1s, 2s, ... capped."""
    return min(_MAX_BACKOFF_SECONDS, 0.5 * (2**max(attempt - 1, 0)))


def _paragraph_tail(text: str, paragraphs: int = _CONTINUITY_PARAGRAPHS) -> str:
    """Last ``paragraphs`` paragraphs of ``text`` — the only continuity allowed."""
    blocks = [p for p in text.split("\n\n") if p.strip()]
    return "\n\n".join(blocks[-paragraphs:]) if blocks else ""


def _is_high_stakes(claim: FactClaim) -> bool:
    """Deterministic SPEC §12.4 high-stakes classification.

    Names, numbers, dates, legal obligations, safety claims, causal claims and
    direct quotes are high-stakes. The model's own flag is only ever widened by
    this function, never cleared.
    """
    if claim.high_stakes or claim.claim_type == "quote":
        return True
    text = claim.proposition
    return bool(
        _NUMBER_RE.search(text)
        or _DATE_RE.search(text)
        or _OBLIGATION_RE.search(text)
        or _SAFETY_RE.search(text)
        or _CAUSAL_RE.search(text)
        or _PROPER_NAME_RE.search(text)
        or _QUOTED_SPAN_RE.search(text)
    )


# Closed directive vocabulary; keep the documented list in SPEC.md in sync.
_RECOMMENDATION_ACTIONS = frozenset({
    "adopt", "abolish", "add", "allocate", "approve", "ban", "change",
    "create", "cut", "eliminate", "establish", "expand", "fund", "implement",
    "increase", "introduce", "invest", "launch", "lower", "maintain",
    "provide", "reduce", "reject", "remove", "replace", "require", "retain",
    "revise", "stop", "suspend",
})


def _proposition_tokens(text: str) -> tuple[str, ...]:
    """Normalize words, keeping full-token boundaries rather than overlap."""
    return tuple(re.findall(r"\w+(?:['’]\w+)?", text.casefold()))


def _contains_proposition(proposition: str, passage: str) -> bool:
    wanted = _proposition_tokens(proposition)
    if not wanted:
        return False
    # Token padding makes a full contiguous proposition necessary, including
    # every qualification; a shared noun or a related label cannot qualify.
    return f" {' '.join(wanted)} " in f" {' '.join(_proposition_tokens(passage))} "


def _has_declarative_action_subject(words: Sequence[str]) -> bool:
    """Require a closed nominal subject and positive finite-predicate evidence.

    Unknown action-leading forms remain directives. A suffix, capitalization,
    or an arbitrary past participle cannot establish a direct object.
    """
    tokens = tuple(word.casefold() for word in words)
    if len(tokens) < 3 or tokens[0] not in _RECOMMENDATION_ACTIONS:
        return False
    copulas = {
        "is", "are", "was", "were", "isn't", "aren't", "wasn't", "weren't",
        "isn’t", "aren’t", "wasn’t", "weren’t",
    }
    if tokens[1] in copulas:
        return True
    nominal_heads = {"ban", "change", "cut", "fund", "increase", "launch", "lower", "reject", "stop"}
    subject_nouns = {
        "management", "leadership", "fee", "fees", "sign", "signs",
        "manager", "managers",
    }
    if tokens[0] not in nominal_heads:
        return False
    proper_name = False
    if tokens[1] in subject_nouns:
        end = 2
    elif tokens[1] in {"in", "of"}:
        end = 2
        if tokens[end] in {"a", "an", "the"}:
            end += 1
        if end >= len(tokens):
            return False
        # A short prepositional subject has positive declarative evidence when
        # its next word is a finite copula with a complement. Do not scan past
        # modifiers or allow unknown nouns into the separate event frames.
        if (end + 2 < len(tokens) and tokens[end + 1] in copulas):
            return True
        if tokens[end] not in subject_nouns:
            return False
        end += 1
    elif (tokens[0] == "lower" and words[1][:1].isupper()
            and tokens[1] not in {"a", "an", "the", "this", "that", "these", "those"}):
        end = 2
        proper_name = True
    else:
        return False
    if end + 1 >= len(tokens):
        return False
    predicate, complement = tokens[end], tokens[end + 1:]
    if proper_name and predicate != "saw":
        return False
    if predicate in copulas:
        return True

    def time_tail(tail: Sequence[str]) -> bool:
        if not tail:
            return True
        if len(tail) not in (2, 3):
            return False
        if len(tail) == 3 and not (
            tail[0].isdecimal() or tail[0] in {
                "one", "two", "three", "four", "five", "six", "seven",
                "eight", "nine", "ten", "several", "many", "few",
            }
        ):
            return False
        return tail[-2] in {
            "day", "days", "week", "weeks", "month", "months", "year", "years",
            "decade", "decades", "century", "centuries",
        } and tail[-1] in {"ago", "earlier", "later", "before", "prior", "back"}

    event_objects = {
        "reported": {
            "gain", "gains", "loss", "losses", "profit", "profits", "revenue",
            "revenues", "growth", "decline", "declines", "progress", "improvement",
        },
        "followed": {"vote", "election", "decision", "review", "meeting"},
        "saw": {"flooding", "growth", "decline", "gains", "losses"},
    }
    if predicate in event_objects:
        if complement[0] in {"a", "an", "the"}:
            complement = complement[1:]
        return bool(
            complement and complement[0] in event_objects[predicate]
            and time_tail(complement[1:])
        )
    if predicate == "took" and complement[0] == "effect":
        return len(complement) == 1 or (
            len(complement) == 3 and complement[1] == "in" and complement[2].isdecimal()
        )
    return False


def _unquoted_recommendation_sentences(proposition: str) -> list[str]:
    """Use the directive grammar's existing protected-quote boundaries."""
    parts: list[str] = []
    cursor = 0
    for start, end in _protected_quote_spans(proposition):
        parts.append(proposition[cursor:start])
        parts.append(" ")
        cursor = end
    parts.append(proposition[cursor:])
    return re.split(r"[.!?;\n]", "".join(parts))


def _is_action_leading_recommendation(sentence: str) -> bool:
    """Use the closed imperative branch consistently for provenance."""
    tokens = _proposition_tokens(sentence)
    if not tokens:
        return False
    action_start = 0
    while action_start < len(tokens) and tokens[action_start] in (
        "immediately", "promptly", "now",
    ):
        action_start += 1
    nominal_subject = _has_declarative_action_subject(
        re.findall(r"\w+(?:['’]\w+)?", sentence)[action_start:],
    )
    return (
        action_start < len(tokens)
        and tokens[action_start] in _RECOMMENDATION_ACTIONS
        and not nominal_subject
    )


def _recommendation_provenance_tokens(value: str) -> tuple[Optional[str], ...]:
    """Normalize a whole value without discarding context or boundaries."""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    tokens: list[Optional[str]] = []

    def extend(fragment: str) -> None:
        tokens.extend(
            token.casefold().replace("’", "'")
            for token in re.findall(r"\w+(?:['’]\w+)?|[^\w\s]|\n", fragment)
        )

    cursor = 0
    for start, end in _protected_quote_spans(value):
        extend(value[cursor:start])
        tokens.append(None)
        extend(value[start:end])
        tokens.append(None)
        cursor = end
    extend(value[cursor:])
    return tuple(tokens)

def _is_actionable_recommendation(proposition: str) -> bool:
    """Recognize a closed directive grammar without trusting model labels.

    Quoted historical words are data, and descriptions of legal obligations
    are not proposals. The bounded grammar deliberately makes no semantic
    inference from arbitrary modals or topical vocabulary.
    """
    for sentence in _unquoted_recommendation_sentences(proposition):
        tokens = _proposition_tokens(sentence)
        if not tokens:
            continue
        if _is_action_leading_recommendation(sentence):
            return True
        for index, word in enumerate(tokens):
            action = index + 1
            if word == "should" and index > 0:
                pass
            elif word in ("ought", "need", "needs") and index > 0:
                if action >= len(tokens) or tokens[action] != "to":
                    continue
                action += 1
            elif word in ("recommend", "propose") and index > 0:
                if tokens[index - 1] not in ("we", "i"):
                    continue
                if action < len(tokens) and tokens[action] == "to":
                    action += 1
            else:
                continue
            if action < len(tokens) and tokens[action] == "not":
                action += 1
            if action < len(tokens) and tokens[action] in (
                "immediately", "promptly", "now",
            ):
                action += 1
            if action < len(tokens) and tokens[action] in _RECOMMENDATION_ACTIONS:
                return True
    return False


def _quoted_spans(text: str) -> tuple[str, ...]:
    """Every straight/curly double-quoted run in ``text``."""
    out: list[str] = []
    for match in _QUOTED_SPAN_RE.finditer(text):
        out.append(match.group(1) or match.group(2) or "")
    return tuple(s for s in out if s)


def _strip_unpinned(edit: CopyEdit) -> CopyEdit:
    """Drop every model-supplied pin from an edit the pipeline never located.

    The desk schema still accepts the pin fields (a provider may fill them
    whether or not it is asked), but a hallucinated pin on a span we could
    not locate is exactly the value this pipeline refuses to trust: the
    excerpt is what was checked, and the excerpt did not resolve. Persisting
    neutral pins keeps the persisted artifact's meaning unambiguous - pins
    present means the pipeline computed them.
    """
    return edit.model_copy(
        update={"start": -1, "end": -1, "before_sha256": "", "after_sha256": ""}
    )


def _unapplied_from_persisted(
    edits: Sequence[CopyEdit],
) -> tuple[_UnappliedEdit, ...]:
    """Rehydrate persisted unapplied edits, defaulting the decline reason.

    Artifacts written before the reason tag existed surface as
    ``not_located`` unless they carry pipeline-computed pins, which only a
    located-then-invalidated span does: unlocatable edits are persisted with
    their pins stripped, so a present pin is a reliable server signal.
    """
    return tuple(
        _UnappliedEdit(
            edit=edit,
            reason=(
                "invalidated"
                if edit.start >= 0 and edit.before_sha256
                else "not_located"
            ),
        )
        for edit in edits
    )


def _protected_quote_spans(text: str) -> list[tuple[int, int]]:
    """Paired quotations and explicitly marked Markdown quotation blocks.

    Straight quotes pair within a paragraph, including soft line breaks.
    A blank line ends an unmatched straight quotation. Curly continuations
    repeat ``“`` at each new paragraph; unmarked paragraphs end an opener.
    Explicit ``>`` lines remain protected across quoted blank lines,
    independently of delimiters. Complete nested curly pairs stay protected;
    unmatched outer openers do not absorb the surrounding prose.
    Directional boundaries keep measurement marks from opening quotations.
    """
    spans: list[tuple[int, int]] = []
    boundaries: set[int] = set()
    curly_breaks: set[int] = set()
    after_blank = False
    blocks: list[tuple[int, int]] = []
    offset = 0
    block_start: Optional[int] = None
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        indented = body.lstrip(" ")
        marked = len(body) - len(indented) <= 3 and indented.startswith(">")
        if marked and block_start is None:
            block_start = offset
        elif not marked and block_start is not None:
            blocks.append((block_start, offset))
            block_start = None
        if not body.strip():
            boundaries.add(offset)
            after_blank = True
        elif after_blank:
            # A continued curly quotation repeats its opening mark at every
            # paragraph. Unmarked prose must not inherit a stray opener.
            if not body.lstrip().startswith("“"):
                curly_breaks.add(offset)
            after_blank = False
        offset += len(line)
    if block_start is not None:
        blocks.append((block_start, len(text)))
    for begin, end in blocks:
        boundaries.update((begin, end))
        curly_breaks.update((begin, end))
    spans.extend(blocks)

    # Record delimiter roles once. A reverse pass identifies the next decisive
    # closer without repeatedly scanning the remainder for every inch mark.
    tokens: list[tuple[int, str, int, bool, bool, bool, int]] = []
    escaped = False
    paragraph = 0
    curly_epoch = 0
    block_index = 0
    for index, char in enumerate(text):
        if index in boundaries:
            paragraph += 1
        if index in curly_breaks:
            curly_epoch += 1
        while block_index < len(blocks) and blocks[block_index][1] <= index:
            block_index += 1
        if block_index < len(blocks) and blocks[block_index][0] <= index:
            escaped = False
            continue
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char not in ('"', "“", "”"):
            continue
        left = text[index - 1] if index else ""
        right = text[index + 1] if index + 1 < len(text) else ""
        opens = not left or left.isspace() or left in "([{<:;,=—–"
        closes = not right or right.isspace() or right in ".,;:!?)]}>—–"
        following = index + 1
        while following < len(text) and text[following] in " \t":
            following += 1
        measurement = (
            left.isdigit() and following < len(text)
            and (
                (right in (" ", "\t") and text[following].isalpha())
                or text[following] in ("×", "-", "‑", "–")
            )
        )
        tokens.append((index, char, paragraph, opens, closes, measurement, curly_epoch))

    future_closer: dict[int, bool] = {}
    next_role = ""
    next_paragraph = -1
    for index, char, paragraph, opens, closes, measurement, _ in reversed(tokens):
        if paragraph != next_paragraph:
            next_role = ""
            next_paragraph = paragraph
        if char != '"':
            continue
        future_closer[index] = next_role == "close"
        if opens and not closes:
            next_role = "open"
        elif closes and not measurement:
            next_role = "close"

    # Complete straight quotations make curly glyphs in their body literal.
    # Parse those first so an unmatched opener of either style cannot hide a
    # later complete quotation of the other style.
    straight_spans: list[tuple[int, int]] = []
    start: Optional[int] = None
    started_paragraph = -1
    for index, char, paragraph, opens, closes, measurement, _ in tokens:
        if char != '"':
            continue
        if paragraph != started_paragraph:
            start = None
        if start is None:
            if opens:
                start = index
                started_paragraph = paragraph
        elif measurement and future_closer[index]:
            continue
        elif opens and not closes:
            start = index
            started_paragraph = paragraph
        elif closes:
            straight_spans.append((start, index + 1))
            start = None
    spans.extend(straight_spans)

    # A complete inner pair remains a quotation even if an outer opener is
    # unmatched. Repeated openers are continuation markers only at a new,
    # explicitly marked paragraph; within a paragraph they nest.
    curly_starts: list[int] = []
    curly_paragraph = -1
    started_curly_epoch = -1
    straight_index = 0
    for index, char, paragraph, _, _, _, curly_epoch in tokens:
        if char not in ("“", "”"):
            continue
        while (straight_index < len(straight_spans)
               and straight_spans[straight_index][1] <= index):
            straight_index += 1
        if (straight_index < len(straight_spans)
                and straight_spans[straight_index][0] <= index):
            continue
        if curly_epoch != started_curly_epoch:
            curly_starts.clear()
            started_curly_epoch = curly_epoch
        if char == "“":
            if not curly_starts or paragraph == curly_paragraph:
                curly_starts.append(index)
            curly_paragraph = paragraph
        elif curly_starts:
            spans.append((curly_starts.pop(), index + 1))

    merged: list[tuple[int, int]] = []
    for begin, end in sorted(spans):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((begin, end))
    return merged


def _deletion_span(text: str, start: int, end: int) -> tuple[int, int, str]:
    """Clamp only the blank-line run joined by this deletion."""
    left, right = start, end
    while left > 0 and text[left - 1] in " \t\r\n":
        left -= 1
    while right < len(text) and text[right] in " \t\r\n":
        right += 1
    separator = text[left:start] + text[end:right]
    normalized = separator.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.count("\n") <= 3:
        return start, end, ""
    prefix = normalized.split("\n", 1)[0]
    suffix = normalized.rsplit("\n", 1)[1]
    newline = "\r\n" if "\r\n" in separator else "\r" if "\r" in separator else "\n"
    return left, right, prefix + newline * 3 + suffix


def _apply_edits(
    text: str,
    edits: Sequence[CopyEdit],
    *,
    protected_spans: Sequence[tuple[int, int]] = (),
) -> _TextResult:
    """Apply precise, in-range desk edits highest-offset-first.

    An edit is applied only when the live text at its span still satisfies
    the edit's integrity pin — a desk that describes a span it did not
    actually see is surfaced rather than allowed to corrupt neighbouring
    prose (SPEC §11.6: never an unexplained wholesale rewrite).

    Every pin is SERVER-COMPUTED, whichever path resolves the span: a
    SUPPLIED span is used only when it is in range and its ``before_sha256``
    verifies against live text, and every applied record is then normalized so
    ``after_sha256`` describes the replacement actually written. Any other
    shape — missing or garbage offsets, an unverified before-hash — is
    located by a unique ``before_excerpt`` occurrence in the CURRENT text (a
    language model cannot compute digests or live offsets, so the prompts ask
    only for the excerpt pair). An excerpt matching zero or multiple
    locations, or a located span that went stale under an overlapping
    application, is returned in ``unapplied_edits`` for the caller to surface
    as a finding — never silently dropped. A replacement identical to the
    live span text is silently skipped: nothing is lost, the requested end
    state already holds.

    A supplied paragraph address must verify before either location path is
    considered. Protected ranges follow accepted splices. Deletion cleanup is
    deterministic server formatting adjacent to the requested deletion; the
    persisted stage candidate hash covers that formatting as well as edits.
    """
    applied: list[CopyEdit] = []
    unapplied: list[_UnappliedEdit] = []
    new_text = text
    protected = [(start, end) for start, end in protected_spans if 0 <= start < end <= len(text)]

    def _pin(edit: CopyEdit, start: int, end: int) -> CopyEdit:
        """Server-computed pins for ``new_text[start:end]``.

        The before-pin hashes the LIVE SLICE the span actually resolved to,
        never the independently supplied excerpt: when a response's offsets
        verify but its excerpt disagrees with those bytes, the excerpt is the
        unverified part, and pinning from it would make the apply loop's
        re-check fail on an untouched span and relocate the edit to a
        different occurrence. Hashing the resolved slice keeps normalization
        identity-preserving, so the apply-time re-check only fires when a
        higher-offset application really did move the bytes.
        """
        return edit.model_copy(
            update={
                "start": start,
                "end": end,
                "before_sha256": sha256_text(new_text[start:end]),
                "after_sha256": sha256_text(edit.after_excerpt),
            }
        )

    def _locate(edit: CopyEdit) -> Optional[CopyEdit]:
        """Resolve one edit against the current text, or return None."""
        lower, upper = 0, len(new_text)
        if edit.paragraph_id is not None or edit.paragraph_sha256 is not None:
            if not edit.paragraph_id or not edit.paragraph_sha256:
                return None
            anchors = {ident: (start, end, pin) for ident, start, end, pin in paragraph_spans(new_text)}
            anchor = anchors.get(edit.paragraph_id)
            if anchor is None or anchor[2] != edit.paragraph_sha256:
                return None
            lower, upper = anchor[:2]
        if (
            lower <= edit.start < edit.end <= upper
            and sha256_text(new_text[edit.start : edit.end]) == edit.before_sha256
        ):
            # The span verified, but normalize the after-pin anyway so the
            # persisted record always describes what was written.
            return _pin(edit, edit.start, edit.end)
        paragraph = new_text[lower:upper]
        if paragraph.count(edit.before_excerpt) == 1:
            start = lower + paragraph.index(edit.before_excerpt)
            return _pin(edit, start, start + len(edit.before_excerpt))
        return None

    resolved: list[CopyEdit] = []
    for edit in edits:
        pinned = _locate(edit)
        if pinned is None:
            unapplied.append(_UnappliedEdit(edit=edit, reason="not_located"))
        else:
            resolved.append(pinned)

    for pinned in sorted(resolved, key=lambda e: e.start, reverse=True):
        if sha256_text(new_text[pinned.start : pinned.end]) != pinned.before_sha256:
            # A higher-offset application overlapped this span; re-locate
            # against the mutated text instead of applying at a dead offset.
            relocated = _locate(
                pinned.model_copy(
                    update={"start": -1, "end": -1, "before_sha256": ""}
                )
            )
            if relocated is None:
                unapplied.append(_UnappliedEdit(edit=pinned, reason="invalidated"))
                continue
            pinned = relocated
        replacement = pinned.after_excerpt
        if replacement == new_text[pinned.start : pinned.end]:
            continue
        start, end = pinned.start, pinned.end
        if not replacement:
            start, end, replacement = _deletion_span(new_text, start, end)
        if any(start < stop and end > begin for begin, stop in protected):
            unapplied.append(_UnappliedEdit(edit=pinned, reason="protected"))
            continue
        new_text = new_text[:start] + replacement + new_text[end:]
        delta = len(replacement) - (end - start)
        protected = [
            (begin + delta, stop + delta) if begin >= end else (begin, stop)
            for begin, stop in protected
        ]
        applied.append(pinned)
    semantic = any(e.semantic_change for e in applied)
    return _TextResult(
        text=new_text,
        semantic_changed=semantic,
        applied_edits=tuple(applied),
        unapplied_edits=tuple(unapplied),
    )


def _evidence_kwargs(snapshot: object) -> dict[str, Any]:
    """Map a ``draft_research`` evidence snapshot onto ``insert_evidence``.

    Read attribute-by-attribute rather than ``asdict``/``model_dump`` so the
    pipeline stays compatible with either a dataclass or a Pydantic model and
    never forwards a field ``insert_evidence`` does not accept.
    """
    required = ("label", "source_kind", "title", "passage", "source_content_sha256")
    optional = (
        "draft_input_id",
        "file_id",
        "wiki_page_id",
        "wiki_claim_id",
        "kms_entry_id",
        "chunk_uid",
        "page_number",
        "section",
        "retrieval_score",
        "as_of_date",
        "source_updated_at",
    )
    kwargs: dict[str, Any] = {name: getattr(snapshot, name) for name in required}
    for name in optional:
        kwargs[name] = getattr(snapshot, name, None)
    kwargs["authority"] = getattr(snapshot, "authority", None) or "unknown"
    return kwargs


def _single_source_policy(
    tier: str, *, sole_authority: bool
) -> tuple[str, bool, str]:
    """Severity/waivability for a single-source high-stakes claim (SPEC §12.5.4).

    Tiers may only tighten. ``standard`` keeps the visible ``single_source``
    warning SPEC §12.4 requires; ``high_stakes`` raises it to a waivable
    blocker so a human must attribute it explicitly; ``sensitive`` makes it
    non-waivable unless the sole source is the primary official authority for
    that exact proposition, which is the one carve-out the spec allows.

    An unknown tier is treated as the strictest, so a future tier cannot
    silently downgrade a known defect.
    """
    if tier == "standard":
        return "warning", True, "standard tier: visible warning"
    if tier == "high_stakes":
        return (
            "blocker",
            True,
            "high_stakes tier: waivable with explicit attribution and reason",
        )
    if sole_authority:
        return (
            "blocker",
            True,
            "sensitive tier: sole source is the primary authority for this claim",
        )
    return "blocker", False, "sensitive tier: corroboration required"


def _canonical_source_sha256_for(
    conn: "sqlite3.Connection",
    kwargs: dict[str, Any],
    *,
    draft_id: int,
    vault_id: int,
) -> Optional[str]:
    """Resolve the canonical whole-source hash for a pending evidence insert.

    ``draft_evidence_freshness.canonical_source_sha256`` takes a
    :class:`DraftEvidenceIdentity`, which normally comes from a persisted row.
    Here the row does not exist yet, so build the same projection from the
    insert kwargs. ``draft_id``/``vault_id`` MUST be the real values: the
    resolvers scope every lookup to the draft's vault, so a placeholder would
    resolve nothing and silently leave the passage hash in place. Only
    ``id``/``job_id`` are unused placeholders.

    Returns ``None`` when the source cannot be resolved, which the caller
    treats as "keep the snapshot value" rather than "changed" — deciding
    changed-versus-missing is
    :func:`draft_evidence_freshness.check_evidence_freshness`'s job.
    """
    from app.services.draft_evidence_freshness import canonical_source_sha256
    from app.services.draft_store import DraftEvidenceIdentity

    try:
        identity = DraftEvidenceIdentity(
            id=0,
            job_id=0,
            draft_id=draft_id,
            vault_id=vault_id,
            label=str(kwargs.get("label") or ""),
            source_kind=str(kwargs.get("source_kind") or ""),
            draft_input_id=kwargs.get("draft_input_id"),
            file_id=kwargs.get("file_id"),
            wiki_page_id=kwargs.get("wiki_page_id"),
            wiki_claim_id=kwargs.get("wiki_claim_id"),
            kms_entry_id=kwargs.get("kms_entry_id"),
            source_content_sha256=str(kwargs.get("source_content_sha256") or ""),
            source_updated_at=kwargs.get("source_updated_at"),
            source_deleted_at=None,
        )
        return canonical_source_sha256(conn, identity)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "draft compile: canonical source hash unresolved (%s)", type(exc).__name__
        )
        return None


def _load_research_runner() -> Callable[..., Awaitable[Any]]:
    """Resolve ``draft_research.run_research`` lazily.

    Imported at call time, not module import time, so this orchestrator loads
    (and lints) independently of its sibling module, and so tests can replace
    the resolver with a deterministic fake.
    """
    from app.services.draft_research import run_research

    return run_research


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


@dataclass
class _StageOutcome:
    """What a stage produced, plus whether it was reused from a checkpoint."""

    artifact_json: str
    artifact_sha256: str
    reused: bool


class _CompileRun:
    """One compile job, start to finish.

    Connection discipline: every method whose name starts with ``_db_`` is
    synchronous, opens exactly one pooled connection, commits, and releases it
    before returning. None of them contain an ``await``, and no connection
    object is ever assigned to ``self`` — so no connection can be alive across
    an ``await`` in the async stage code, which reaches the database only
    through ``asyncio.to_thread(self._db_*)`` (SPEC §10.1 item 3).
    """

    def __init__(
        self, *, pool: "SQLiteConnectionPool", deps: PipelineDeps, ctx: CompileContext
    ) -> None:
        self._pool = pool
        self._deps = deps
        self._ctx = ctx
        # DRAFT-011: a recovered job row resumes its persisted model-call
        # consumption rather than starting from zero.
        self._budget = _Budget(
            deadline=ctx.deadline,
            max_model_calls=ctx.max_model_calls,
            model_calls=ctx.resumed_model_calls,
        )
        self._attempts: dict[str, int] = {}
        self._checkpoints: dict[str, "DraftStageRecord"] = {}
        # Issue #571: whether the injected complete callable accepts the
        # optional response_format keyword (production _default_complete
        # does; strict test doubles without it keep the pre-#571 shape and
        # silently skip the provider-side schema constraint).
        self._complete_takes_response_format = _accepts_response_format(
            deps.complete
        )
        # Cross-stage state, all plain Python values.
        self._manifest: Optional[IntakeManifest] = None
        self._packet: Optional[ResearchPacket] = None
        self._evidence_ids: dict[str, int] = {}
        self._evidence_passages: dict[str, str] = {}
        #: label -> snapshotted authority, for the SPEC §12.5.4 sensitive-tier
        #: sole-source carve-out.
        self._evidence_authorities: dict[str, str] = {}
        #: stage -> the input hash most recently computed for it, so a failed
        #: stage row can record the input it was actually working from.
        self._last_stage_input_sha: dict[str, str] = {}
        self._outline: Optional[OutlineArtifact] = None
        self._draft_artifact: Optional[DraftArtifact] = None
        self._candidate: str = ""
        self._fact_report: Optional[FactReport] = None
        self._fact_candidate_sha256: Optional[str] = None
        self._claims: list[_ClaimRow] = []
        self._findings: list[_PendingFinding] = []
        self._correction_loops: int = 0
        #: Rendered Fact feedback for the correction-loop desk prompts
        #: (SPEC §11.8); empty on the first pass.
        self._correction_feedback: str = ""
        #: Job-scoped claim-retrieval cache (SPEC §11.8 validated cache hits).
        self._claim_retrieval_cache: dict[str, RetrievalAudit] = {}
        self._source_snapshot_sha256: str = ""
        #: Issue #1149: the stage currently executing (stamps per-call
        #: telemetry), its collected ProviderCallRecords, and the stage-row
        #: id opened at stage entry (completed by _persist_stage_raw, closed
        #: by the failure path — one row per attempt, never orphaned).
        self._current_stage: str = ""
        self._stage_calls: list[ProviderCallRecord] = []
        # First-entry ledger marks for re-entrant stages (the Fact desk is
        # re-entered by the correction loop while its single row stays open);
        # a fresh mark there would hide the first pass's paid calls.
        self._call_marks: dict[str, int] = {}
        # Stage-row opens whose worker thread has not finished yet (a
        # cancellation can race them; the terminal settle waits them out).
        self._open_tasks: dict[str, "asyncio.Future"] = {}
        # Set by the first terminal settle: in-flight row opens completing
        # afterwards settle their own row via the late-open callback, with
        # the run's actual terminal code (not a guessed cancellation).
        self._terminal: bool = False
        self._terminal_code: str = CODE_JOB_CANCELLED
        self._open_rows: dict[str, int] = {}

    # -- retrieval egress policy -----------------------------------------

    def _retrieval_egress_engine(self) -> Any:
        """Return the bound retrieval engine, if the dependency is a method."""
        return getattr(self._deps.retrieve_sources, "__self__", None)

    async def _retrieval_egress_origins(
        self, engine: Any
    ) -> tuple[list[str], Any | None]:
        """Resolve retrieval origins and capture the request's embed config."""
        from app.services.llm_client import LLMError

        origins: list[str] = []
        pinned_config = None
        try:
            aux_url = engine.aux_llm_client.base_url
        except LLMError:
            # An unconfigured auxiliary lane means query rewrite cannot egress.
            pass
        else:
            origins.append(aux_url)

        embedding_service = engine.embedding_service
        capture_config = getattr(embedding_service, "capture_request_config", None)
        if capture_config is None:
            # Fail closed: a service without the capture seam cannot prove the
            # destination its embeds will target, so retrieval must never
            # proceed unpinned (#1443).
            raise CompileFailure(
                CODE_RETRIEVAL_UNAVAILABLE,
                retryable=False,
                message="embedding service does not expose the capture seam",
            )
        try:
            pinned_config = await capture_config()
        except Exception:
            # A capture-side failure is a fail-closed condition, never a
            # license to delegate unpinned (the config could become
            # resolvable — and unauthorized — before the embed).
            pinned_config = None
        if pinned_config is None:
            raise CompileFailure(
                CODE_RETRIEVAL_UNAVAILABLE,
                retryable=False,
                message="embedding destination could not be resolved for retrieval",
            )
        origins.append(pinned_config.url)

        reranking_service = getattr(engine, "reranking_service", None)
        if (
            getattr(engine, "reranking_enabled", False)
            and reranking_service
            and getattr(reranking_service, "reranker_url", "")
        ):
            origins.append(reranking_service.reranker_url)

        return list(dict.fromkeys(url for url in origins if url)), pinned_config

    async def _assert_retrieval_egress_allowed(self, engine: Any) -> Any | None:
        """Authorize retrieval destinations without blocking the event loop."""
        origins, pinned_config = await self._retrieval_egress_origins(engine)
        for url in origins:
            await asyncio.to_thread(
                assert_provider_allowed, url, sensitive=self._ctx.sensitive
            )
        return pinned_config

    async def _retrieve_sources_gated(self, *args: Any, **kwargs: Any) -> Any:
        """Gate engine-backed retrieval and preserve its result unchanged."""
        engine = self._retrieval_egress_engine()
        if engine is None:
            return await self._deps.retrieve_sources(*args, **kwargs)
        pinned_config = await self._assert_retrieval_egress_allowed(engine)
        from app.services.egress_guard import (
            reset_egress_authorizer,
            set_egress_authorizer,
        )
        from app.services.embeddings import _pinned_request_config

        async def authorize_request_url(url: str) -> None:
            await asyncio.to_thread(
                assert_provider_allowed, url, sensitive=self._ctx.sensitive
            )

        pin_token = _pinned_request_config.set(pinned_config) if pinned_config else None
        authorizer_token = set_egress_authorizer(authorize_request_url)
        try:
            return await self._deps.retrieve_sources(*args, **kwargs)
        finally:
            reset_egress_authorizer(authorizer_token)
            if pin_token is not None:
                _pinned_request_config.reset(pin_token)

    # -- entry ------------------------------------------------------------

    async def execute(self) -> None:
        """Walk :data:`COMPILE_STAGE_ORDER` in order. No model picks the path."""
        await asyncio.to_thread(self._db_load_checkpoints)
        for stage in COMPILE_STAGE_ORDER:
            self._check_deadline()
            await self._check_cancel()
            self._current_stage = stage
            self._stage_calls = []
            await asyncio.to_thread(self._db_set_active_stage, stage)
            self._notify("stage_started", stage=stage)
            await self._run_stage(stage)

    async def _run_stage(self, stage: str) -> None:
        handlers: dict[str, Callable[[], Awaitable[None]]] = {
            "intake": self._stage_intake,
            "research": self._stage_research,
            "outline": self._stage_outline,
            "draft": self._stage_draft,
            "lint": self._stage_lint,
            "copy": self._stage_copy_first_pass,
            "standards": self._stage_standards_first_pass,
            "fact": self._stage_fact_loop,
            "assemble": self._stage_assemble,
        }
        try:
            await handlers[stage]()
        except BaseException as exc:
            # Issue #1149 (feedback round): EVERY row opened at stage entry
            # — the stage's own AND any nested desk row from the correction
            # loop — is settled on every terminal path. The prior arms
            # covered only _CompileCancelled and CompileFailure for the
            # OUTER stage name, so a raw ProviderPolicyError, a generic
            # exception, an outer task-cancel, or a nested Copy/Standards
            # failure left rows stuck "running" on a terminal job (the
            # recovery sweeps only scan jobs that are still running, so the
            # orphan was permanent). The in-flight RESULT is still discarded
            # entirely; only the attempt rows survive.
            if isinstance(exc, (_CompileCancelled, asyncio.CancelledError)):
                code = CODE_JOB_CANCELLED
            else:
                code = getattr(exc, "code", None) or CODE_INTERNAL_ERROR
            await self._settle_open_rows(str(code))
            raise

    # -- budgets, cancellation, checkpoints --------------------------------

    def _check_deadline(self) -> None:
        if self._deps.now() >= self._budget.deadline:
            raise CompileFailure(
                CODE_JOB_TIMEOUT,
                retryable=False,
                message="compile job exceeded its wall-clock budget",
            )

    def _remaining_wall_clock(self) -> float:
        """Seconds of wall-clock budget left, clamped at zero.

        Issue #516 DRAFT-013: this is the bound handed to ``asyncio.wait_for``
        around in-flight provider/retrieval awaits. The cooperative deadline
        gate above only runs between awaits, so without it a never-returning
        call suspends the coroutine past every later check; with it, the
        spent-budget timeout settles the job instead. The clamp makes an
        already-past deadline fire the bound immediately.
        """
        return max((self._budget.deadline - self._deps.now()).total_seconds(), 0.0)

    def _check_model_call_budget(self) -> None:
        if self._budget.model_calls >= self._budget.max_model_calls:
            raise CompileFailure(
                CODE_MODEL_CALL_BUDGET_EXCEEDED,
                retryable=False,
                message="compile job exceeded its model-call budget",
            )

    async def _check_cancel(self) -> None:
        if await asyncio.to_thread(self._db_cancel_requested):
            raise _CompileCancelled()

    async def _open_stage_row(self, stage: str, input_sha256: str) -> None:
        """Open this stage attempt's row BEFORE the work runs (issue #1149).

        The row is opened when the stage starts computing (after its
        checkpoint-reuse check, so a reused stage never writes a row) and is
        completed by ``_persist_stage_raw`` or closed as failed by
        ``_db_record_stage_failure`` — the SAME row, so ``started_at`` is a
        true stage start and a parked model call leaves a live ``running``
        row. The row's telemetry window is also opened here: every stage
        attempt owns exactly the provider calls paid after its own open
        (issue #1150 feedback round 3 — no row inherits another row's
        calls).
        """
        if stage in self._open_rows:  # pragma: no cover - defensive
            return
        # Minimally-constructed run objects (the guard contracts exercise
        # stage entry without a full __init__ — e.g. the outline-mode and
        # empty-candidate guard tests) must not crash on the round-scoped
        # state; backfill the same defaults __init__ uses.
        for _attr, _default in (
            ("_call_marks", {}),
            ("_open_tasks", {}),
            ("_terminal", False),
            ("_terminal_code", CODE_JOB_CANCELLED),
        ):
            if not hasattr(self, _attr):
                setattr(self, _attr, _default)
        self._call_marks[stage] = len(getattr(self, "_stage_calls", []))
        # The open runs on a worker thread that a cancellation cannot stop:
        # completion signaling is tied to the THREAD's own completion — the
        # thread enqueues the late-check onto the loop when it has actually
        # registered the row — so an asyncio-side cancellation of the open
        # task (loop shutdown, a dropped await) can never orphan the row
        # (issue #1149 feedback rounds 4-7).
        loop = asyncio.get_running_loop()

        def _thread_open() -> None:
            self._db_open_stage_row(stage, input_sha256)
            try:
                loop.call_soon_threadsafe(_late_check)
            except RuntimeError:
                # The loop is already closed (application teardown): the
                # job itself is handled by the startup recovery sweep.
                logger.warning(
                    "draft compile: stage-row open completed after loop "
                    "close (job_id=%s stage=%s)",
                    getattr(self, "_ctx", None) and getattr(self._ctx, "job_id", "?"),
                    stage,
                )

        def _late_check() -> None:
            self._open_tasks.pop(stage, None)
            # If the terminal settle already passed while this open was in
            # flight (timeout, or a second cancellation during the wait),
            # the late-registered row settles itself here instead of
            # orphaning (issue #1149 feedback round 6).
            if self._terminal and self._open_rows.get(stage) is not None:
                asyncio.ensure_future(self._settle_single_row(stage))

        open_task = asyncio.ensure_future(asyncio.to_thread(_thread_open))
        self._open_tasks[stage] = open_task
        open_task.add_done_callback(
            lambda _task: self._open_tasks.pop(stage, None)
        )
        try:
            await asyncio.shield(open_task)
        except asyncio.CancelledError:
            # The caller's cancellation must not cancel the open itself:
            # the thread still finishes and registers the row, which the
            # terminal settle waits out below (or the late-settle callback
            # closes it).
            raise
        except Exception:
            logger.warning(
                "draft compile: could not open stage row (job_id=%s stage=%s)",
                getattr(self, "_ctx", None) and getattr(self._ctx, "job_id", "?"),
                stage,
                exc_info=True,
            )

    async def _settle_claimed_row(self, stage: str, code: str) -> bool:
        """Claim one open row and settle it; ``True`` when the row was claimed.

        The claim is the dict pop itself — atomic on the event loop — so the
        terminal pass and the late-open callback can never settle the same
        row twice (issue #1149 feedback round 7). A failed write restores
        the row so a later settle path can retry it.
        """
        row_id = self._open_rows.pop(stage, None)
        if row_id is None:
            return False
        # Each row settles with ITS OWN attempt's telemetry: the segment of
        # the job ledger paid after that row's open — never another stage's
        # (or an earlier attempt's) calls.
        records = self._stage_segment(stage, self._call_marks.get(stage, 0))
        inputs, outputs = self._stage_token_totals(records)
        try:
            await asyncio.to_thread(
                self._db_settle_row, row_id, code, inputs, outputs, records
            )
            return True
        except DraftConflictError:
            # First terminal writer wins: the stage's own success write
            # raced the settle and committed first, so the row is ALREADY
            # terminal (completed) — the truthful outcome. Leave it; do not
            # restore it for another futile retry (issue #1150 feedback
            # round 18).
            return True
        except BaseException:
            # Ownership survives ANY interruption (including cancellation):
            # the row returns to the open set so a later settle path can
            # retry it.
            self._open_rows[stage] = row_id
            raise

    async def _settle_single_row(self, stage: str) -> None:
        """Settle ONE open row (the late-open completion path)."""
        try:
            await self._settle_claimed_row(stage, self._terminal_code)
        except Exception:
            logger.warning(
                "draft compile: could not settle late stage row "
                "(job_id=%s stage=%s)",
                getattr(self, "_ctx", None) and getattr(self._ctx, "job_id", "?"),
                stage,
                exc_info=True,
            )

    async def _settle_open_rows(self, code: str) -> None:
        """Settle every row left open for this run (issue #1149 feedback).

        Runs on any terminal path out of a stage handler. Each open row is
        closed as ``failed`` carrying ``code`` (``job_cancelled`` on the
        cancellation paths); the in-DICT entry is popped only after the
        write succeeds so a failed settle is retried by the next path that
        touches the row.
        """
        self._terminal = True
        self._terminal_code = code
        # The pass must leave NO open row stranded by a single interruption,
        # and must never reroute the run's persisted verdict: in-flight row
        # opens are waited out first (bounded; a slow open that misses the
        # window self-settles via the thread-tied late-check callback
        # above), an interrupted row is restored by the claim helper and one
        # retry pass re-settles everything still open, and a captured
        # cancellation propagates only when doing so cannot change the
        # persisted verdict — for a cancellation verdict (issue #1149
        # feedback rounds 9-12). A persistent DB-write failure across both
        # passes leaves the row open, logged: recovery of such rows is a
        # disclosed residual, not an in-process guarantee.
        interrupted: Optional[asyncio.CancelledError] = None
        if self._open_tasks:
            try:
                await asyncio.shield(
                    asyncio.wait(list(self._open_tasks.values()), timeout=5.0)
                )
            except asyncio.CancelledError as exc:
                interrupted = interrupted or exc
        for _attempt in range(2):
            for stage in list(self._open_rows):
                try:
                    await self._settle_claimed_row(stage, code)
                except asyncio.CancelledError as exc:
                    interrupted = interrupted or exc
                except Exception:
                    logger.warning(
                        "draft compile: could not settle open stage row "
                        "(job_id=%s stage=%s)",
                        getattr(self._ctx, "job_id", "?"),
                        stage,
                        exc_info=True,
                    )
            if not self._open_rows:
                break
            if _attempt == 0:
                continue
        if interrupted is not None and code == CODE_JOB_CANCELLED:
            # The run's verdict was already a cancellation: propagating the
            # freshest cancellation leaves the persisted verdict unchanged
            # (the outer handler persists cancelled either way).
            raise interrupted
        # A FAILURE verdict is never rerouted by a late cancellation: the
        # task ends with the failure so run_compile persists the true
        # verdict (a CancelledError here would flip the job to cancelled).
        # The cancellation's work-stoppage effect is already complete — the
        # pass finished and the task terminates immediately after this
        # return; the residual (a pending cancel request superseded by the
        # failure verdict) is bounded and disclosed. Everything settled, or
        # the caller's own terminal exception propagates from the stage
        # handler.

    def _db_settle_row(
        self, row_id: int, code: str, input_tokens: Optional[int],
        output_tokens: Optional[int],
        records: Optional[Sequence[ProviderCallRecord]] = None,
    ) -> None:
        ledger = list(records) if records is not None else self._stage_calls
        with self._pool.connection() as conn:
            DraftStore(conn).record_stage_failure(
                stage_row_id=row_id,
                error_code=code,
                error_message="stage attempt did not complete",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                artifact_json=canonical_json(
                    {"provider_calls": [json.loads(call.model_dump_json())
                                        for call in ledger]}
                ),
            )

    def _db_open_stage_row(self, stage: str, input_sha256: str) -> None:
        with self._pool.connection() as conn:
            store = DraftStore(conn)
            row_id = store.record_stage_start(
                job_id=self._ctx.job_id,
                stage=stage,
                attempt=self._next_attempt(stage),
                input_sha256=input_sha256,
            )
        self._open_rows[stage] = row_id

    def _stage_token_totals(
        self, records: Optional[Sequence[ProviderCallRecord]] = None,
    ) -> tuple[Optional[int], Optional[int]]:
        """Aggregate the stage's provider-call tokens (None when unknown)."""
        rows = list(records) if records is not None else self._stage_calls
        inputs = [r.input_tokens for r in rows if r.input_tokens is not None]
        outputs = [r.output_tokens for r in rows if r.output_tokens is not None]
        return (sum(inputs) if inputs else None, sum(outputs) if outputs else None)

    def _stamp_provider_calls(
        self,
        artifact: Any,
        *,
        records: Optional[Sequence[ProviderCallRecord]] = None,
    ) -> Any:
        """Forward the stage's collected call records onto its artifact.

        Stamps only when this run actually collected calls: a reused
        checkpoint re-persisted after re-stamping keeps the ledger of the
        calls that PRODUCED it (a reuse runs no model calls to replace it
        with), and deterministic stages without model calls need no ledger.
        ``records`` narrows the ledger to one stage's own window (the nested
        desks run inside the Fact stage's window — issue #1149 feedback
        round 2). The stamped bytes are also what downstream stage-input
        hashes embed, so the in-memory artifact and the persisted row must
        agree exactly or a retry could never inherit (issue #1149 F9).
        """
        ledger = list(records) if records is not None else self._stage_calls
        if (
            ledger
            and isinstance(artifact, BaseModel)
            and "provider_calls" in type(artifact).model_fields
        ):
            return artifact.model_copy(update={"provider_calls": ledger})
        return artifact

    def _stage_segment(self, stage: str, start: int) -> list[ProviderCallRecord]:
        """This stage's OWN call records inside ``[start:]`` of the job ledger.

        The nested correction-loop desks share the Fact stage's wall-clock
        window; filtering by the record's stage keeps each row's ledger
        attributed to the desk that actually paid it.
        """
        return [r for r in self._stage_calls[start:] if r.stage == stage]

    def _next_attempt(self, stage: str) -> int:
        attempt = self._attempts.get(stage, 0) + 1
        self._attempts[stage] = attempt
        return attempt

    def _reusable(self, stage: str, input_sha256: str) -> Optional["DraftStageRecord"]:
        """Return a checkpoint only when *everything* matches (SPEC §10.1.6).

        ``resume_allowed`` already gates the compile fingerprint, prompt bundle
        and source snapshot for the whole job; ``input_sha256`` then gates this
        specific stage, and because a stage's input hash folds in every
        upstream artifact hash, one re-run invalidates the whole downstream
        chain automatically. The artifact is additionally re-hashed here, so a
        row whose stored hash drifted from its stored JSON is never trusted.
        """
        # Remember the hash so a failure can be attributed to the exact stage
        # input it was computed from (see _run_stage's failure recorder).
        self._last_stage_input_sha[stage] = input_sha256
        if not self._ctx.resume_allowed:
            return None
        record = self._checkpoints.get(stage)
        if record is None or record.status != "completed":
            return None
        if record.input_sha256 != input_sha256:
            return None
        if record.artifact_sha256 != sha256_text(record.artifact_json):
            return None
        if record.content_md is not None and record.candidate_sha256 != sha256_text(
            record.content_md
        ):
            return None
        return record

    # -- model calls -------------------------------------------------------

    async def _call_model(
        self,
        *,
        stage: str,
        prompt: PromptDefinition,
        render: dict[str, Any],
        output_model: type[BaseModel],
    ) -> tuple[BaseModel, ModelCallAudit]:
        """One structured model call, with exactly one repair attempt.

        Order of gates on every call, without exception:
        deadline -> model-call budget -> cancellation -> provider allowlist ->
        call -> cancellation again (discarding an in-flight result) -> parse ->
        Pydantic validate. A validation failure buys exactly one repair call,
        which passes the schema error but never hidden reasoning (SPEC §14.3).
        """
        rendered = prompt.render(**render)
        stage_schema = _stage_json_schema(stage, output_model)
        call_started = time.perf_counter()
        raw = await self._provider_call(prompt, rendered, stage_schema)
        try:
            payload = _extract_json_object(raw)
            model = output_model.model_validate(payload)
        except (ValueError, ValidationError) as first_error:
            repair = (
                f"{rendered}\n\nREPAIR REQUEST: your previous response was not "
                f"valid for the required schema. Validation error:\n"
                f"{type(first_error).__name__}: {first_error}\n"
                "Return ONLY a corrected JSON object matching the schema above. "
                "Do not explain, and do not include any reasoning."
            )
            raw = await self._provider_call(
                prompt, repair, stage_schema, attempt_kind="repair"
            )
            try:
                payload = _extract_json_object(raw)
                model = output_model.model_validate(payload)
            except (ValueError, ValidationError) as second_error:
                logger.warning(
                    "draft compile: stage %s produced invalid structured output "
                    "twice (%s)",
                    stage,
                    type(second_error).__name__,
                )
                raise CompileFailure(
                    CODE_INVALID_STAGE_OUTPUT,
                    retryable=False,
                    message=f"stage {stage} returned invalid structured output twice",
                ) from None
        audit = ModelCallAudit(
            prompt_id=prompt.prompt_id,
            prompt_version=prompt.version,
            prompt_sha256=prompt.sha256,
            duration_ms=(time.perf_counter() - call_started) * 1000.0,
            # The MODEL NAME, never the endpoint. This artifact is returned
            # verbatim to any draft owner with vault read via
            # GET /drafts/{id}/jobs/{job_id}/stages, and SPEC §9.2 forbids
            # returning a raw endpoint to non-admin clients. Storing the base
            # URL here disclosed the internal model host and port to every
            # ordinary user, and put a URL in a field named "model".
            model=_provider_model_name(prompt.logical_mode),
            temperature=prompt.temperature,
            output_sha256=sha256_text(raw or ""),
        )
        return model, audit

    async def _provider_call(
        self,
        prompt: PromptDefinition,
        rendered: str,
        response_format: Optional[Dict[str, Any]] = None,
        *,
        attempt_kind: str = "primary",
    ) -> str:
        """Guarded provider invocation with bounded transient auto-retry.

        Issue #1149: this is the ONE seam every model-backed call flows
        through (structured stages, the research desk, repair passes), so it
        owns the per-call telemetry ledger (wall-clock duration and token
        counts carried on :class:`CompletionResult` when the completion
        exposes them; failed attempts recorded too). Rendered prompts are
        NEVER logged in any form — SPEC §9.2 forbids logging raw input text,
        evidence passages or complete prompts at every level; only
        content-free identifiers (stage, hash, length) are logged.
        """
        stage = self._current_stage
        logger.debug(
            "draft compile: stage %s rendered prompt (sha256 %s, %d chars)",
            stage,
            hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
            len(rendered),
        )
        result: Any = None
        attempt = 0
        while True:
            self._check_deadline()
            self._check_model_call_budget()
            await self._check_cancel()

            base_url = _provider_base_url(prompt.logical_mode)
            # SPEC §9.2: require draft_room_enabled before enqueue AND before
            # EACH model call. Checking it only at the route meant disabling
            # the feature stopped new requests while in-flight compiles kept
            # shipping manuscript text and vault passages to the provider.
            if not settings.draft_room_enabled:
                raise CompileFailure(
                    CODE_DRAFT_ROOM_DISABLED,
                    retryable=False,
                    message="draft room was disabled mid-job",
                )
            # SPEC §9.2 / issue §6 law 13: the allowlist is re-checked before
            # EVERY call, so a mid-job policy revocation is honored.
            # Issue #1289: the gate reaches DNS (`assert_url_safe` ->
            # `getaddrinfo`), so it runs on a worker thread; a slow resolver
            # must never stall the event loop for the other requests.
            await asyncio.to_thread(
                assert_provider_allowed, base_url, sensitive=self._ctx.sensitive
            )

            self._budget.model_calls += 1
            kind = "transient_retry" if attempt else attempt_kind
            started = time.perf_counter()
            try:
                result = await self._complete_bounded(prompt, rendered, response_format)
                raw, record = self._teardown_call_record(
                    stage, kind, started, result
                )
            except ProviderPolicyError as exc:
                # Never auto-retried: policy is a decision, not a fault. The
                # attempt still cost budget + wall clock — record it.
                self._record_provider_call(
                    ProviderCallRecord(
                        stage=stage,
                        attempt_kind=kind,
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                    )
                )
                raise CompileFailure(
                    exc.code, retryable=False, message="provider policy rejected the call"
                ) from None
            except (_CompileCancelled, CompileFailure):
                # Escape the generic transient handler: cancellation and the
                # wall-clock settlement carry their own terminal verdict and
                # must never be masked as provider_unavailable. The paid
                # attempt is recorded on the way out (issue #1149 feedback
                # round 2: these terminal paths used to bypass the ledger).
                self._record_provider_call(
                    ProviderCallRecord(
                        stage=stage,
                        attempt_kind=kind,
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                    )
                )
                raise
            except asyncio.CancelledError:
                # Raw task cancellation mid-call (the DB-driven cancel
                # surfaces as _CompileCancelled above): the attempt already
                # spent budget + wall clock — record it, then let the
                # cancellation propagate to the stage wrapper that settles
                # the open rows.
                self._record_provider_call(
                    ProviderCallRecord(
                        stage=stage,
                        attempt_kind=kind,
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                    )
                )
                raise
            except Exception as exc:
                duration_ms = (time.perf_counter() - started) * 1000.0
                if not _is_transient(exc) or attempt >= self._ctx.transient_retry_limit:
                    logger.warning(
                        "draft compile: provider call failed (%s)", type(exc).__name__
                    )
                    # The failed attempt is still a provider call the job
                    # paid for (budget + wall clock): record it before the
                    # terminal failure.
                    self._record_provider_call(
                        ProviderCallRecord(
                            stage=stage,
                            attempt_kind=kind,
                            duration_ms=duration_ms,
                        )
                    )
                    raise CompileFailure(
                        CODE_PROVIDER_UNAVAILABLE,
                        retryable=False,
                        message="provider call failed after bounded retries",
                    ) from None
                attempt += 1
                self._record_provider_call(
                    ProviderCallRecord(
                        stage=stage,
                        attempt_kind=kind,
                        duration_ms=duration_ms,
                    )
                )
                await asyncio.sleep(_backoff_seconds(attempt))
                continue

            # The paid call is recorded BEFORE the post-call cancellation
            # check: discarding the OUTPUT on cancellation (SPEC §10.2) must
            # not discard the telemetry for budget the job already spent.
            self._record_provider_call(record)
            await self._check_cancel()
            await asyncio.to_thread(self._db_bump_model_calls, self._budget.model_calls)
            return raw

    def _teardown_call_record(
        self, stage: str, attempt_kind: str, started: float, result: Any
    ) -> tuple[str, ProviderCallRecord]:
        """Split a completion into its text + telemetry record (issue #1149).

        Accepts a plain ``str`` (injected fakes, or a provider whose client
        exposes no usage) as a degraded result — the record then honestly
        reports ``token_source="unavailable"`` instead of fabricating counts.
        """
        duration_ms = (time.perf_counter() - started) * 1000.0
        if isinstance(result, CompletionResult):
            has_prompt = result.prompt_tokens is not None
            has_completion = result.completion_tokens is not None
            # Provenance is computed inline (never a bare string literal
            # assigned to a token-named local): "provider" when both counts
            # travelled, "mixed" when only one did, "unavailable" when the
            # seam exposed no usage at all — never fabricated.
            record = ProviderCallRecord(
                stage=stage,
                attempt_kind=attempt_kind,
                duration_ms=duration_ms,
                input_tokens=result.prompt_tokens,
                output_tokens=result.completion_tokens,
                token_source=(
                    result.token_source
                    if (has_prompt and has_completion)
                    else ("mixed" if (has_prompt or has_completion) else "unavailable")
                ),
            )
            return result.text, record
        record = ProviderCallRecord(
            stage=stage,
            attempt_kind=attempt_kind,
            duration_ms=duration_ms,
        )
        return result, record

    def _record_provider_call(self, record: ProviderCallRecord) -> None:
        self._stage_calls.append(record)

    async def _complete_bounded(
        self,
        prompt: PromptDefinition,
        rendered: str,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> str:
        """One provider call bounded by the remaining wall-clock budget.

        Issue #516 DRAFT-013: ``asyncio.wait_for`` bounds the in-flight await
        so a never-returning provider call cannot suspend the coroutine past
        every cooperative deadline check; provider client timeouts remain
        additional outer limits.

        A timeout fired while budget still remained is a provider-internal
        timeout and re-raises, keeping its ordinary transient classification
        in ``_provider_call``'s retry handler. A timeout at the deadline
        settles the stable, non-retryable ``job_timeout``. Either way the call
        was issued, so the budget increment taken before it stands — a
        timed-out call is charged, never refunded.
        """
        call_kwargs: dict[str, Any] = {
            "logical_mode": prompt.logical_mode,
            "temperature": prompt.temperature,
            "sensitive": self._ctx.sensitive,
        }
        if response_format is not None and self._complete_takes_response_format:
            call_kwargs["response_format"] = response_format
        try:
            return await asyncio.wait_for(
                self._deps.complete(
                    rendered,
                    **call_kwargs,
                ),
                timeout=self._remaining_wall_clock(),
            )
        except asyncio.TimeoutError:
            if self._deps.now() >= self._budget.deadline:
                raise CompileFailure(
                    CODE_JOB_TIMEOUT,
                    retryable=False,
                    message="compile job exceeded its wall-clock budget",
                ) from None
            raise

    # -- stage 0: intake ---------------------------------------------------

    async def _stage_intake(self) -> None:
        """Validate preconditions and snapshot the input manifest (SPEC §11.1)."""
        ctx = self._ctx
        input_sha = _stage_input_hash(
            "intake",
            ctx,
            {
                "inputs": [
                    [i.input_id, i.raw_sha256, i.parsed_sha256] for i in ctx.inputs
                ]
            },
        )
        reused = self._reusable("intake", input_sha)
        if reused is not None:
            manifest = _load_checkpoint(IntakeManifest, reused)
            if manifest is not None:
                self._manifest = manifest  # type: ignore[assignment]
                return

        await self._open_stage_row("intake", input_sha)

        try:
            brief = json.loads(ctx.brief_json or "{}")
        except (TypeError, ValueError):
            raise CompileFailure(
                CODE_BRIEF_CONTRACT_FAILED, retryable=False
            ) from None
        required = {
            "piece_type",
            "audience",
            "purpose",
            "target_words",
            "transformation_strength",
        }
        if not isinstance(brief, dict) or not required.issubset(brief):
            raise CompileFailure(CODE_BRIEF_CONTRACT_FAILED, retryable=False)

        if not ctx.inputs:
            raise CompileFailure(CODE_INPUTS_NOT_READY, retryable=False)
        if ctx.mode == "rewrite" and not ctx.manuscript_inputs:
            raise CompileFailure(CODE_MANUSCRIPT_REQUIRED, retryable=False)
        if len(ctx.inputs) > settings.draft_max_inputs:
            raise CompileFailure(CODE_INPUT_LIMIT_EXCEEDED, retryable=False)
        total_chars = sum(i.character_count for i in ctx.inputs)
        if total_chars > settings.draft_max_total_parsed_chars:
            raise CompileFailure(CODE_INPUT_LIMIT_EXCEEDED, retryable=False)

        warnings: list[str] = []
        if not any(i.role == "reference" for i in ctx.inputs):
            warnings.append("no reference input supplied")

        manifest = IntakeManifest(
            brief_hash=ctx.brief_hash,
            inputs=[
                IntakeInputRecord(
                    input_id=i.input_id,
                    role=i.role,
                    raw_sha256=i.raw_sha256,
                    parsed_sha256=i.parsed_sha256,
                    character_count=i.character_count,
                )
                for i in ctx.inputs
            ],
            warnings=warnings,
        )
        self._manifest = manifest
        await self._persist_stage("intake", input_sha, manifest)

    # -- stage 1: research -------------------------------------------------

    def _research_gate_hash(self) -> dict[str, Any]:
        """Evidence-gate semantics folded into the research input hash (F9)."""
        return {
            "evidence_dedup_version": _EVIDENCE_DEDUP_VERSION,
            "min_score": float(settings.draft_evidence_min_score),
            "min_fts_score": float(settings.draft_evidence_min_fts_score),
        }

    def _research_brief(self) -> dict[str, Any]:
        """Decode the frozen brief snapshot into the mapping Research expects.

        ``CompileContext.brief_json`` is stored as a JSON *string* so the
        compile fingerprint hashes exact bytes. ``draft_research.run_research``
        documents ``brief: dict``, and its prompt builder json-dumps the value —
        passing the raw string would emit a JSON string-of-a-string rather than
        the brief object.
        """
        return _projected_brief_dict(self._ctx)

    def _research_inputs(self) -> list[dict[str, Any]]:
        """Marshal frozen ``_InputSnapshot`` rows into Research's dict contract.

        ``draft_research`` reads its inputs through ``.get()`` (``input_id``,
        ``role``, ``text``), so the dataclass snapshots cannot be handed over
        directly. Marshalling here keeps the pinned ``run_research(brief: dict,
        inputs: Sequence[dict], ...)`` signature intact and keeps the snapshot
        immutable on this side of the seam.
        """
        return [
            {
                "input_id": snap.input_id,
                "role": snap.role,
                "authority": snap.authority,
                "as_of_date": snap.as_of_date,
                "text": snap.parsed_text,
                "locked_spans": [list(span) for span in snap.locked_spans],
            }
            for snap in self._ctx.inputs
        ]

    async def _stage_research(self) -> None:
        """Delegate to ``draft_research`` and snapshot its evidence (SPEC §11.2)."""
        ctx = self._ctx
        if self._manifest is None:  # pragma: no cover - stage order guarantees this
            raise CompileFailure(CODE_INTERNAL_ERROR, retryable=False)
        input_sha = _stage_input_hash(
            "research",
            ctx,
            {
                "manifest": _artifact_json(self._manifest),
                **self._research_gate_hash(),
            },
        )
        reused = self._reusable("research", input_sha)
        if reused is not None:
            packet = _load_checkpoint(ResearchPacket, reused)
            if packet is not None:
                self._packet = packet  # type: ignore[assignment]
                await asyncio.to_thread(self._db_load_evidence_index)
                self._source_snapshot_sha256 = self._compute_source_snapshot()
                return

        await self._open_stage_row("research", input_sha)
        run_research = _load_research_runner()
        engine = self._retrieval_egress_engine()
        try:
            if engine is not None:
                await self._assert_retrieval_egress_allowed(engine)
            outcome = await run_research(
                brief=self._research_brief(),
                inputs=self._research_inputs(),
                vault_id=ctx.vault_id,
                retrieve=self._retrieve_sources_gated,
                complete=self._research_complete,
                limit=ctx.retrieval_limit,
                retry_limit=ctx.transient_retry_limit,
            )
        except (CompileFailure, _CompileCancelled):
            raise
        except ProviderPolicyError as exc:
            raise CompileFailure(exc.code, retryable=False) from None
        except Exception as exc:
            logger.warning("draft compile: research failed (%s)", type(exc).__name__)
            raise CompileFailure(
                CODE_RETRIEVAL_UNAVAILABLE if _is_transient(exc) else CODE_INTERNAL_ERROR,
                retryable=False,
            ) from None

        blockers = tuple(getattr(outcome, "blockers", ()) or ())
        if blockers:
            raise CompileFailure(
                CODE_RESEARCH_BLOCKED,
                retryable=False,
                message="research reported a blocking gap",
            )

        packet: ResearchPacket = self._stamp_provider_calls(outcome.packet)
        self._packet = packet
        await asyncio.to_thread(
            self._db_snapshot_evidence, tuple(getattr(outcome, "evidence", ()) or ())
        )
        self._source_snapshot_sha256 = self._compute_source_snapshot()
        await self._persist_stage("research", input_sha, packet)

    async def _research_complete(self, prompt: str, **kwargs: object) -> str:
        """Budget/policy-guarded ``complete`` handed to ``draft_research``.

        Research must not be able to bypass the budget, the allowlist or the
        cancellation check by holding a raw reference to ``deps.complete``.
        ``attempt_kind`` rides kwargs from the research desk: the repair
        invocation passes "repair" (issue #1149 feedback — repair calls were
        previously labelled primary).
        """
        attempt_kind = str(kwargs.get("attempt_kind") or "primary")
        definition = PROMPTS["research"]
        # Issue #571: the research packet is schema-validated JSON
        # (draft_research parses + model_validates it), so the same schema
        # constrains the response provider-side. Issue #787: the schema the
        # model must satisfy is the narrow model-facing packet — the
        # deterministic fields (facets, evidence, digests) are recomputed by
        # the pipeline, so asking for them provider-side only manufactured
        # discarded values.
        return await self._provider_call(
            definition,
            prompt,
            response_format=_stage_json_schema(
                "research_packet", ResearchModelPacket
            ),
            attempt_kind=attempt_kind,
        )

    def _compute_source_snapshot(self) -> str:
        """Hash of the immutable evidence snapshot this job may cite.

        Part of the resume gate: if the snapshot changed, no downstream
        checkpoint may be reused.
        """
        packet = self._packet
        if packet is None:
            return ""
        return sha256_text(
            canonical_json(
                [[e.label, e.content_sha256] for e in sorted(
                    packet.evidence, key=lambda item: item.label
                )]
            )
        )

    def _evidence_registry(self) -> str:
        """Human-readable allowed-evidence registry injected into every prompt."""
        packet = self._packet
        if packet is None or not packet.evidence:
            return "(no vault evidence retrieved — source-only run)"
        return "\n".join(
            f"[{item.label}] {item.title}: {item.passage}" for item in packet.evidence
        )

    def _locked_spans_text(self) -> str:
        spans = [
            i.parsed_text[start:end]
            for i in self._ctx.inputs
            for start, end in i.locked_spans
            if 0 <= start < end <= len(i.parsed_text)
        ]
        return "\n".join(f"- {s}" for s in spans) if spans else "(none)"

    # -- stage 2: outline --------------------------------------------------

    async def _stage_outline(self) -> None:
        """Plan the sections and run the plan critic gate (SPEC §11.3)."""
        ctx = self._ctx
        if self._packet is None:  # pragma: no cover - stage order guarantees this
            raise CompileFailure(CODE_INTERNAL_ERROR, retryable=False)
        input_sha = _stage_input_hash(
            "outline",
            ctx,
            {
                "packet": sha256_text(_artifact_json(self._packet)),
                "sources": self._source_snapshot_sha256,
            },
        )
        reused = self._reusable("outline", input_sha)
        if reused is not None:
            outline_artifact = _load_checkpoint(OutlineArtifact, reused)
            if outline_artifact is not None:
                # Issue #1149: mode is the PROJECT's fact, never the model's
                # choice, so a legacy checkpoint that recorded a model-chosen
                # mode is re-stamped from the compile context and — when that
                # changed bytes — re-persisted under a new attempt, so the
                # stored artifact can never keep a model-contradictory mode.
                stamped = outline_artifact.model_copy(
                    update={"mode": ctx.mode}
                )
                _guard_outline_mode_and_sections(stamped, ctx)
                self._outline = stamped  # type: ignore[assignment]
                self._enforce_section_budget(self._outline)
                if _artifact_json(stamped) != reused.artifact_json:
                    await self._persist_stage("outline", input_sha, stamped)
                return

        await self._open_stage_row("outline", input_sha)
        definition = PROMPTS["outline"]
        outline: Optional[OutlineArtifact] = None
        # SPEC §11.3: revise at most ``draft_qa_retry_limit`` times; a
        # ``rejected`` verdict fails immediately rather than looping forever.
        for _ in range(max(settings.draft_qa_retry_limit, 0) + 1):
            model, _audit = await self._call_model(
                stage="outline",
                prompt=definition,
                render={
                    **self._render_context(_artifact_json(self._packet)),
                    "project_mode": ctx.mode,
                },
                output_model=OutlineModelOutput,
            )
            outline = OutlineArtifact(  # type: ignore[assignment]
                mode=ctx.mode,
                sections=model.sections,
                voice_rules=model.voice_rules,
                critic=model.critic,
                provider_calls=list(
                    getattr(model, "provider_calls", ()) or ()
                ),
            )
            if outline.critic.verdict == "rejected":
                raise CompileFailure(
                    CODE_OUTLINE_REJECTED,
                    retryable=False,
                    message="outline critic rejected the plan",
                )
            if outline.critic.verdict == "approved":
                break
        if outline is None:  # pragma: no cover - the loop runs at least once
            raise CompileFailure(CODE_INTERNAL_ERROR, retryable=False)
        if outline.critic.verdict != "approved":
            raise CompileFailure(
                CODE_OUTLINE_REJECTED,
                retryable=False,
                message="outline critic never approved the plan",
            )
        outline = self._stamp_provider_calls(outline)
        _guard_outline_mode_and_sections(outline, ctx)
        self._enforce_section_budget(outline)
        self._outline = outline
        await self._persist_stage("outline", input_sha, outline, prompt=definition)

    def _enforce_section_budget(self, outline: OutlineArtifact) -> None:
        if len(outline.sections) > self._ctx.max_sections:
            raise CompileFailure(
                CODE_SECTION_BUDGET_EXCEEDED,
                retryable=False,
                message="outline exceeded the section budget",
            )

    def _render_context(self, upstream: str, **extra: object) -> dict[str, Any]:
        """Placeholders every prompt template declares."""
        context: dict[str, Any] = {
            "brief": canonical_json(_projected_brief_dict(self._ctx)),
            "evidence_registry": self._evidence_registry(),
            "locked_spans": self._locked_spans_text(),
            "upstream_artifact": upstream,
            "continuity_text": "(none)",
        }
        context.update(extra)
        return context

    # -- stage 3: draft ----------------------------------------------------

    async def _stage_draft(self) -> None:
        """Generate one section at a time, in outline order (SPEC §11.4)."""
        ctx = self._ctx
        outline = self._outline
        if outline is None:  # pragma: no cover - stage order guarantees this
            raise CompileFailure(CODE_INTERNAL_ERROR, retryable=False)
        input_sha = _stage_input_hash(
            "draft",
            ctx,
            {
                "outline": sha256_text(_artifact_json(outline)),
                "sources": self._source_snapshot_sha256,
            },
        )
        reused = self._reusable("draft", input_sha)
        if reused is not None:
            draft_artifact = _load_checkpoint(DraftArtifact, reused)
            if draft_artifact is not None:
                self._draft_artifact = draft_artifact  # type: ignore[assignment]
                self._candidate = reused.content_md or ""
                return

        await self._open_stage_row("draft", input_sha)
        definition = PROMPTS["draft"]
        sections: list[DraftSection] = []
        previous_markdown = ""
        for entry in outline.sections:
            # SPEC §10.2: check cancellation between section calls.
            await self._check_cancel()
            self._check_deadline()
            section_call_start = len(self._stage_calls)
            allowed = {label for label in entry.evidence_labels}
            registry = "\n".join(
                f"[{item.label}] {item.title}: {item.passage}"
                for item in (self._packet.evidence if self._packet else [])
                if item.label in allowed
            )
            section_brief = _projected_brief_dict(ctx)
            # Trust boundary (SPEC §9.2, feedback round): heading and purpose
            # are MODEL-PRODUCED free text — they stay inside the untrusted
            # upstream_artifact block and never enter the trusted brief.
            # Evidence labels are filtered to the immutable registry.
            section_brief.update(
                {
                    "section_target_words": entry.target_words,
                    "section_evidence_labels": [
                        label
                        for label in entry.evidence_labels
                        if label in self._evidence_ids
                    ],
                }
            )
            upstream_projection = {
                "section_id": entry.section_id,
                "section_heading": entry.heading,
                "section_purpose": entry.purpose,
                "section_target_words": entry.target_words,
                "section_evidence_labels": list(entry.evidence_labels),
                "must_preserve": list(entry.must_preserve),
            }
            model, audit = await self._call_model(
                stage="draft",
                prompt=definition,
                render={
                    "brief": canonical_json(section_brief),
                    "evidence_registry": registry or "(no evidence for this section)",
                    "locked_spans": "\n".join(f"- {s}" for s in entry.must_preserve)
                    or "(none)",
                    "upstream_artifact": canonical_json(upstream_projection),
                    "continuity_text": (
                        "Continuity (already covered — do not repeat): "
                        + (_paragraph_tail(previous_markdown) or "(none)")
                    ),
                },
                output_model=DraftSection,
            )
            section: DraftSection = model  # type: ignore[assignment]
            section = section.model_copy(
                update={
                    "section_id": entry.section_id,
                    "model_call_audit": audit,
                    "provider_calls": list(
                        self._stage_calls[section_call_start:]
                    ),
                }
            )
            sections.append(section)
            previous_markdown = section.markdown

        if not sections or not ("\n".join(s.markdown or "" for s in sections)).strip():
            raise CompileFailure(
                "draft_empty",
                retryable=False,
                message="the draft stage produced no section text",
            )
        artifact = DraftArtifact(sections=sections)
        # Concatenation order is the outline order; line endings are normalized
        # exactly once, here, before the first candidate hash (SPEC §11).
        candidate = _normalize_line_endings(
            "\n\n".join(s.markdown.strip() for s in sections if s.markdown.strip())
        )
        self._draft_artifact = artifact
        self._candidate = candidate
        await self._persist_stage(
            "draft", input_sha, artifact, candidate=candidate, prompt=definition
        )

    # -- stage 4: lint -----------------------------------------------------

    def _candidate_locked_spans(self) -> list[tuple[int, int]]:
        """Resolve input-relative locked spans into candidate-relative ranges.

        Locked spans are stored as offsets into an input's parsed text, while
        lint and rewrite operate on the generated candidate. A unique intact
        input preserves its original lock offsets; otherwise a unique intact
        containing paragraph preserves the lock's relative offset. Rewritten
        or ambiguous source context retains the first exact-text match, with
        a whitespace-normalized fallback for incidental reflowing, rather
        than granting every lexical duplicate a lock. A locked
        span the candidate no longer contains simply contributes no exclusion
        here; the editing boundary enforces these resolved ranges, and a
        vanished locked span surfaces through review rather than through an
        invented offset.
        """
        spans: list[tuple[int, int]] = []
        candidate_paragraphs: dict[str, list[int]] = {}
        for _, begin, finish, _ in paragraph_spans(self._candidate):
            candidate_paragraphs.setdefault(
                self._candidate[begin:finish], []
            ).append(begin)
        for inp in self._ctx.inputs:
            input_at = self._candidate.find(inp.parsed_text)
            intact_input = (
                bool(inp.parsed_text)
                and input_at >= 0
                and self._candidate.find(inp.parsed_text, input_at + 1) < 0
            )
            source_paragraphs = paragraph_spans(inp.parsed_text)
            for start, end in inp.locked_spans:
                if not (0 <= start < end <= len(inp.parsed_text)):
                    continue
                if intact_input:
                    spans.append((input_at + start, input_at + end))
                    continue
                containing = next(
                    (
                        (begin, finish)
                        for _, begin, finish, _ in source_paragraphs
                        if begin <= start < end <= finish
                    ),
                    None,
                )
                if containing is not None:
                    begin, finish = containing
                    matches = candidate_paragraphs.get(
                        inp.parsed_text[begin:finish], []
                    )
                    if len(matches) == 1:
                        spans.append(
                            (matches[0] + start - begin, matches[0] + end - begin)
                        )
                        continue
                text = inp.parsed_text[start:end]
                at = self._candidate.find(text)
                if at >= 0:
                    spans.append((at, at + len(text)))
                    continue
                words = text.split()
                if not words:
                    continue
                pattern = re.compile(r"\s+".join(re.escape(word) for word in words))
                match = pattern.search(self._candidate)
                if match:
                    spans.append((match.start(), match.end()))
        return spans

    def _candidate_editorial_spans(self) -> list[tuple[int, int]]:
        """Resolve all text the editing desks and lint must leave intact."""
        spans = self._candidate_locked_spans()
        for entry in self._outline.sections if self._outline else ():
            for text in entry.must_preserve:
                if not text:
                    continue
                at = self._candidate.find(text)
                if at >= 0:
                    spans.append((at, at + len(text)))
                # Preserve the retained occurrence, not every unapproved copy.
                # Duplicate rules get their separate all-occurrence exemption
                # through _lint_gate_inputs()["preserve_texts"].
        try:
            brief = json.loads(self._ctx.brief_json or "{}")
        except (TypeError, ValueError):
            brief = {}
        if not isinstance(brief, dict) or brief.get("preserve_quotes", True):
            spans.extend(_protected_quote_spans(self._candidate))
        return spans

    def _lint_gate_inputs(
        self,
    ) -> dict[str, Any]:
        """The deterministic quality-gate inputs (issue #1150 F5/F9).

        Target length comes from the brief, section budgets from the approved
        outline, and the title from the draft snapshot on the compile context
        — hashed into the lint stage's input hash so a rule/version/config
        change invalidates stale lint checkpoints.
        """
        try:
            brief = json.loads(self._ctx.brief_json or "{}")
        except (TypeError, ValueError):
            brief = {}
        target = brief.get("target_words") if isinstance(brief, dict) else None
        sections = [
            SectionInput(
                section_id=entry.section_id,
                heading=entry.heading,
                budget_words=entry.target_words,
            )
            for entry in (self._outline.sections if self._outline else [])
        ]
        preserve_texts = [
            span
            for entry in (self._outline.sections if self._outline else [])
            for span in entry.must_preserve
        ]
        return {
            "target_words": int(target) if isinstance(target, (int, float)) else None,
            "sections": sections,
            "piece_title": self._ctx.title,
            "preserve_texts": preserve_texts,
        }

    async def _stage_lint(self) -> None:
        """Deterministic lint plus at most N bounded rewrites (SPEC §11.5/§13)."""
        ctx = self._ctx
        gate = self._lint_gate_inputs()
        input_sha = _stage_input_hash(
            "lint",
            ctx,
            {
                "candidate": sha256_text(self._candidate),
                "quality_rule_version": QUALITY_GATES_RULE_VERSION,
                "quality_section_floor_words": settings.draft_quality_section_floor_words,
                "gate_inputs": canonical_json(
                    {
                        "target_words": gate["target_words"],
                        "piece_title": gate["piece_title"],
                        "preserve_texts": gate["preserve_texts"],
                        "sections": [
                            [si.section_id, si.heading, si.budget_words]
                            for si in gate["sections"]
                        ],
                    }
                ),
            },
        )
        reused = self._reusable("lint", input_sha)
        if reused is not None:
            lint_report = _load_checkpoint(LintReport, reused)
            if lint_report is not None:
                self._candidate = reused.content_md or self._candidate
                self._collect_lint_findings(lint_report)  # type: ignore[arg-type]
                return

        await self._open_stage_row("lint", input_sha)
        locked = self._candidate_editorial_spans()
        report = run_deterministic_lint(
            self._candidate,
            locked_spans=locked,
            rule_version=BOILERPLATE_RULE_VERSION,
            target_words=gate["target_words"],
            sections=gate["sections"],
            piece_title=gate["piece_title"],
                preserve_texts=gate["preserve_texts"],
        )
        rewritten, applied = apply_bounded_rewrites(
            self._candidate,
            report,
            limit=settings.draft_lint_rewrite_limit,
            locked_spans=locked,
        )
        if applied:
            rewritten = _normalize_line_endings(rewritten)
            # Offsets moved with the rewrite: re-resolve the locked spans
            # against the rewritten bytes before the confirming relint.
            report = run_deterministic_lint(
                rewritten,
                locked_spans=self._candidate_locked_spans_after(rewritten),
                rule_version=BOILERPLATE_RULE_VERSION,
                target_words=gate["target_words"],
                sections=gate["sections"],
                piece_title=gate["piece_title"],
                preserve_texts=gate["preserve_texts"],
            )
            self._candidate = rewritten
        # SPEC §13.3: a residual blocker does NOT stop the pipeline — the draft
        # still lands in needs_review carrying a human-waivable finding.
        self._collect_lint_findings(report)
        await self._persist_stage("lint", input_sha, report, candidate=self._candidate)

    def _candidate_locked_spans_after(self, rewritten: str) -> list[tuple[int, int]]:
        """Editorial exclusions against a not-yet-committed candidate."""
        original = self._candidate
        self._candidate = rewritten
        try:
            return self._candidate_editorial_spans()
        finally:
            self._candidate = original

    def _collect_lint_findings(self, report: LintReport) -> None:
        self._findings = [f for f in self._findings if f.stage != "lint"]
        for finding in report.findings:
            if finding.severity != "blocker" or finding.disposition != "open":
                continue
            effective_version = finding.rule_version or report.rule_version
            self._findings.append(
                _PendingFinding(
                    stage="lint",
                    rule_id=finding.rule_id,
                    rule_version=effective_version,
                    category=(
                        "operational"
                        if finding.rule_id.startswith(("process.", "process_"))
                        else "style"
                        if finding.rule_id.startswith(
                            ("length.", "duplication.", "structure.")
                        )
                        else "boilerplate"
                    ),
                    severity="blocker",
                    message=finding.message,
                    waivable=True,
                    original_text=finding.excerpt,
                    span_start=finding.start,
                    span_end=finding.end,
                )
            )

    def _collect_desk_findings(
        self, stage: str, findings: list[str | EditorialFinding]
    ) -> None:
        """Normalize coded findings and historical free-form observations.

        Codes carry server-derived severity and stage-qualified rule IDs.
        Historical strings retain their warning identity. Findings have no
        invented span, and reruns replace the stage's previous findings.
        """
        self._findings = [f for f in self._findings if f.stage != stage]
        for finding in findings:
            code = finding.code if isinstance(finding, EditorialFinding) else None
            message = finding.message if isinstance(finding, EditorialFinding) else finding
            text = (message or "").strip()
            if not text:
                continue
            self._findings.append(
                _PendingFinding(
                    stage=stage,
                    rule_id=f"{stage}.{code}" if code else f"{stage}.desk_finding",
                    rule_version=PROMPT_BUNDLE_VERSION,
                    category="factuality" if code == "factuality" else "style",
                    severity=EDITORIAL_CODE_SEVERITY[code] if code else "warning",
                    message=text,
                    waivable=True,
                )
            )

    def _surface_unapplied_edits(
        self, stage: str, unapplied: Sequence[_UnappliedEdit]
    ) -> None:
        """Record desk edits that could not be safely located or applied.

        Called AFTER ``_collect_desk_findings`` (which clears the stage's
        findings first) so convergence re-runs replace rather than duplicate;
        each pass's findings reflect that pass's candidate. Decline reasons
        distinguish a hallucinated span (``not_located``) from a span invalidated
        by an overlapping or duplicate proposal (``invalidated``). These are
        different operational problems. Protected refusals share the existing
        invalidated code but explain their cause. Rehydrated records may no
        longer distinguish the latter two causes, so their common message
        covers both. The excerpts ride on ``original_text``/``suggestion`` so
        the review workflow can see exactly what was not applied.
        """
        for item in unapplied:
            edit = item.edit
            if item.reason in ("invalidated", "protected"):
                rule = f"{stage}.edit_invalidated"
                cause = (
                    "intersects protected content"
                    if item.reason == "protected"
                    else "is protected or no longer matches after another edit"
                )
                message = (
                    f"a desk edit's span {cause} "
                    f"and was not applied ({edit.category}: {edit.rationale})"
                )
            else:
                rule = f"{stage}.edit_not_located"
                message = (
                    "a desk edit could not be located in the candidate "
                    f"and was not applied ({edit.category}: {edit.rationale})"
                )
            self._findings.append(
                _PendingFinding(
                    stage=stage,
                    rule_id=rule,
                    rule_version=PROMPT_BUNDLE_VERSION,
                    category="factuality" if edit.code == "factuality" else "style",
                    severity=(
                        EDITORIAL_CODE_SEVERITY[edit.code] if edit.code else "warning"
                    ),
                    message=message,
                    waivable=True,
                    original_text=edit.before_excerpt or None,
                    suggestion=edit.after_excerpt or None,
                )
            )

    # -- stages 5/6: copy and standards ------------------------------------

    async def _stage_copy_first_pass(self) -> None:
        await self._run_copy(reason="pre_fact")

    async def _stage_standards_first_pass(self) -> None:
        result = await self._run_standards(reason="pre_fact")
        # SPEC §11.7 steps 2-4: a semantic/structural Standards edit must be
        # Copy-reviewed before Fact, and a Copy pass that then changes text
        # must go back to Standards — bounded by ``draft_qa_retry_limit``
        # with residual desk findings visible when the cap is hit.
        for loop in range(1, max(settings.draft_qa_retry_limit, 0) + 1):
            if not result.semantic_changed:
                break
            copy_result = await self._run_copy(reason=f"convergence_{loop}")
            if not copy_result.semantic_changed:
                break
            result = await self._run_standards(reason=f"convergence_{loop}")

    async def _run_copy(self, *, reason: str) -> _TextResult:
        """Copy desk (SPEC §11.6). Always runs BEFORE Standards."""
        # getattr guard: the empty-candidate guard contract is exercised on
        # minimally-constructed run objects (test_draft_empty_guards) that
        # carry no run-scoped attributes yet — the desk label must never
        # crash before the candidate guard runs.
        prev_stage = getattr(self, "_current_stage", None)
        self._current_stage = "copy"
        try:
            return await self._run_copy_inner(reason=reason)
        finally:
            if prev_stage is not None:
                self._current_stage = prev_stage

    async def _run_copy_inner(self, *, reason: str) -> _TextResult:
        _assert_nonempty_candidate(self._candidate, "copy")
        ctx = self._ctx
        input_sha = _stage_input_hash(
            "copy", ctx, {"candidate": sha256_text(self._candidate), "reason": reason}
        )
        reused = self._reusable("copy", input_sha)
        if reused is not None and reason == "pre_fact":
            report = _load_checkpoint(CopyReport, reused)
            if report is not None:
                self._candidate = reused.content_md or self._candidate
                self._collect_desk_findings("copy", report.findings)
                # A reused checkpoint re-surfaces its unapplied edits: the
                # pending findings died with the failed parent job, and the
                # persisted report is the only record left (issue #787).
                unapplied = _unapplied_from_persisted(report.unapplied_edits)
                self._surface_unapplied_edits("copy", unapplied)
                return _TextResult(
                    text=self._candidate,
                    semantic_changed=bool(reused.semantic_changed),
                    applied_edits=tuple(report.edits),
                    unapplied_edits=unapplied,
                )

        await self._open_stage_row("copy", input_sha)
        copy_calls_start = len(self._stage_calls)
        definition = PROMPTS["copy"]
        model, _audit = await self._call_model(
            stage="copy",
            prompt=definition,
            render=self._render_context(
                self._candidate,
                correction_feedback=self._correction_feedback_text(),
            ),
            output_model=CopyModelReport,
        )
        desk: CopyModelReport = model  # type: ignore[assignment]
        # Off the event loop: locating N excerpts costs O(N x len(text)) and
        # the desks run again in every convergence/correction pass.
        result = await asyncio.to_thread(
            _apply_edits,
            self._candidate,
            desk.edits,
            protected_spans=self._candidate_editorial_spans(),
        )
        self._candidate = result.text
        self._collect_desk_findings("copy", desk.findings)
        self._surface_unapplied_edits("copy", result.unapplied_edits)
        applied_report = CopyReport(
            edits=list(result.applied_edits),
            findings=desk.findings,
            unapplied_edits=[
                _strip_unpinned(item.edit) if item.reason == "not_located" else item.edit
                for item in result.unapplied_edits
            ],
        )
        await self._persist_stage(
            "copy",
            input_sha,
            applied_report,
            candidate=self._candidate,
            semantic_changed=result.semantic_changed,
            prompt=definition,
            provider_call_records=self._stage_segment("copy", copy_calls_start),
        )
        return result

    async def _run_standards(self, *, reason: str) -> _TextResult:
        """Standards desk (SPEC §11.7). Always runs AFTER Copy."""
        prev_stage = getattr(self, "_current_stage", None)
        self._current_stage = "standards"
        try:
            return await self._run_standards_inner(reason=reason)
        finally:
            if prev_stage is not None:
                self._current_stage = prev_stage

    async def _run_standards_inner(self, *, reason: str) -> _TextResult:
        _assert_nonempty_candidate(self._candidate, "standards")
        ctx = self._ctx
        input_sha = _stage_input_hash(
            "standards",
            ctx,
            {"candidate": sha256_text(self._candidate), "reason": reason},
        )
        reused = self._reusable("standards", input_sha)
        if reused is not None and reason == "pre_fact":
            report = _load_checkpoint(StandardsReport, reused)
            if report is not None:
                self._candidate = reused.content_md or self._candidate
                self._collect_desk_findings("standards", report.findings)
                unapplied = _unapplied_from_persisted(report.unapplied_edits)
                self._surface_unapplied_edits("standards", unapplied)
                return _TextResult(
                    text=self._candidate,
                    semantic_changed=bool(reused.semantic_changed),
                    applied_edits=tuple(report.edits),
                    unapplied_edits=unapplied,
                )

        await self._open_stage_row("standards", input_sha)
        standards_calls_start = len(self._stage_calls)
        definition = PROMPTS["standards"]
        model, _audit = await self._call_model(
            stage="standards",
            prompt=definition,
            render=self._render_context(
                self._candidate,
                correction_feedback=self._correction_feedback_text(),
            ),
            output_model=StandardsModelReport,
        )
        desk: StandardsModelReport = model  # type: ignore[assignment]
        result = await asyncio.to_thread(
            _apply_edits,
            self._candidate,
            desk.edits,
            protected_spans=self._candidate_editorial_spans(),
        )
        self._candidate = result.text
        self._collect_desk_findings("standards", desk.findings)
        self._surface_unapplied_edits("standards", result.unapplied_edits)
        applied_report = StandardsReport(
            edits=list(result.applied_edits),
            findings=desk.findings,
            unapplied_edits=[
                _strip_unpinned(item.edit) if item.reason == "not_located" else item.edit
                for item in result.unapplied_edits
            ],
        )
        await self._persist_stage(
            "standards",
            input_sha,
            applied_report,
            provider_call_records=self._stage_segment(
                "standards", standards_calls_start
            ),
            candidate=self._candidate,
            semantic_changed=result.semantic_changed,
            prompt=definition,
        )
        return result

    def _correction_feedback_text(self) -> str:
        """What Fact wants repaired, for the correction-loop desk prompts.

        SPEC §11.8 returns a required correction to Copy, then Standards —
        which only helps if the desks know what the correction IS. The
        Fact-stage findings and the approved outline are therefore rendered
        into every desk prompt while a correction loop is active; the first
        pass renders the neutral default, keeping the prompt contract
        symmetric across loops.
        """
        return self._correction_feedback or "(no correction feedback)"

    def _build_correction_feedback(self) -> str:
        """Render the Fact-stage findings plus outline as desk feedback."""
        lines: list[str] = []
        outline = self._outline
        if outline is not None:
            headings = [section.heading for section in outline.sections]
            lines.append(
                "Approved outline sections: " + "; ".join(filter(None, headings))
            )
        lint_blockers = [
            f
            for f in self._findings
            if f.stage == "lint" and f.severity == "blocker"
        ]
        if lint_blockers:
            lines.append("Open deterministic-quality blockers from Lint:")
            # Cap the desk feedback: degenerate output could carry hundreds
            # of duplicate blockers and blow the prompt budget.
            for finding in lint_blockers[:20]:
                lines.append(f"- [{finding.rule_id}] {finding.message}")
            if len(lint_blockers) > 20:
                lines.append(
                    f"- …and {len(lint_blockers) - 20} more duplicate/quality "
                    "blockers (see the findings ledger)"
                )
        fact_findings = [f for f in self._findings if f.stage == "fact"]
        report_messages = [
            message
            for message in (self._fact_report.findings if self._fact_report else [])
            if (message or "").strip()
        ]
        if fact_findings or report_messages:
            lines.append("Required corrections from the Fact desk:")
            lines.extend(f"- [{f.rule_id}] {f.message}" for f in fact_findings)
            lines.extend(f"- {message}" for message in report_messages)
        return "\n".join(lines)

    # -- stage 7: fact, and the bounded correction loop --------------------

    async def _stage_fact_loop(self) -> None:
        """Fact gate plus the bounded ``Fact -> Copy -> Standards -> Fact`` loop.

        Every iteration runs Fact against the candidate that Copy and Standards
        have *already* finished editing, which is what makes law 3 structural:
        a semantic edit can never be the last thing that happens to the bytes.

        Reaching the cap is NOT a failure. SPEC §11.8 is explicit: "The full
        correction loop may run at most ``draft_qa_retry_limit`` times.
        Residual issues become visible findings. An unresolved non-waivable
        blocker prevents Ready; it does not prevent storing the output as
        ``needs_review``." Failing here would discard an otherwise complete,
        Fact-verified draft and leave the author with nothing to inspect,
        which is the opposite of the findings/blockers/human-Ready design.

        The loop always exits immediately after a Fact run, so the candidate
        handed to Assemble is always Fact-verified even when findings remain
        unresolved. Those findings persist as rows, and the non-waivable ones
        are what the Ready endpoint refuses to approve.
        """
        while True:
            # SPEC §11.7 step 5: citation repair and reasoning-trace
            # sanitation run BEFORE Fact, deterministically. Without this a
            # single hallucinated label -- the commonest failure of the very
            # prompt that hands the model an evidence registry -- reached
            # Assemble and discarded the entire compile after every model call.
            # Repairing here means Fact always verifies the bytes that will be
            # assembled, so Assemble's own check is a safety assertion rather
            # than a routine failure path.
            self._sanitize_candidate_before_fact()
            self._relint_current_candidate()
            await self._stage_fact()
            if not (
                self._fact_requires_correction() or self._lint_requires_correction()
            ):
                return
            if self._correction_loops >= self._ctx.max_correction_loops:
                # Cap reached: stop correcting and let the residual findings
                # speak for themselves. self._candidate is Fact-verified as of
                # the _stage_fact() call above, so Assemble's hash gate holds.
                logger.info(
                    "draft_pipeline: correction loop cap reached for job %s; "
                    "residual issues remain as findings",
                    self._ctx.job_id,
                )
                return
            self._correction_loops += 1
            reason = f"correction_{self._correction_loops}"
            # SPEC §11.8: the retry must target the requested repair, so the
            # desks see WHAT Fact flagged (findings + outline context) and
            # not just the candidate bytes.
            self._correction_feedback = self._build_correction_feedback()
            # Copy first, Standards second. Always.
            await self._run_copy(reason=reason)
            await self._run_standards(reason=reason)
            self._correction_feedback = ""
            # Any semantic change either desk just made invalidates the Fact
            # result above; the loop therefore returns to Fact, never onward.
            self._fact_report = None
            self._fact_candidate_sha256 = None

    def _sanitize_candidate_before_fact(self) -> None:
        """Strip unknown citation labels and reasoning traces (SPEC §11.7.5).

        Deterministic and bounded: it removes only labels absent from the
        immutable evidence registry and known reasoning-trace markers, never
        prose. Any change invalidates the previous Fact result, which is
        already guaranteed because this runs immediately before Fact.

        Removing an unsupported label is the honest repair: the claim it
        decorated keeps its text and is then judged on its merits by Fact,
        which will mark it unsupported if no evidence backs it. Keeping a
        label that points at nothing would instead present fabricated
        provenance.
        """
        candidate = self._candidate
        allowed = set(self._evidence_ids)
        repaired = _CITATION_LABEL_RE.sub(
            lambda m: (
                m.group(0) if f"{m.group(1)}{m.group(2)}" in allowed else ""
            ),
            candidate,
        )
        for marker in _REASONING_TRACE_MARKERS:
            repaired = repaired.replace(marker, "")
        if repaired == candidate:
            return
        removed = sorted(
            {
                f"{m.group(1)}{m.group(2)}"
                for m in _CITATION_LABEL_RE.finditer(candidate)
            }
            - allowed
        )
        # Tidy only whitespace the removals created; never reflow prose.
        repaired = re.sub(r"[ \t]{2,}", " ", repaired)
        repaired = re.sub(r" +([.,;:!?])", r"\1", repaired)
        self._candidate = repaired
        self._fact_report = None
        self._fact_candidate_sha256 = None
        if removed:
            self._findings.append(
                _PendingFinding(
                    stage="standards",
                    rule_id="citation.unknown_label_removed",
                    rule_version=PROMPT_BUNDLE_VERSION,
                    category="citation",
                    severity="warning",
                    message=(
                        "removed citation label(s) absent from the evidence "
                        f"registry: {', '.join(removed)}"
                    ),
                    waivable=True,
                    span_start=0,
                    span_end=0,
                )
            )
        logger.info(
            "draft compile: pre-fact sanitation changed the candidate "
            "(job_id=%s removed_labels=%d)",
            self._ctx.job_id,
            len(removed),
        )

    def _relint_current_candidate(self) -> None:
        """Re-run deterministic lint against the CURRENT candidate bytes.

        Two SPEC requirements at once. §11.7 step 1 reruns lint after Copy or
        Standards edit the text, because either desk can reintroduce exact
        boilerplate the lint stage had already removed — which would otherwise
        ship silently, since the stored findings still describe the pre-edit
        text and Ready would approve it.

        It also re-anchors the spans. Lint findings carry byte offsets, and
        DraftStore.insert_finding hashes whatever bytes sit at that span, so a
        stale offset satisfies the §5.7 "stored hashes match" invariant
        vacuously and points a waiver at unrelated text — a waiver that could
        then never be invalidated by an edit to the real boilerplate (§13.3).
        Running this AFTER every mutation, immediately before Fact, means the
        persisted offsets always describe the bytes that get assembled.
        """
        gate = self._lint_gate_inputs()
        self._collect_lint_findings(
            run_deterministic_lint(
                self._candidate,
                locked_spans=self._candidate_locked_spans(),
                rule_version=BOILERPLATE_RULE_VERSION,
                target_words=gate["target_words"],
                sections=gate["sections"],
                piece_title=gate["piece_title"],
                preserve_texts=gate["preserve_texts"],
            )
        )

    async def _stage_fact(self) -> None:
        """Run Fact against an IMMUTABLE candidate (SPEC §11.8).

        The candidate is a local ``str``; it is re-hashed after the desk runs
        and any difference is a hard failure rather than a silent acceptance.
        """
        _assert_nonempty_candidate(self._candidate, "fact")
        ctx = self._ctx
        candidate = self._candidate
        candidate_sha = sha256_text(candidate)
        input_sha = _stage_input_hash(
            "fact",
            ctx,
            {
                "candidate": candidate_sha,
                "sources": self._source_snapshot_sha256,
                "loop": self._correction_loops,
            },
        )
        reused = self._reusable("fact", input_sha)
        if reused is not None and reused.candidate_sha256 == candidate_sha:
            report = _load_checkpoint(FactReport, reused)
            if report is not None:
                self._fact_report = report  # type: ignore[assignment]
                self._fact_candidate_sha256 = candidate_sha
                self._claims = await self._resolve_claims(report, candidate)
                return

        await self._open_stage_row("fact", input_sha)
        definition = PROMPTS["fact"]
        model, _audit = await self._call_model(
            stage="fact",
            prompt=definition,
            render=self._render_context(candidate),
            output_model=FactReport,
        )
        report: FactReport = model  # type: ignore[assignment]

        # Law 4: Fact never mutates prose.
        if self._candidate != candidate or sha256_text(self._candidate) != candidate_sha:
            raise CompileFailure(
                CODE_FACT_MUTATED_CANDIDATE,
                retryable=False,
                message="the fact desk changed the candidate bytes",
            )

        self._claims = await self._resolve_claims(report, candidate)
        self._fact_report = report
        self._fact_candidate_sha256 = candidate_sha
        await self._persist_stage(
            "fact",
            input_sha,
            report,
            candidate=candidate,
            prompt=definition,
            provider_call_records=self._stage_segment(
                "fact", self._call_marks.get("fact", 0)
            ),
        )
        if sha256_text(self._candidate) != candidate_sha:
            raise CompileFailure(CODE_FACT_MUTATED_CANDIDATE, retryable=False)

    def _fact_requires_correction(self) -> bool:
        return any(
            claim.status in _CORRECTABLE_CLAIM_STATUSES for claim in self._claims
        )

    def _lint_requires_correction(self) -> bool:
        """Any open blocker-severity Lint finding on the current candidate.

        Issue #1150: the correction loop answers deterministic blockers too,
        not just adverse claim verdicts — a wrong-length or self-duplicating
        revision gets the same bounded repair pass an unsupported claim does.
        """
        return any(
            finding.stage == "lint" and finding.severity == "blocker"
            for finding in self._findings
        )

    def _recommendation_is_traceable(self, proposition: str) -> bool:
        # Action-leading directives require a whole-value match. Inferring
        # source sentence boundaries from soft wraps, abbreviations or erased
        # quotations can authorize an incidental or negated action instead.
        action_leading = any(
            _is_action_leading_recommendation(sentence)
            for sentence in _unquoted_recommendation_sentences(proposition)
        )
        brief = _projected_brief_dict(self._ctx)
        assignment: list[str] = []
        for key in ("purpose", "additional_instructions", "must_include"):
            value = brief.get(key)
            if isinstance(value, str):
                assignment.append(value)
            elif isinstance(value, list):
                assignment.extend(item for item in value if isinstance(item, str))
        passages = (
            passage for label, passage in self._evidence_passages.items()
            if label in self._evidence_ids
        )
        for text in (*assignment, *passages):
            if not _contains_proposition(proposition, text):
                continue
            if not action_leading:
                return True
            if (_recommendation_provenance_tokens(proposition)
                    == _recommendation_provenance_tokens(text)):
                return True
        return False

    async def _resolve_claims(
        self, report: FactReport, candidate: str
    ) -> list[_ClaimRow]:
        """Turn model claims into verifiable ledger rows.

        Deterministic Python — not model trust — enforces every SPEC §12.3/§12.4
        rule here:

        * a sourced classification whose evidence label is not in the immutable
          snapshot is downgraded to ``unsupported``; a fabricated supporting
          passage can therefore never be recorded;
        * ``unsupported`` claims get a claim-specific retrieval, and the
          retrieval audit is recorded *even when nothing is found*;
        * a direct quote must match its pinned passage exactly (speaker and
          surrounding context included, since the whole passage is compared);
        * names, numbers, dates, obligations, safety and causal claims and
          direct quotes are marked high-stakes;
        * a lone supporting source on a high-stakes claim raises
          ``single_source_warning`` and never manufactures corroboration.
        """
        rows: list[_ClaimRow] = []
        self._findings = [f for f in self._findings if f.stage != "fact"]
        ordinal = 0
        quoted_ranges = _protected_quote_spans(candidate)
        for claim in report.claims:
            span_start = candidate.find(claim.proposition)
            span_end = span_start + len(claim.proposition)
            quoted_only = bool(claim.proposition) and span_start >= 0
            occurrence = span_start
            first_unquoted: Optional[int] = None
            quote_index = 0
            while quoted_only and occurrence >= 0:
                while (quote_index < len(quoted_ranges)
                       and quoted_ranges[quote_index][1] <= occurrence):
                    quote_index += 1
                quoted_only = (
                    quote_index < len(quoted_ranges)
                    and quoted_ranges[quote_index][0] <= occurrence
                    and occurrence + len(claim.proposition)
                    <= quoted_ranges[quote_index][1]
                )
                if not quoted_only:
                    first_unquoted = occurrence
                occurrence = candidate.find(
                    claim.proposition, occurrence + len(claim.proposition)
                )
            untraceable = (
                not quoted_only
                and _is_actionable_recommendation(claim.proposition)
                and not self._recommendation_is_traceable(claim.proposition)
            )
            if untraceable:
                if first_unquoted is not None:
                    span_start = first_unquoted
                    span_end = span_start + len(claim.proposition)
                self._findings.append(
                    _PendingFinding(
                        stage="fact",
                        rule_id="fact.untraceable_recommendation",
                        rule_version=PROMPT_BUNDLE_VERSION,
                        category="factuality",
                        severity="blocker",
                        message=(
                            "an actionable recommendation is absent from the "
                            "user assignment and immutable source passages"
                        ),
                        waivable=False,
                        span_start=span_start if span_start >= 0 else None,
                        span_end=span_end if span_start >= 0 else None,
                    )
                )
            if span_start < 0 or not claim.proposition:
                # A model verdict cannot establish support for prose that
                # cannot be located. Retain the claim without invented spans
                # or source links, and fail closed for every reported type.
                status = (
                    claim.status
                    if claim.status in _BLOCKING_CLAIM_STATUSES
                    else "unsupported"
                )
                audit: Optional[RetrievalAudit] = None
                if claim.claim_type == "factual":
                    audit = await self._claim_retrieval_audit_cached(claim)
                ordinal += 1
                rows.append(
                    _ClaimRow(
                        ordinal=ordinal,
                        claim_text=claim.proposition,
                        span_start=None,
                        span_end=None,
                        claim_type=claim.claim_type,
                        status=status,
                        severity="blocker",
                        rationale="",
                        retrieval_audit_json=(
                            canonical_json(audit.model_dump(mode="json"))
                            if audit is not None
                            else "{}"
                        ),
                        sources=(),
                    )
                )
                self._findings.append(
                    _PendingFinding(
                        stage="fact",
                        rule_id="fact.claim_span_unresolved",
                        rule_version=PROMPT_BUNDLE_VERSION,
                        category="operational",
                        severity="blocker",
                        message=(
                            "a reported claim could not be located in the "
                            "candidate text and is retained in the claim "
                            "ledger without a span as an unresolved adverse verdict"
                        ),
                        waivable=False,
                    )
                )
                continue
            span_end = span_start + len(claim.proposition)

            status = "unsupported" if untraceable else claim.status
            labels = [
                label for label in claim.evidence_labels if label in self._evidence_ids
            ]
            unknown_labels = [
                label
                for label in claim.evidence_labels
                if label not in self._evidence_ids
            ]
            # Issue #787: never persist a model-fabricated audit. The desk
            # cannot know the pipeline's retrieval identity, so the seed is
            # None; factual claims get the real deterministic audit below.
            audit: Optional[RetrievalAudit] = None

            if status in _SOURCED_CLAIM_STATUSES and not labels:
                # Claimed a sourced verdict with no snapshotted passage.
                status = "unsupported"
            if unknown_labels:
                self._findings.append(
                    _PendingFinding(
                        stage="fact",
                        rule_id="fact.evidence_label_not_snapshotted",
                        rule_version=PROMPT_BUNDLE_VERSION,
                        category="factuality",
                        severity="blocker",
                        message=(
                            "a claim cited an evidence label that is not in this "
                            "job's immutable evidence snapshot"
                        ),
                        waivable=False,
                        span_start=span_start,
                        span_end=span_end,
                    )
                )

            sources: list[tuple[str, str, str, Optional[float]]] = []
            quote_mismatch = False
            for label in labels:
                passage = self._evidence_passages.get(label, "")
                relationship = (
                    "contradicts" if status == "contradicted" else
                    "supports" if status == "supported" else "context"
                )
                quote = self._pin_quote(claim, candidate, passage)
                if quote is None:
                    quote_mismatch = quote_mismatch or claim.claim_type == "quote"
                    continue
                overlap = calculate_citation_lexical_overlap(
                    candidate, {label: passage}
                ).get(label)
                sources.append((label, relationship, quote, overlap))

            if claim.claim_type == "quote" and (quote_mismatch or not sources):
                status = "unsupported"
                self._findings.append(
                    _PendingFinding(
                        stage="fact",
                        rule_id="fact.quote_mismatch",
                        rule_version=PROMPT_BUNDLE_VERSION,
                        category="quote",
                        severity="blocker",
                        message=(
                            "a direct quotation does not match the snapshotted "
                            "source passage exactly"
                        ),
                        waivable=False,
                        span_start=span_start,
                        span_end=span_end,
                    )
                )

            if claim.claim_type == "factual":
                # SPEC §11.8: every factual claim gets a claim-specific
                # contradictory/newer-evidence retrieval — or a validated
                # cache hit for an identical proposition in this job — and
                # the audit is persisted on the claim row whether or not
                # anything was found (SPEC §12.3). A supported verdict is
                # therefore recorded WITH the promised search, never without.
                audit = await self._claim_retrieval_audit_cached(claim)
            if status == "unsupported":
                sources = []

            high_stakes = _is_high_stakes(claim)
            single_source = bool(
                high_stakes
                and len([s for s in sources if s[1] == "supports"]) == 1
            )
            if single_source:
                # SPEC §12.5 rule 4: tiers may tighten corroboration but never
                # make a known defect acceptable. standard -> warning;
                # high_stakes -> waivable blocker needing explicit attribution;
                # sensitive -> non-waivable unless the sole source is the
                # primary official authority for this exact proposition.
                sole_authority = self._sole_source_is_primary_authority(sources)
                severity_ss, waivable_ss, detail = _single_source_policy(
                    self._ctx.tier, sole_authority=sole_authority
                )
                self._findings.append(
                    _PendingFinding(
                        stage="fact",
                        rule_id="fact.single_source_high_stakes",
                        rule_version=PROMPT_BUNDLE_VERSION,
                        category="factuality",
                        severity=severity_ss,
                        message=(
                            "a high-stakes claim rests on a single source; "
                            "corroboration was not fabricated"
                            f" ({detail})"
                        ),
                        waivable=waivable_ss,
                        span_start=span_start,
                        span_end=span_end,
                    )
                )

            severity = (
                "blocker"
                if status in _BLOCKING_CLAIM_STATUSES
                else "warning"
                if high_stakes
                else "info"
            )
            if status in _BLOCKING_CLAIM_STATUSES:
                self._findings.append(
                    _PendingFinding(
                        stage="fact",
                        rule_id=f"fact.claim_{status}",
                        rule_version=PROMPT_BUNDLE_VERSION,
                        category="factuality",
                        severity="blocker",
                        message=(
                            f"an atomic claim is {status}; qualify, attribute, "
                            "remove, or evidence it before approval"
                        ),
                        waivable=False,
                        span_start=span_start,
                        span_end=span_end,
                    )
                )

            ordinal += 1
            rows.append(
                _ClaimRow(
                    ordinal=ordinal,
                    claim_text=claim.proposition,
                    span_start=span_start,
                    span_end=span_end,
                    claim_type=claim.claim_type,
                    status=status,
                    severity=severity,
                    rationale="",
                    retrieval_audit_json=(
                        canonical_json(audit.model_dump(mode="json"))
                        if audit is not None
                        else "{}"
                    ),
                    sources=tuple(sources),
                )
            )
        return rows

    def _pin_quote(
        self, claim: FactClaim, candidate: str, passage: str
    ) -> Optional[str]:
        """Return the exact snapshotted text this classification is pinned to.

        For a direct quote the quoted run from the candidate must be extractable
        verbatim from the passage (whitespace collapse is the only permitted
        normalization, per ``draft_store.validate_exact_quote``). For any other
        sourced claim the pinned text is the passage itself, so the ledger
        always points at real snapshotted bytes.
        """
        if not passage:
            return None
        if claim.claim_type == "quote":
            for quoted in _quoted_spans(claim.proposition) or _quoted_spans(candidate):
                try:
                    validate_exact_quote(passage, quoted)
                except DraftValidationError:
                    # This candidate span is not a verbatim match; try the next.
                    continue
                return quoted
            return None
        return passage

    async def _claim_retrieval_audit_cached(self, claim: FactClaim) -> RetrievalAudit:
        """Job-cached claim retrieval keyed per SPEC §11.8.

        The cache key binds the normalized proposition to the vault scope,
        the immutable source snapshot and the retrieval configuration, so a
        hit is only valid when every input the retrieval depended on is
        unchanged within this job.
        """
        normalized = " ".join(claim.proposition.split())
        config = canonical_json(
            {
                "limit": self._ctx.retrieval_limit,
                "source_kinds": ["document", "kms", "wiki"],
            }
        )
        key = canonical_json(
            [
                normalized,
                self._ctx.vault_id,
                self._source_snapshot_sha256,
                config,
            ]
        )
        cached = self._claim_retrieval_cache.get(key)
        if cached is not None:
            return cached
        audit = await self._claim_retrieval_audit(claim)
        self._claim_retrieval_cache[key] = audit
        return audit

    async def _claim_retrieval_audit(self, claim: FactClaim) -> RetrievalAudit:
        """Claim-specific retrieval whose audit is recorded even on zero results."""
        ctx = self._ctx
        normalized = " ".join(claim.proposition.split())
        retrieved_at = self._deps.now().isoformat()
        config = canonical_json(
            {
                "limit": ctx.retrieval_limit,
                "source_kinds": ["document", "kms", "wiki"],
            }
        )
        try:
            # DRAFT-013: bound the retrieval await by the remaining wall-clock
            # budget, mirroring _complete_bounded for the model call.
            result = await asyncio.wait_for(
                self._retrieve_sources_gated(
                    normalized, ctx.vault_id, limit=ctx.retrieval_limit
                ),
                timeout=self._remaining_wall_clock(),
            )
        except asyncio.TimeoutError:
            if self._deps.now() >= self._budget.deadline:
                raise CompileFailure(
                    CODE_JOB_TIMEOUT,
                    retryable=False,
                    message="compile job exceeded its wall-clock budget",
                ) from None
            # Provider-internal timeout with budget left: classify it here as
            # an unavailable retrieval instead of re-raising the raw
            # TimeoutError. A raw exception would skip ``_run_stage``'s failed
            # stage-row recording and fall through to run_compile's generic
            # ``internal_error`` settlement, losing the stable
            # ``retrieval_unavailable`` code (issue #532 review, PRR-001).
            raise CompileFailure(
                CODE_RETRIEVAL_UNAVAILABLE, retryable=False
            ) from None
        except ProviderPolicyError as exc:
            raise CompileFailure(exc.code, retryable=False) from None
        except Exception as exc:
            # SPEC §20: never convert a retrieval error into an empty success.
            logger.warning(
                "draft compile: claim retrieval failed (%s)", type(exc).__name__
            )
            raise CompileFailure(CODE_RETRIEVAL_UNAVAILABLE, retryable=False) from None

        sources = tuple(getattr(result, "sources", ()) or ())
        return RetrievalAudit(
            normalized_query=normalized,
            vault_scope_hash=sha256_text(f"vault:{ctx.vault_id}"),
            retrieval_config=config,
            retrieved_at=retrieved_at,
            returned_labels=[
                s.content_sha256 for s in sources if getattr(s, "content_sha256", None)
            ],
            nearest_context=None,
        )

    # -- stage 8: assemble -------------------------------------------------

    async def _stage_assemble(self) -> None:
        """Byte-preserving final assembly into ``needs_review`` (SPEC §11.9)."""
        _assert_nonempty_candidate(self._candidate, "assemble")
        if PROVISIONAL_ASSEMBLY_ENABLED:  # pragma: no cover - permanently False
            raise CompileFailure(CODE_ASSEMBLE_WITHOUT_FACT, retryable=False)
        if self._fact_report is None or self._fact_candidate_sha256 is None:
            # No completed Fact stage => no revision. This is what disables the
            # SPEC §11.10 provisional path for every new job.
            raise CompileFailure(
                CODE_ASSEMBLE_WITHOUT_FACT,
                retryable=False,
                message="assemble requires a successful fact candidate",
            )

        candidate = self._candidate
        candidate_sha = sha256_text(candidate)
        # SPEC §12.6: the evidence re-resolution runs BEFORE Assemble as well
        # as inside Ready — "mandatory defense in depth even when a mutation
        # hook ran". The hooks cannot cover an in-flight compile: they look up
        # the draft's CURRENT revision, and a running job has none yet, so a
        # source deleted or edited between Research and Assemble would
        # otherwise be stored as fact-current and labelled "passed" in every
        # export until someone tried to mark it Ready.
        await self._open_stage_row("assemble", candidate_sha)
        await asyncio.to_thread(self._db_assert_evidence_current)
        if candidate_sha != self._fact_candidate_sha256:
            raise CompileFailure(
                CODE_ASSEMBLE_HASH_MISMATCH,
                retryable=False,
                message="assemble input does not match the successful fact candidate",
            )

        # Step 1: validate WITHOUT modifying content. Pre-Fact sanitation
        # (SPEC §11.7.5) already removed unknown labels and reasoning traces,
        # so reaching this branch means something reintroduced them after Fact
        # verified the bytes — a real invariant violation, not the routine
        # hallucinated-label case it used to catch.
        allowed_labels = set(self._evidence_ids)
        cited = {
            f"{m.group(1)}{m.group(2)}" for m in _CITATION_LABEL_RE.finditer(candidate)
        }
        unknown = sorted(cited - allowed_labels)
        traces = [m for m in _REASONING_TRACE_MARKERS if m in candidate]
        if unknown or traces:
            raise CompileFailure(
                CODE_ASSEMBLE_VALIDATION_REQUIRES_MUTATION,
                retryable=False,
                message="candidate needs a prose mutation assemble may not make",
            )

        # Step 2: every anchored claim span must still map to the
        # byte-identical text. Unanchored claims (no verbatim span) carry
        # their adverse verdict without a span, so there is nothing to
        # re-verify for them here.
        for row in self._claims:
            if row.span_start is None or row.span_end is None:
                continue
            if candidate[row.span_start : row.span_end] != row.claim_text:
                raise CompileFailure(
                    CODE_ASSEMBLE_HASH_MISMATCH,
                    retryable=False,
                    message="a claim span no longer maps to the candidate text",
                )

        await self._check_cancel()

        fact_status = (
            "findings"
            if any(f.severity == "blocker" for f in self._findings)
            else "passed"
        )
        qa_summary = {
            "correction_loops": self._correction_loops,
            "model_calls": self._budget.model_calls,
            "prompt_bundle_version": self._ctx.prompt_bundle_version,
            "boilerplate_rule_version": BOILERPLATE_RULE_VERSION,
            "blockers": sum(1 for f in self._findings if f.severity == "blocker"),
            "source_only": bool(self._packet.source_only) if self._packet else False,
        }
        # Steps 3-5: one BEGIN IMMEDIATE transaction creates the immutable
        # revision, makes it current, points the job at it and moves the draft
        # to needs_review. NEVER ready.
        # SPEC §9.1 rule 4: re-check the owner is active and still has vault
        # read IMMEDIATELY before the final revision is stored. Compile is the
        # long-running, multi-model-call job where mid-job revocation is most
        # likely, and without this it ran to completion and stored
        # vault-derived output regardless.
        if not await asyncio.to_thread(self._db_owner_permission_ok):
            raise CompileFailure(CODE_PERMISSION_REVOKED, retryable=False)
        revision_id = await asyncio.to_thread(
            self._db_commit_revision,
            candidate,
            candidate_sha,
            fact_status,
            canonical_json(qa_summary),
        )
        # Ledger first, publication last. Until _db_publish_revision runs the
        # revision is is_current = 0 and the Ready gate cannot see it, so a
        # crash in between cannot leave an approvable revision with no claims
        # or blockers.
        await asyncio.to_thread(self._db_write_ledger, revision_id, candidate)
        await asyncio.to_thread(self._db_publish_revision, revision_id)

        input_sha = _stage_input_hash(
            "assemble",
            self._ctx,
            {"candidate": candidate_sha, "fact": self._fact_candidate_sha256},
        )
        artifact = {
            "revision_id": revision_id,
            "candidate_sha256": candidate_sha,
            "fact_status": fact_status,
            "qa_summary": qa_summary,
        }
        await self._persist_stage_raw(
            "assemble", input_sha, canonical_json(artifact), candidate=candidate
        )

    # -- persistence -------------------------------------------------------

    async def _persist_stage(
        self,
        stage: str,
        input_sha256: str,
        artifact: BaseModel,
        *,
        candidate: Optional[str] = None,
        semantic_changed: bool = False,
        prompt: Optional[PromptDefinition] = None,
        provider_call_records: Optional[Sequence[ProviderCallRecord]] = None,
    ) -> _StageOutcome:
        return await self._persist_stage_raw(
            stage,
            input_sha256,
            _artifact_json(
                self._stamp_provider_calls(artifact, records=provider_call_records)
            ),
            candidate=candidate,
            semantic_changed=semantic_changed,
            prompt=prompt,
            provider_call_records=provider_call_records,
        )

    async def _persist_stage_raw(
        self,
        stage: str,
        input_sha256: str,
        artifact_json: str,
        *,
        candidate: Optional[str] = None,
        semantic_changed: bool = False,
        prompt: Optional[PromptDefinition] = None,
        provider_call_records: Optional[Sequence[ProviderCallRecord]] = None,
    ) -> _StageOutcome:
        """Write the stage row BEFORE the orchestrator advances (SPEC §10.1.5)."""
        artifact_sha256 = sha256_text(artifact_json)
        input_tokens, output_tokens = self._stage_token_totals(provider_call_records)
        # The row id leaves the open-set only AFTER the write succeeds:
        # popping before the await let a failed persistence orphan the
        # running row outside every later settle (issue #1149 feedback
        # round 2, FB-003 family).
        row_id = self._open_rows.get(stage)
        await asyncio.to_thread(
            self._db_record_stage,
            stage,
            row_id,
            input_sha256,
            artifact_json,
            artifact_sha256,
            candidate,
            semantic_changed,
            prompt,
            input_tokens,
            output_tokens,
        )
        self._open_rows.pop(stage, None)
        attempt = self._attempts.get(stage, 0)
        # SPEC §8.4: notify AFTER the stage transaction commits. Content-free —
        # ids, stage name, attempt and progress only, never manuscript text,
        # evidence passages, prompt bodies or exception detail.
        self._notify(
            "stage_completed",
            stage=stage,
            attempt=attempt,
            progress_percent=self._stage_progress(stage),
        )
        return _StageOutcome(
            artifact_json=artifact_json, artifact_sha256=artifact_sha256, reused=False
        )

    def _stage_progress(self, stage: str) -> float:
        """Completion percentage after ``stage``, from its position in the order."""
        try:
            index = COMPILE_STAGE_ORDER.index(stage) + 1
        except ValueError:  # pragma: no cover - stage names are a fixed tuple
            return 0.0
        return round(100.0 * index / len(COMPILE_STAGE_ORDER), 2)

    def _notify(self, event_type: str, **fields: Any) -> None:  # noqa: D401
        """Publish one content-free SSE notification; never raises (SPEC §8.4).

        SSE is notification only — canonical status always comes from SQLite —
        so a failing or absent subscriber must never affect the compile.
        """
        from app.services.draft_events import (
            DraftEventPayloadError as _DraftEventPayloadError,
        )

        try:
            self._deps.publish(
                event_type,
                draft_id=self._ctx.draft_id,
                job_id=self._ctx.job_id,
                **fields,
            )
        except _DraftEventPayloadError:
            # A payload-contract violation is a BUG, not a transient: the event
            # is silently lost for every subscriber. Log at error so it cannot
            # hide in warning noise the way an unallowlisted field once did.
            logger.error(
                "draft compile: stage event REJECTED by the payload allowlist "
                "(job_id=%s event=%s) — the event was not delivered",
                self._ctx.job_id,
                event_type,
                exc_info=True,
            )
        except Exception:  # pragma: no cover - defensive
            logger.warning(
                "draft compile: stage event publish failed (job_id=%s event=%s)",
                self._ctx.job_id,
                event_type,
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Synchronous DB steps. Each opens ONE pooled connection, commits, and
    # releases it. None contains an ``await``; none stores a connection.
    # ------------------------------------------------------------------

    def _db_load_checkpoints(self) -> None:
        with self._pool.connection() as conn:
            self._inherit_parent_checkpoints(conn)
            stages = DraftStore(conn).list_stages(job_id=self._ctx.job_id, limit=500)
        for record in stages:
            self._attempts[record.stage] = max(
                self._attempts.get(record.stage, 0), record.attempt
            )
            if record.status == "completed":
                self._checkpoints[record.stage] = record

    def _inherit_parent_checkpoints(self, conn: sqlite3.Connection) -> None:
        """Copy a retry's reusable parent checkpoints onto THIS job (SPEC §8.1).

        A retry is a NEW ``draft_jobs`` row, so ``start_stage`` was previously
        inert: the job had no stage rows of its own and every stage re-ran at
        full model cost, silently producing a different Outline and Draft than
        the one the user asked to keep. SPEC §8.1/§10.1.6 want the opposite —
        the prerequisite checkpoints are reused and only the requested tail
        re-runs.

        Copying the rows (rather than reading the parent's rows through a
        second lookup) keeps every later gate untouched: ``_reusable`` still
        re-hashes the artifact and still compares ``input_sha256``, so an
        inherited row that does not genuinely match this job's stage input is
        discarded exactly like a stale same-job checkpoint. The job's own
        ledger, ``GET /jobs/{id}/stages`` and a retry *of this retry* also stay
        coherent.

        Gates, all of which must hold:

        * ``inherit_allowed`` — the parent's stored compile fingerprint equals
          this job's, recomputed with the PARENT's ``start_stage`` (see
          :func:`_build_context`), and the parent ran the same prompt bundle.
        * ``resume_allowed`` — this job's own fingerprint is still current.
        * the stage is strictly before ``start_stage`` and is neither Fact nor
          Assemble (:attr:`CompileContext.inheritable_stages`).
        * this job has no row for that stage yet (a crashed retry resuming
          itself must keep its own rows).
        """
        ctx = self._ctx
        if not ctx.resume_allowed:
            return
        if not ctx.inheritable_stages:
            return
        own = {
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT stage FROM draft_job_stages WHERE job_id = ?",
                (ctx.job_id,),
            ).fetchall()
        }
        wanted = [stage for stage in ctx.inheritable_stages if stage not in own]
        if not wanted:
            return
        marks = ", ".join("?" * len(wanted))
        rows = conn.execute(
            f"SELECT {_INHERITED_STAGE_COLUMNS} FROM draft_job_stages "  # nosec B608 — fixed column-name literals; values bound
            f"WHERE job_id = ? AND status = 'completed' "
            f"AND artifact_sha256 IS NOT NULL AND stage IN ({marks}) "
            f"ORDER BY id ASC",
            (ctx.parent_job_id, *wanted),
        ).fetchall()
        # Latest completed attempt wins when the parent retried a stage.
        latest: dict[str, tuple[Any, ...]] = {str(row[0]): tuple(row) for row in rows}
        if not latest:
            return
        placeholders = ", ".join("?" * (len(_INHERITED_STAGE_COLUMNS.split(",")) + 1))
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stage, values in latest.items():
                conn.execute(
                    f"INSERT INTO draft_job_stages "  # nosec B608 — fixed column-name literals; values bound
                    f"(job_id, {_INHERITED_STAGE_COLUMNS}) VALUES ({placeholders})",
                    (ctx.job_id, *values),
                )
            if "research" in latest:
                # Evidence is scoped by job_id and the Research packet's labels
                # must resolve to rows on THIS job, or Fact, the citation
                # repair pass and the pre-Assemble freshness re-resolution all
                # see an empty registry.
                conn.execute(
                    "DELETE FROM draft_evidence WHERE job_id = ?", (ctx.job_id,)
                )
                conn.execute(
                    f"INSERT INTO draft_evidence "  # nosec B608 — fixed column-name literals; values bound
                    f"(job_id, {_INHERITED_EVIDENCE_COLUMNS}) "
                    f"SELECT ?, {_INHERITED_EVIDENCE_COLUMNS} FROM draft_evidence "
                    f"WHERE job_id = ? ORDER BY id ASC",
                    (ctx.job_id, ctx.parent_job_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        logger.info(
            "draft compile: job %s inherited %s from parent job %s",
            ctx.job_id,
            sorted(latest),
            ctx.parent_job_id,
        )

    def _db_set_active_stage(self, stage: str) -> None:
        with self._pool.connection() as conn:
            if self._ctx.worker_id is not None:
                # Fenced heartbeat (issue #559 stage 4): a run whose lease was
                # reclaimed gets zero-row writes and aborts itself instead of
                # refreshing the new claimant's lease.
                cursor = conn.execute(
                    "UPDATE draft_jobs SET active_stage = ?, "
                    "heartbeat_at = CURRENT_TIMESTAMP, progress_percent = ? "
                    "WHERE id = ? AND status = 'running' AND worker_id = ?",
                    (
                        stage,
                        round(
                            100.0 * COMPILE_STAGE_ORDER.index(stage)
                            / len(COMPILE_STAGE_ORDER),
                            2,
                        ),
                        self._ctx.job_id,
                        self._ctx.worker_id,
                    ),
                )
                conn.commit()
                if cursor.rowcount == 0:
                    from app.services.draft_store import _LeaseLostError

                    raise _LeaseLostError(
                        f"job {self._ctx.job_id} no longer owned by worker "
                        f"{self._ctx.worker_id!r}"
                    )
                return
            conn.execute(
                "UPDATE draft_jobs SET active_stage = ?, "
                "heartbeat_at = CURRENT_TIMESTAMP, progress_percent = ? WHERE id = ?",
                (
                    stage,
                    round(
                        100.0 * COMPILE_STAGE_ORDER.index(stage)
                        / len(COMPILE_STAGE_ORDER),
                        2,
                    ),
                    self._ctx.job_id,
                ),
            )
            conn.commit()

    def _db_cancel_requested(self) -> bool:
        with self._pool.connection() as conn:
            return DraftStore(conn).is_cancel_requested(self._ctx.job_id)

    def _db_bump_model_calls(self, count: int) -> None:
        with self._pool.connection() as conn:
            if self._ctx.worker_id is not None:
                cursor = conn.execute(
                    "UPDATE draft_jobs SET model_call_count = ?, "
                    "heartbeat_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND status = 'running' AND worker_id = ?",
                    (count, self._ctx.job_id, self._ctx.worker_id),
                )
                conn.commit()
                if cursor.rowcount == 0:
                    from app.services.draft_store import _LeaseLostError

                    raise _LeaseLostError(
                        f"job {self._ctx.job_id} no longer owned by worker "
                        f"{self._ctx.worker_id!r}"
                    )
                return
            conn.execute(
                "UPDATE draft_jobs SET model_call_count = ?, "
                "heartbeat_at = CURRENT_TIMESTAMP WHERE id = ?",
                (count, self._ctx.job_id),
            )
            conn.commit()

    def _db_record_stage_failure(self, stage: str, exc: "CompileFailure") -> None:
        """Record a failed attempt for ``stage``. Never masks the original error.

        A failed row is never a checkpoint -- ``_reusable`` requires
        ``status == 'completed'`` -- so this is purely audit and
        inspectability. Any error while recording is swallowed: losing the
        audit row must not replace the real compile failure the caller is
        about to raise.
        """
        try:
            row_id = self._open_rows.pop(stage, None)
            if row_id is None:
                # No row was opened for this stage (the failure happened
                # before stage entry). Do NOT mint a substitute for a NESTED
                # desk row — that row settles itself via _settle_open_rows.
                return
            records = self._stage_segment(stage, self._call_marks.get(stage, 0))
            inputs, outputs = self._stage_token_totals(records)
            with self._pool.connection() as conn:
                store = DraftStore(conn)
                store.record_stage_failure(
                    stage_row_id=row_id,
                    error_code=exc.code,
                    error_message=(str(exc.args[0]) if exc.args else exc.code)[:500],
                    input_tokens=inputs,
                    output_tokens=outputs,
                    artifact_json=(
                        canonical_json(
                            {
                                "provider_calls": [
                                    json.loads(call.model_dump_json())
                                    for call in records
                                ]
                            }
                        )
                        if records
                        else None
                    ),
                )
        except Exception:
            logger.warning(
                "draft compile: could not record failed stage row "
                "(job_id=%s stage=%s)",
                self._ctx.job_id,
                stage,
                exc_info=True,
            )

    def _db_record_stage(
        self,
        stage: str,
        row_id: Optional[int],
        input_sha256: str,
        artifact_json: str,
        artifact_sha256: str,
        candidate: Optional[str],
        semantic_changed: bool,
        prompt: Optional[PromptDefinition],
        input_tokens: Optional[int],
        output_tokens: Optional[int],
    ) -> None:
        with self._pool.connection() as conn:
            store = DraftStore(conn)
            if row_id is None:
                row_id = store.record_stage_start(
                    job_id=self._ctx.job_id,
                    stage=stage,
                    attempt=self._next_attempt(stage),
                    input_sha256=input_sha256,
                )
            store.record_stage_success(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                stage_row_id=row_id,
                artifact_json=artifact_json,
                artifact_sha256=artifact_sha256,
                content_md=candidate,
                candidate_sha256=(
                    sha256_text(candidate) if candidate is not None else None
                ),
                semantic_changed=semantic_changed,
                prompt_id=prompt.prompt_id if prompt else None,
                prompt_version=prompt.version if prompt else None,
                prompt_sha256=prompt.sha256 if prompt else None,
                # The MODEL NAME, never the endpoint (SPEC §9.2). This row is
                # returned to any draft owner with vault read through
                # GET /drafts/{id}/jobs/{job_id}/stages via DraftStage.model_name.
                model_name=(
                    _provider_model_name(prompt.logical_mode) if prompt else None
                ),
                temperature=prompt.temperature if prompt else None,
            )

    def _sole_source_is_primary_authority(
        self, sources: Sequence[tuple[Any, ...]]
    ) -> bool:
        """True when the single supporting source is a primary/official one.

        SPEC §12.5 rule 4's ``sensitive`` carve-out: a lone source may stand
        only when it is "the primary official authority for that exact
        proposition". The evidence snapshot records that judgement in its
        ``authority`` column, so read it from the snapshot rather than
        inferring it, and default to False (strict) whenever it cannot be
        established.
        """
        supporting = [s for s in sources if len(s) > 1 and s[1] == "supports"]
        if len(supporting) != 1:
            return False
        label = supporting[0][0]
        authority = self._evidence_authorities.get(label)
        return authority in ("primary", "official")

    def _db_snapshot_evidence(self, snapshots: tuple[object, ...]) -> None:
        """Persist the research evidence snapshot for this job.

        ``source_content_sha256`` must be the CANONICAL WHOLE-SOURCE hash
        (SPEC §12.6), because that is what evidence-freshness re-resolution
        compares against. The retrieval seam only knows the passage it
        returned, so ``draft_research`` fills the field with a passage hash;
        left as-is, every freshness check on a document, KMS entry or
        page-level Wiki row would report a spurious ``evidence_changed`` and
        Ready would be permanently unreachable. Resolve the real source hash
        here, where a connection is already open, and fall back to the
        snapshot value only when the source cannot be resolved.
        """
        with self._pool.connection() as conn:
            store = DraftStore(conn)
            # Idempotent. Each insert_evidence commits its own transaction, and
            # the research stage row is written only afterwards, so a crash
            # mid-loop left committed evidence with no checkpoint. Orphan
            # recovery then returned the SAME job to pending, Research re-ran,
            # and the first row hit UNIQUE(job_id, label) -- a DraftConflictError
            # mapped to a non-retryable internal_error, permanently wedging the
            # job. Clearing this job's own evidence first makes the re-run a
            # clean replay. Only rows for this job are touched, so historical
            # evidence from other jobs is untouched.
            store.delete_evidence_for_job(job_id=self._ctx.job_id)
            self._evidence_ids.clear()
            self._evidence_passages.clear()
            self._evidence_authorities.clear()
            for snapshot in snapshots:
                kwargs = _evidence_kwargs(snapshot)
                canonical = _canonical_source_sha256_for(
                    conn,
                    kwargs,
                    draft_id=self._ctx.draft_id,
                    vault_id=self._ctx.vault_id,
                )
                if canonical:
                    kwargs["source_content_sha256"] = canonical
                evidence_id = store.insert_evidence(job_id=self._ctx.job_id, **kwargs)
                self._evidence_ids[kwargs["label"]] = evidence_id
                self._evidence_passages[kwargs["label"]] = kwargs["passage"]
                self._evidence_authorities[kwargs["label"]] = kwargs.get(
                    "authority"
                ) or "unknown"

    def _db_load_evidence_index(self) -> None:
        with self._pool.connection() as conn:
            rows = DraftStore(conn).list_evidence(job_id=self._ctx.job_id, limit=1000)
        for row in rows:
            self._evidence_ids[row.label] = row.id
            self._evidence_passages[row.label] = row.passage
            self._evidence_authorities[row.label] = row.authority or "unknown"

    def _db_commit_revision(
        self,
        content_md: str,
        content_sha256: str,
        fact_status: str,
        qa_summary_json: str,
    ) -> int:
        """Create the immutable replacement revision, invisible until
        publication.

        One ``BEGIN IMMEDIATE`` transaction: gate on the draft's status,
        capture the current revision as the new row's ``parent_revision_id``,
        allocate ``MAX(revision_no)+1``, and insert the candidate with
        ``is_current = 0``. Issue #516 DRAFT-014: the previous current
        revision is deliberately NOT demoted here — demotion and promotion
        happen together in ``_db_publish_revision``'s single
        ``BEGIN IMMEDIATE``, so a failure between this commit and publication
        (a ledger write, a crash) leaves the previous current revision
        current instead of the draft with none. ``ready`` appears nowhere in
        this module, so no automatic path can set it (SPEC §12.5 rule 8).
        """
        ctx = self._ctx
        with self._pool.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM drafts WHERE id = ? AND created_by = ?",
                    (ctx.draft_id, ctx.owner_id),
                ).fetchone()
                if row is None:
                    raise CompileFailure(CODE_INVALID_COMPILE_JOB, retryable=False)
                if row[0] not in _ASSEMBLE_ALLOWED_PRIOR_DRAFT_STATUSES:
                    raise CompileFailure(
                        CODE_INVALID_COMPILE_JOB,
                        retryable=False,
                        message="draft is not in a state assemble may complete",
                    )
                current = conn.execute(
                    "SELECT id FROM draft_revisions WHERE draft_id = ? AND "
                    "is_current = 1",
                    (ctx.draft_id,),
                ).fetchone()
                current_id = None if current is None else int(current[0])
                next_no = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(revision_no), 0) + 1 FROM "
                        "draft_revisions WHERE draft_id = ?",
                        (ctx.draft_id,),
                    ).fetchone()[0]
                )
                cur = conn.execute(
                    "INSERT INTO draft_revisions (draft_id, parent_revision_id, "
                    "job_id, revision_no, source, content_md, content_sha256, "
                    "sections_json, citations_json, qa_summary_json, fact_status, "
                    "is_current, created_by) "
                    # is_current = 0: the revision is INVISIBLE to the Ready
                    # gate until its ledger is committed. See
                    # _db_publish_revision.
                    "VALUES (?, ?, ?, ?, 'pipeline', ?, ?, ?, ?, ?, ?, 0, ?)",
                    (
                        ctx.draft_id,
                        current_id,
                        ctx.job_id,
                        next_no,
                        content_md,
                        content_sha256,
                        canonical_json(
                            [
                                s.section_id
                                for s in (
                                    self._draft_artifact.sections
                                    if self._draft_artifact
                                    else []
                                )
                            ]
                        ),
                        canonical_json(sorted(self._evidence_ids)),
                        qa_summary_json,
                        fact_status,
                        ctx.owner_id,
                    ),
                )
                revision_id = int(cur.lastrowid)
                self._revision_no = next_no
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return revision_id

    def _db_assert_evidence_current(self) -> None:
        """Fail the compile when snapshotted evidence is no longer current.

        Read-only: ``check_evidence_freshness`` re-resolves each typed identity
        without mutating a revision that does not exist yet. Storing the
        candidate as fact-current would violate SPEC §12.6.1, so a stale
        source fails the job with a stable non-retryable code instead.
        """
        from app.services.draft_evidence_freshness import check_evidence_freshness

        with self._pool.connection() as conn:
            result = check_evidence_freshness(conn, job_id=self._ctx.job_id)
        if result.is_current:
            return
        reason = result.reasons[0] if result.reasons else CODE_EVIDENCE_CHANGED
        raise CompileFailure(
            CODE_EVIDENCE_CHANGED,
            retryable=False,
            message=f"evidence changed before assemble ({reason})",
        )

    def _db_owner_permission_ok(self) -> bool:
        """True when the job owner is still active and can read the vault.

        Mirrors ``DraftJobProcessor._owner_permission_ok_sync`` deliberately
        rather than importing it: the processor imports this module, so
        reaching back would create a cycle. ``_evaluate_policy`` is the app's
        real permission evaluator and is driven with ``asyncio.run`` inside
        this dedicated worker thread, where no loop is running; the connection
        is opened and closed entirely within this synchronous call.
        """
        from app.api.deps import _evaluate_policy

        ctx = self._ctx
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT is_active, role FROM users WHERE id = ?", (ctx.owner_id,)
            ).fetchone()
            if row is None or not row[0]:
                return False
            principal = {"id": ctx.owner_id, "role": row[1]}
            return bool(
                asyncio.run(
                    _evaluate_policy(conn, principal, "vault", ctx.vault_id, "read")
                )
            )

    def _db_publish_revision(self, revision_id: int) -> None:
        """Make the finished revision current, atomically (SPEC §11.9 step 3).

        This is the last write of a compile and the ONLY point at which the
        revision becomes visible to the Ready gate. Splitting it from creation
        is what makes the ledger safe: creation and ledger writes happen while
        ``is_current = 0``, so a crash anywhere before this call leaves an
        unpublished revision rather than a fact-current revision whose claims
        and non-waivable blockers were lost — a row the Ready gate would
        otherwise approve precisely because it finds nothing against it.
        """
        ctx = self._ctx
        with self._pool.connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE draft_revisions SET is_current = 0 "
                    "WHERE draft_id = ? AND is_current = 1",
                    (ctx.draft_id,),
                )
                conn.execute(
                    "UPDATE draft_revisions SET is_current = 1 WHERE id = ?",
                    (revision_id,),
                )
                conn.execute(
                    "UPDATE drafts SET status = 'needs_review', "
                    "ready_revision_id = NULL, ready_by = NULL, ready_at = NULL, "
                    "lock_version = lock_version + 1, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (ctx.draft_id,),
                )
                conn.execute(
                    "UPDATE draft_jobs SET output_revision_id = ? WHERE id = ?",
                    (revision_id, ctx.job_id),
                )
                conn.execute(
                    "INSERT INTO draft_events (draft_id, job_id, revision_id, "
                    "actor_user_id, event_type, event_json) "
                    "VALUES (?, ?, ?, ?, 'revision_created', ?)",
                    (
                        ctx.draft_id,
                        ctx.job_id,
                        revision_id,
                        ctx.owner_id,
                        canonical_json(
                            {
                                "source": "pipeline",
                                "revision_no": getattr(self, "_revision_no", 0),
                            }
                        ),
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def _db_write_ledger(self, revision_id: int, candidate: str) -> None:
        """Persist claims, claim/source links and findings for the revision.

        Runs while the revision is still ``is_current = 0``, so a crash here
        leaves an unpublished revision the Ready gate cannot see rather than a
        fact-current revision with an empty ledger.
        """
        with self._pool.connection() as conn:
            store = DraftStore(conn)
            for row in self._claims:
                claim_id = store.insert_claim(
                    revision_id=revision_id,
                    ordinal=row.ordinal,
                    claim_text=row.claim_text,
                    span_start=row.span_start,
                    span_end=row.span_end,
                    claim_type=row.claim_type,
                    status=row.status,
                    severity=row.severity,
                    rationale=row.rationale,
                    retrieval_audit_json=row.retrieval_audit_json,
                )
                for label, relationship, quote, overlap in row.sources:
                    evidence_id = self._evidence_ids.get(label)
                    if evidence_id is None:
                        continue
                    try:
                        store.link_claim_source(
                            claim_id=claim_id,
                            evidence_id=evidence_id,
                            relationship=relationship,
                            exact_quote=quote,
                            lexical_overlap_score=overlap,
                        )
                    except (DraftValidationError, DraftConflictError):
                        # A link the store rejects (quote no longer extractable,
                        # duplicate relationship) is dropped rather than forced;
                        # the claim keeps its own recorded status. A real DB
                        # error still propagates.
                        continue
            for finding in self._findings:
                start, end = finding.span_start, finding.span_end
                if (
                    start is None
                    or end is None
                    or start < 0
                    or end <= start
                    or end > len(candidate)
                ):
                    start = end = None
                store.insert_finding(
                    draft_id=self._ctx.draft_id,
                    stage=finding.stage,
                    rule_id=finding.rule_id,
                    rule_version=finding.rule_version,
                    category=finding.category,
                    severity=finding.severity,
                    message=finding.message,
                    revision_id=revision_id,
                    job_id=self._ctx.job_id,
                    waivable=finding.waivable,
                    original_text=finding.original_text,
                    suggestion=finding.suggestion,
                    span_start=start,
                    span_end=end,
                )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def compile_fingerprint_payload(
    *,
    draft_id: int,
    vault_id: int,
    brief_hash: str,
    mode: str,
    tier: str,
    prior_revision_sha256: str,
    inputs: list[list[Any]],
) -> dict[str, Any]:
    """The compile world every checkpoint is bound to (SPEC §5.4, §10.1 item 6).

    Everything a stage artifact could depend on and that a resume must not
    silently change. Beyond the original brief/mode/tier/bundle/prior-revision/
    input set this now also carries:

    * ``draft_id`` and ``vault_id`` — the identity of what is being compiled;
    * each input's ``as_of_date`` — part of the evidence-authority contract;
    * the non-secret model identity for both logical modes, so a provider or
      model swap between a crash and a resume invalidates every checkpoint the
      previous model produced.

    The model identity comes from :func:`_provider_model_name`, never from a
    base URL: SPEC §9.2 forbids exposing the endpoint, and the fingerprint is
    echoed to clients as ``compile_input_sha256``.

    ``start_stage`` is deliberately NOT part of this payload — see
    :func:`compile_fingerprint`.
    """
    return {
        "draft_id": draft_id,
        "vault_id": vault_id,
        "brief_hash": brief_hash,
        "mode": mode,
        "tier": tier,
        "prompt_bundle_version": PROMPT_BUNDLE_VERSION,
        "prior_revision_sha256": prior_revision_sha256,
        "models": {
            "thinking": _provider_model_name("thinking"),
            "instant": _provider_model_name("instant"),
        },
        "inputs": inputs,
    }


def compile_fingerprint(payload: dict[str, Any], start_stage: Optional[str]) -> str:
    """Hash ``payload`` together with the requested ``start_stage``.

    SPEC §5.4 lists the requested start stage as a fingerprint field, so two
    jobs asking for different tails are not interchangeable. Keeping it as a
    separate argument on top of a start-stage-free payload is what makes retry
    inheritance possible at all: a retry from ``copy`` necessarily has a
    different fingerprint than its parent, so the parent's fingerprint is
    verified by recomputing it with the PARENT's own ``start_stage`` (see
    ``inherit_allowed`` below). Every other field must still match exactly.
    """
    return sha256_text(canonical_json({**payload, "start_stage": start_stage or ""}))


def _parent_inheritance_allowed(
    conn: sqlite3.Connection, job: "DraftJobRecord", payload: dict[str, Any]
) -> bool:
    """May this retry reuse its parent job's completed checkpoints?

    Only when the parent compiled the SAME draft for the same owner, under the
    same prompt bundle, against the same compile world — proven by recomputing
    the fingerprint with the parent's own ``start_stage`` and comparing it to
    the value the parent actually stored. Every difference except the requested
    start stage therefore still refuses inheritance, including a model or
    provider swap (now folded into ``payload``).
    """
    if not job.parent_job_id:
        return False
    row = conn.execute(
        "SELECT draft_id, created_by, start_stage, compile_input_sha256, "
        "prompt_bundle_version FROM draft_jobs WHERE id = ? AND job_type = 'compile'",
        (job.parent_job_id,),
    ).fetchone()
    if row is None:
        return False
    parent_draft_id, parent_owner, parent_start, parent_fp, parent_bundle = (
        row[0],
        row[1],
        row[2],
        row[3],
        row[4],
    )
    if parent_draft_id != job.draft_id or parent_owner != job.created_by:
        return False
    if parent_bundle != PROMPT_BUNDLE_VERSION:
        return False
    return bool(parent_fp) and parent_fp == compile_fingerprint(payload, parent_start)


def _parse_db_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Parse a SQLite ``CURRENT_TIMESTAMP`` value (UTC, second precision).

    Returns None for absent or unrecognized values so callers can fall back
    to a fresh-budget derivation instead of failing a resumable job.
    """
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def _build_context(
    conn: sqlite3.Connection, job: "DraftJobRecord", now: datetime
) -> CompileContext:
    """Load the job's immutable world view in one connection, synchronously."""
    store = DraftStore(conn)
    draft = store.get_draft(job.draft_id, job.created_by)
    records = store.list_inputs(draft_id=job.draft_id, owner_id=job.created_by)

    snapshots: list[_InputSnapshot] = []
    for record in records:
        if record.parse_status != "ready":
            raise CompileFailure(CODE_INPUTS_NOT_READY, retryable=False)
        parsed = (
            store.get_input_parsed_text(
                draft_id=job.draft_id, owner_id=job.created_by, input_id=record.id
            )
            or ""
        )
        try:
            spans = json.loads(record.locked_spans_json or "[]")
        except (TypeError, ValueError):
            spans = []
        locked = tuple(
            (int(s["start"]), int(s["end"]))
            for s in spans
            if isinstance(s, dict) and "start" in s and "end" in s
        )
        snapshots.append(
            _InputSnapshot(
                input_id=record.id,
                role=record.role,
                authority=record.authority,
                as_of_date=record.as_of_date,
                raw_sha256=record.content_sha256,
                parsed_sha256=record.parsed_text_sha256 or sha256_text(parsed),
                character_count=record.parsed_char_count or len(parsed),
                parsed_text=parsed,
                locked_spans=locked,
            )
        )

    brief_hash = sha256_text(draft.brief_json or "")
    prior = store.get_current_revision(draft_id=job.draft_id, owner_id=job.created_by)
    # SPEC §10.1 item 6: the canonical compile fingerprint. Resume is permitted
    # only when the saved fingerprint still equals this value.
    payload = compile_fingerprint_payload(
        draft_id=draft.id,
        vault_id=draft.vault_id,
        brief_hash=brief_hash,
        mode=draft.mode,
        tier=draft.tier,
        prior_revision_sha256=prior.content_sha256 if prior else "",
        inputs=[
            [
                s.input_id,
                s.role,
                s.authority,
                s.as_of_date,
                s.raw_sha256,
                s.parsed_sha256,
            ]
            for s in snapshots
        ],
    )
    fingerprint = compile_fingerprint(payload, job.start_stage)
    timeout = job.timeout_seconds or settings.draft_job_timeout_seconds
    # Issue #516 DRAFT-011: a same-job recovery must resume its budgets, not
    # re-grant them. Every consumed model call is persisted on the job row
    # (``_db_bump_model_calls``), so surface it for the run's counter, and
    # when the row also carries a prior ``started_at`` alongside nonzero
    # consumption, derive the wall-clock deadline from that original start —
    # an already-spent budget then settles timeout on the first check. Fresh
    # jobs and child retry rows (new rows, ``model_call_count == 0``) keep
    # today's full ``now + timeout`` budget.
    resumed_model_calls = max(int(job.model_call_count or 0), 0)
    started_at = _parse_db_timestamp(job.started_at)
    if started_at is not None and resumed_model_calls > 0:
        deadline = started_at + timedelta(seconds=timeout)
    else:
        deadline = now + timedelta(seconds=timeout)
    resume_allowed = bool(
        job.compile_input_sha256 == fingerprint
        and job.prompt_bundle_version == PROMPT_BUNDLE_VERSION
    )
    inherit_allowed = _parent_inheritance_allowed(conn, job, payload)
    # Lease-mode fencing identity (issue #559 stage 4): read straight off the
    # claimed row so the run's heartbeat writes are fenced to the worker that
    # actually holds the lease (None in legacy mode).
    worker_row = conn.execute(
        "SELECT worker_id FROM draft_jobs WHERE id = ?", (job.id,)
    ).fetchone()
    claimed_worker_id = (
        worker_row[0] if worker_row is not None else None
    )
    return CompileContext(
        job_id=job.id,
        draft_id=job.draft_id,
        owner_id=job.created_by,
        vault_id=job.vault_id,
        tier=draft.tier,
        mode=draft.mode,
        brief_json=draft.brief_json,
        brief_hash=brief_hash,
        inputs=tuple(snapshots),
        prompt_bundle_version=PROMPT_BUNDLE_VERSION,
        compile_fingerprint=fingerprint,
        compile_world_sha256=sha256_text(canonical_json(payload)),
        start_stage=job.start_stage,
        parent_job_id=job.parent_job_id,
        inherit_allowed=inherit_allowed,
        started_at=now,
        deadline=deadline,
        max_model_calls=(
            job.max_model_calls
            if job.max_model_calls > 0
            else settings.draft_job_max_model_calls
        ),
        resumed_model_calls=resumed_model_calls,
        max_sections=settings.draft_max_sections,
        max_correction_loops=settings.draft_qa_retry_limit,
        transient_retry_limit=settings.draft_transient_retry_limit,
        retrieval_limit=settings.draft_research_retrieval_limit,
        resume_allowed=resume_allowed,
        title=draft.title or "",
        worker_id=claimed_worker_id,
    )


async def run_compile(
    *,
    job_id: int,
    pool: "SQLiteConnectionPool",
    deps: PipelineDeps,
    worker_id: Optional[str] = None,
) -> None:
    """Run one ``compile`` job through the full editorial pipeline.

    This is the ONLY entry point ``DraftJobProcessor`` calls. The job must
    already be claimed (``pending -> running``) by the caller.

    On success the job is ``completed``, an immutable ``pipeline`` revision is
    current, and the draft is ``needs_review``.

    On failure the terminal state (job ``failed``/``cancelled``, draft
    ``failed``/``cancelled``) is persisted here **and then** the
    :class:`CompileFailure` is re-raised, so the caller can read ``code`` and
    ``retryable`` without re-deriving them from the database. ``retryable`` is
    True only for transient provider/retrieval faults; authorization,
    validation, content-size, provider-policy and budget failures are always
    False.

    Args:
        job_id: the claimed compile job.
        pool: the SQLite connection pool. A connection is opened per DB step
            and released before any ``await`` — never held across one.
        deps: model/retrieval/clock injection seam. Use :func:`default_deps`.

    Raises:
        CompileFailure: on any terminal pipeline failure, after the terminal
            state has been persisted.
    """
    now = deps.now()

    def _load_job() -> Optional["DraftJobRecord"]:
        with pool.connection() as conn:
            row = conn.execute(
                "SELECT draft_id, created_by FROM draft_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            return DraftStore(conn).get_job(
                draft_id=int(row[0]), owner_id=int(row[1]), job_id=job_id
            )

    job = await asyncio.to_thread(_load_job)
    if job is None or job.job_type != "compile":
        raise CompileFailure(
            CODE_INVALID_COMPILE_JOB,
            retryable=False,
            message="job is missing or is not a compile job",
        )

    def _context() -> CompileContext:
        with pool.connection() as conn:
            return _build_context(conn, job, now)

    try:
        ctx = await asyncio.to_thread(_context)
    except CompileFailure as failure:
        await asyncio.to_thread(
            _persist_failure, pool, job, failure.code, str(failure), worker_id
        )
        raise

    run = _CompileRun(pool=pool, deps=deps, ctx=ctx)
    try:
        await run.execute()
    except _CompileCancelled:
        await asyncio.to_thread(_persist_cancelled, pool, job, worker_id)
        raise CompileFailure(
            CODE_JOB_CANCELLED, retryable=False, message="job cancellation observed"
        ) from None
    except CompileFailure as failure:
        await asyncio.to_thread(
            _persist_failure, pool, job, failure.code, str(failure), worker_id
        )
        raise
    except ProviderPolicyError as exc:
        await asyncio.to_thread(
            _persist_failure, pool, job, exc.code, "provider policy", worker_id
        )
        raise CompileFailure(exc.code, retryable=False) from None
    except asyncio.CancelledError:
        # CancelledError is a BaseException, so it escapes `except Exception`.
        # Without this the job would stay 'running' on outer cancellation
        # (worker shutdown, task cancellation) until startup orphan recovery
        # noticed it, leaving a live resume window on a job nobody is running.
        # Settle it, then re-raise so cancellation still propagates and the
        # task really does stop.
        await asyncio.shield(
            asyncio.to_thread(_persist_cancelled, pool, job, worker_id)
        )
        raise
    except Exception as exc:
        logger.error(
            "draft compile: job id=%d raised %s", job_id, type(exc).__name__
        )
        await asyncio.to_thread(
            _persist_failure, pool, job, CODE_INTERNAL_ERROR, None, worker_id
        )
        raise CompileFailure(CODE_INTERNAL_ERROR, retryable=False) from None

    await asyncio.to_thread(_persist_completed, pool, job, worker_id)


def _persist_completed(
    pool: "SQLiteConnectionPool",
    job: "DraftJobRecord",
    worker_id: Optional[str] = None,
) -> None:
    with pool.connection() as conn:
        DraftStore(conn).set_job_status(
            job_id=job.id,
            target="completed",
            progress_percent=100.0,
            worker_id=worker_id,
        )


def _persist_failure(
    pool: "SQLiteConnectionPool",
    job: "DraftJobRecord",
    code: str,
    message: Optional[str],
    worker_id: Optional[str] = None,
) -> None:
    """Settle job and draft onto ``failed`` with a stable, sanitized code.

    In lease mode (``worker_id`` set, issue #559 stage 4) the job write is
    fenced: when the lease was lost the raised ``_LeaseLostError`` propagates
    and the draft is deliberately NOT moved — the row belongs to whoever
    reclaimed it, and a disowned worker must not terminally settle anything.
    """
    with pool.connection() as conn:
        store = DraftStore(conn)
        try:
            store.set_job_status(
                job_id=job.id,
                target="failed",
                error_code=code,
                error_message=message,
                worker_id=worker_id,
            )
        except _LeaseLostError:
            logger.warning(
                "draft compile: job id=%s lease lost; failure persist skipped",
                job.id,
            )
            raise
        except Exception:
            logger.error("draft compile: could not fail job id=%d", job.id)
        _move_draft(conn, job.draft_id, "failed")


def _persist_cancelled(
    pool: "SQLiteConnectionPool",
    job: "DraftJobRecord",
    worker_id: Optional[str] = None,
) -> None:
    with pool.connection() as conn:
        store = DraftStore(conn)
        try:
            store.set_job_status(
                job_id=job.id, target="cancelled", worker_id=worker_id
            )
        except _LeaseLostError:
            logger.warning(
                "draft compile: job id=%s lease lost; cancel persist skipped",
                job.id,
            )
            raise
        except Exception:
            logger.error("draft compile: could not cancel job id=%d", job.id)
        _move_draft(conn, job.draft_id, "cancelled")


def _move_draft(conn: sqlite3.Connection, draft_id: int, target: str) -> None:
    """Move a compile-owned draft onto a terminal status (SPEC §10.3).

    ``target`` is restricted to the two terminal compile outcomes; ``ready`` is
    unreachable from this module by construction.
    """
    if target not in ("failed", "cancelled"):  # pragma: no cover - defensive
        raise ValueError("compile may only move a draft to failed or cancelled")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT status FROM drafts WHERE id = ?", (draft_id,)
        ).fetchone()
        if row is not None and row[0] in ("queued", "running"):
            conn.execute(
                "UPDATE drafts SET status = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (target, draft_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
