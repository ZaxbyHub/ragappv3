"""Draft Room Research stage (SPEC.md §11.2, §4.4, §12.1, §12.2).

Derives stable, deterministic research facets and candidate claims from a
draft's project inputs (honoring each input's role per SPEC §12.1), retrieves
vault evidence separately for each facet through the injected ``retrieve``
seam (``RAGEngine.retrieve_sources`` in production — never the private
``_execute_retrieval``), and snapshots the result into normalized,
label-stable :class:`EvidenceSnapshot` rows for the pipeline to persist via
``DraftStore.insert_evidence``.

This module never touches SQLite: it takes no ``conn`` and does no DB access
at all (INTERFACES.md hard rule). It also never converts a retrieval error
into empty evidence — a retrieval failure is always reflected in
``ResearchOutcome.retrieval_status``/``blockers``, never silently dropped.

Facets and evidence labels are computed deterministically from the retrieval
results alone, independent of the model call, so two runs against identical
inputs/retrieval produce identical facets, labels, and evidence snapshots
even though the model-derived ``contradictions``/``gaps`` may vary. Only the
``ResearchPacket.contradictions``/``gaps`` fields come from ``complete()``,
via ``PROMPTS["research"]`` (never a hand-rolled prompt) with one allowed
structured-output repair attempt (SPEC §14.3).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable, Literal, Sequence

from pydantic import ValidationError

from app.config import settings
from app.services.draft_pipeline import CompileFailure
from app.services.draft_provider_policy import ProviderPolicyError

from .draft_prompts import (
    PROMPTS,
    ResearchEvidenceItem,
    ResearchFacet,
    ResearchModelPacket,
    ResearchPacket,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids importing rag_engine
    from .rag_engine import RAGRetrievalResult

# ---------------------------------------------------------------------------
# Pinned output types (INTERFACES.md W3-RESEARCH)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvidenceSnapshot:
    """One normalized evidence row, ready for DraftStore.insert_evidence(**asdict)."""

    label: str
    source_kind: str
    file_id: int | None
    wiki_page_id: int | None
    wiki_claim_id: int | None
    kms_entry_id: int | None
    chunk_uid: str | None
    title: str
    passage: str
    source_content_sha256: str
    retrieval_score: float
    source_updated_at: str | None
    #: Populated only for ``[D#]`` project-input snapshots minted at research
    #: time (SPEC §12.2); vault-retrieved evidence never carries it.
    draft_input_id: int | None = None


@dataclass(frozen=True)
class ResearchOutcome:
    packet: ResearchPacket
    evidence: tuple[EvidenceSnapshot, ...]
    retrieval_status: Literal["ok", "partial", "unavailable"]
    source_only: bool
    blockers: tuple[str, ...]


class ResearchError(Exception):
    """Raised when the Research stage cannot produce a valid packet."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Facet derivation (SPEC §11.2 / §12.1 role table)
# ---------------------------------------------------------------------------

# Roles that may supply candidate facts/claims worth verifying against vault
# evidence (SPEC §12.1). ``style`` is deliberately excluded: it supplies
# prose characteristics only and "never evidence".
_FACET_ROLES: frozenset[str] = frozenset(
    {"manuscript", "reference", "background", "challenge"}
)

_ROLE_RATIONALE: dict[str, str] = {
    "manuscript": (
        "Candidate claim from the manuscript; verify against vault evidence."
    ),
    "reference": (
        "Reference material asserting facts; cite and verify, not "
        "automatically true."
    ),
    "background": "Candidate background context; verify before assertion.",
    "challenge": "Disputed claim; seek confirmation or contradiction.",
}

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_MAX_FACETS_PER_INPUT = 5
_MIN_SENTENCE_CHARS = 20
_FALLBACK_QUERY_CHARS = 300


def _input_id(input_record: dict) -> int:
    value = input_record.get("input_id", input_record.get("id"))
    return int(value)


def _input_text(input_record: dict) -> str:
    return (
        input_record.get("text")
        or input_record.get("parsed_text")
        or input_record.get("content")
        or ""
    )


def _split_candidate_sentences(text: str) -> list[str]:
    """Deterministically split ``text`` into bounded candidate-claim queries."""
    collapsed = " ".join(text.split())
    if not collapsed:
        return []
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(collapsed) if s.strip()]
    substantive = [s for s in sentences if len(s) >= _MIN_SENTENCE_CHARS]
    if substantive:
        return substantive[:_MAX_FACETS_PER_INPUT]
    return [collapsed[:_FALLBACK_QUERY_CHARS]]


def _derive_facets(inputs: Sequence[dict]) -> list[ResearchFacet]:
    """Derive stable, deterministic facets from ``inputs``, honoring role.

    Ordered by input id, then by sentence order within an input, so the
    resulting facet list — and therefore every retrieval call and evidence
    label built from it — is identical across repeated runs on the same
    inputs.
    """
    facets: list[ResearchFacet] = []
    for input_record in sorted(inputs, key=_input_id):
        role = input_record.get("role")
        if role not in _FACET_ROLES:
            continue
        input_id = _input_id(input_record)
        rationale = _ROLE_RATIONALE[role]
        queries = _split_candidate_sentences(_input_text(input_record))
        for idx, query in enumerate(queries, start=1):
            facets.append(
                ResearchFacet(
                    facet_id=f"f-{role}-{input_id}-{idx}",
                    query=query,
                    source_input_ids=[input_id],
                    rationale=rationale,
                )
            )
    return facets


# ---------------------------------------------------------------------------
# Per-facet retrieval with bounded retry (SPEC §10.2)
# ---------------------------------------------------------------------------

_ALL_SOURCE_KINDS: frozenset[str] = frozenset({"document", "wiki", "kms"})
_SOURCE_KIND_ORDER: tuple[str, ...] = ("document", "wiki", "kms")
_RETRY_BACKOFF_SECONDS = 0.01


@dataclass(frozen=True)
class _FacetRetrieval:
    """Uniform shape covering both a real ``RAGRetrievalResult`` and the
    synthetic marker used when transient retries are exhausted."""

    sources: tuple
    requested_kinds: frozenset[str]
    successful_kinds: frozenset[str]
    failed_kinds: frozenset[str]


def _exhausted_retrieval() -> _FacetRetrieval:
    return _FacetRetrieval(
        sources=(),
        requested_kinds=_ALL_SOURCE_KINDS,
        successful_kinds=frozenset(),
        failed_kinds=_ALL_SOURCE_KINDS,
    )


async def _retrieve_facet(
    retrieve: Callable[..., Awaitable["RAGRetrievalResult"]],
    facet: ResearchFacet,
    vault_id: int,
    *,
    limit: int,
    retry_limit: int,
) -> _FacetRetrieval:
    """Call ``retrieve`` for one facet, retrying a raised (transient) failure
    at most ``retry_limit`` times with bounded backoff before surfacing it as
    a fully-failed retrieval for this facet — never as empty evidence."""
    attempt = 0
    while True:
        try:
            result = await retrieve(facet.query, vault_id, limit=limit)
            return _FacetRetrieval(
                sources=tuple(result.sources),
                requested_kinds=frozenset(result.requested_kinds),
                successful_kinds=frozenset(result.successful_kinds),
                failed_kinds=frozenset(result.failed_kinds),
            )
        except (CompileFailure, ProviderPolicyError):
            raise
        except Exception:
            if attempt >= retry_limit:
                return _exhausted_retrieval()
            attempt += 1
            await asyncio.sleep(_RETRY_BACKOFF_SECONDS * attempt)


def _sorted_kinds(kinds: set[str]) -> list[str]:
    return [kind for kind in _SOURCE_KIND_ORDER if kind in kinds]


def _aggregate_kinds(
    facet_results: Sequence[_FacetRetrieval],
) -> tuple[set[str], set[str], set[str]]:
    requested: set[str] = set()
    successful: set[str] = set()
    failed: set[str] = set()
    for result in facet_results:
        requested |= result.requested_kinds
        successful |= result.successful_kinds
        failed |= result.failed_kinds
    return requested, successful, failed


#: Score kinds with an absolute higher-is-better [0, 1] meaning after
#: normalization; ``fts`` (raw BM25 magnitudes) gates on its own raw scale,
#: and any other kind is never gated (fail-open) rather than guessed at.
_DISTANCE_KIND_DIVISORS: dict[str, float] = {
    "cosine_distance": 1.0,
    "dot_distance": 1.0,
    "l2_distance": 2.0,
}
_BOUNDED_KINDS: frozenset[str] = frozenset(
    {"rerank", "exact_entity", "relation", "claim_fts", "page_fts", "kms_fts",
     "positional", "hybrid"}
)


def _normalized_relevance(score_kind: str, score: float) -> float | None:
    """Typed per-kind relevance in [0, 1], higher is better (issue #1149).

    Raw retrieval scores are NOT a uniform scale: document rows mix cosine
    DISTANCE (lower better) with FTS/BM25 magnitudes, wiki scores carry
    per-row ``score_type`` decays, KMS uses positional constants. This maps
    every kind with a well-defined absolute meaning onto [0, 1]; ``fts``
    returns ``None`` (the caller gates it on its own raw threshold) and
    unknown kinds return ``None`` (never gated — a wrong polarity guess would
    drop the BEST matches, so an untyped score is passed through honestly).
    """
    divisor = _DISTANCE_KIND_DIVISORS.get(score_kind)
    if divisor is not None:
        value = 1.0 - (score / divisor)
    elif score_kind in _BOUNDED_KINDS:
        value = score
    else:
        return None
    return max(0.0, min(1.0, value))


def _label_evidence(
    facet_results: Sequence[_FacetRetrieval],
) -> list[EvidenceSnapshot]:
    """Assign stable S#/W#/K# labels in facet order (SPEC §12.2).

    Issue #1149 gates this registry: a source below the configured minimum
    relevance for its typed score kind is excluded BEFORE a label is
    assigned, and a source whose content hash was already registered by an
    earlier ELIGIBLE source is deduplicated (filter-before-mark ordering, so
    a low-scoring first duplicate can never consume the hash and suppress a
    later eligible copy). Project inputs are minted separately by
    :func:`mint_input_evidence` and are exempt by construction.

    ``[D#]`` project-input labels are minted separately by
    :func:`mint_input_evidence` and appended by :func:`run_research` AFTER the
    retrieval-status computation, so vault-retrieval availability
    (``source_only``) is tracked independently from input evidence and a
    source-only run still carries resolvable ``[D#]`` snapshots.

    Issue #436 §5 requires citation validation to *support* ``[D#]`` only when
    an explicit Draft registry is supplied, with an empty default so chat is
    unaffected; that is implemented and tested in
    ``citation_validator.calculate_citation_lexical_overlap`` /
    ``parse_draft_citations``. The Draft Room pipeline supplies that registry
    from the minted snapshots (the ``draft_input`` source kind, the
    ``draft_evidence.draft_input_id`` column, the freshness resolver for that
    family, and the ``D`` branch of the citation regex), so a model emitting
    ``[D1]`` in Draft Room now cites a snapshot the ledger can back instead of
    having the label stripped as fabricated.
    """
    doc_n = wiki_n = kms_n = 0
    evidence: list[EvidenceSnapshot] = []
    min_relevance = float(settings.draft_evidence_min_score)
    min_fts = float(settings.draft_evidence_min_fts_score)
    seen_hashes: set[str] = set()
    for result in facet_results:
        for source in result.sources:
            score_kind = getattr(source, "score_kind", "unknown") or "unknown"
            if score_kind == "fts":
                # Raw BM25 magnitudes: no absolute [0, 1] meaning, so the kind
                # gates on its own configured raw threshold.
                if float(source.score) < min_fts:
                    continue
            else:
                relevance = _normalized_relevance(score_kind, source.score)
                if relevance is not None and relevance < min_relevance:
                    continue
            if source.content_sha256 in seen_hashes:
                continue
            seen_hashes.add(source.content_sha256)
            if source.kind == "document":
                doc_n += 1
                label = f"S{doc_n}"
            elif source.kind == "wiki":
                wiki_n += 1
                label = f"W{wiki_n}"
            elif source.kind == "kms":
                kms_n += 1
                label = f"K{kms_n}"
            else:
                raise ResearchError(
                    "invalid_stage_output",
                    f"unknown source kind {source.kind!r} from retrieval",
                )
            evidence.append(
                EvidenceSnapshot(
                    label=label,
                    source_kind=source.kind,
                    file_id=source.file_id,
                    wiki_page_id=source.wiki_page_id,
                    wiki_claim_id=source.wiki_claim_id,
                    kms_entry_id=source.kms_entry_id,
                    chunk_uid=source.chunk_uid,
                    title=source.title,
                    passage=source.passage,
                    source_content_sha256=source.content_sha256,
                    retrieval_score=source.score,
                    source_updated_at=source.updated_at,
                )
            )
    return evidence


def mint_input_evidence(inputs: Sequence[dict]) -> tuple[EvidenceSnapshot, ...]:
    """Mint immutable ``[D#]`` project-input evidence snapshots (SPEC §12.2).

    Every input whose role is evidence-eligible per the §12.1 role table
    (``style`` supplies prose characteristics only and is never evidence)
    becomes one snapshot labeled ``D1..Dn`` in input-id order — the same
    deterministic order ``_derive_facets`` uses — with the full parsed text
    as its passage (bounded upstream by the intake char limits) and its
    sha256 as the content hash, so ``draft_evidence_freshness`` re-resolution
    compares against the same bytes the snapshot captured. An input whose
    parsed text is empty/whitespace is skipped: no empty-passage evidence
    rows. Labels are never renumbered within a job (SPEC §12.2).
    """
    snapshots: list[EvidenceSnapshot] = []
    ordinal = 0
    for record in sorted(inputs, key=_input_id):
        if record.get("role") not in _FACET_ROLES:
            continue
        text = _input_text(record) or ""
        if not text.strip():
            continue
        ordinal += 1
        snapshots.append(
            EvidenceSnapshot(
                label=f"D{ordinal}",
                source_kind="draft_input",
                file_id=None,
                wiki_page_id=None,
                wiki_claim_id=None,
                kms_entry_id=None,
                chunk_uid=None,
                title=f"project input #{_input_id(record)} ({record.get('role')})",
                passage=text,
                source_content_sha256=hashlib.sha256(
                    text.encode("utf-8")
                ).hexdigest(),
                retrieval_score=0.0,
                source_updated_at=None,
                draft_input_id=_input_id(record),
            )
        )
    return tuple(snapshots)


# ---------------------------------------------------------------------------
# Structured-output model call (SPEC §14.1/§14.3) — contradictions/gaps only;
# facets/evidence/retrieval status are deterministic and never taken from the
# model's output.
# ---------------------------------------------------------------------------


def _build_research_prompt(
    *, brief: dict, inputs: Sequence[dict], evidence: Sequence[EvidenceSnapshot]
) -> str:
    brief_text = json.dumps(brief, ensure_ascii=False, sort_keys=True, indent=2)
    evidence_lines = [
        f"[{ev.label}] ({ev.source_kind}) {ev.title}\n{ev.passage}" for ev in evidence
    ]
    evidence_registry = (
        "\n\n".join(evidence_lines) if evidence_lines else "(no evidence retrieved)"
    )
    upstream_lines: list[str] = []
    locked_spans_lines: list[str] = []
    for input_record in sorted(inputs, key=_input_id):
        input_id = _input_id(input_record)
        role = input_record.get("role", "unknown")
        upstream_lines.append(
            f"[input {input_id} role={role}]\n{_input_text(input_record)}"
        )
        for span in input_record.get("locked_spans") or ():
            locked_spans_lines.append(f"input {input_id}: {span}")
    upstream_artifact = "\n\n".join(upstream_lines) if upstream_lines else "(no inputs)"
    locked_spans = "\n".join(locked_spans_lines) if locked_spans_lines else "(none)"
    return PROMPTS["research"].render(
        brief=brief_text,
        evidence_registry=evidence_registry,
        locked_spans=locked_spans,
        upstream_artifact=upstream_artifact,
    )


def _parse_packet(raw: str) -> ResearchModelPacket:
    # Issue #787: the model is asked only for contradictions/gaps (the fields
    # kept from its response); legacy full-packet responses still parse
    # because pydantic ignores extra keys.
    data = json.loads(raw)
    return ResearchModelPacket.model_validate(data)


def _build_repair_prompt(original_prompt: str, invalid_output: str, error: Exception) -> str:
    return (
        f"{original_prompt}\n\n"
        "SCHEMA REPAIR: Your previous response was not valid JSON for the "
        "required schema. Return ONLY a corrected JSON object matching the "
        "schema above — no prose, no markdown fences, no chain-of-thought or "
        "explanation of the fix.\n\n"
        f"PREVIOUS INVALID OUTPUT:\n{invalid_output}\n\n"
        f"VALIDATION ERROR:\n{error}"
    )


async def _complete_packet(
    *,
    complete: Callable[..., Awaitable[str]],
    prompt: str,
) -> ResearchModelPacket:
    """Call the model, parse/validate its JSON, and allow exactly one repair
    attempt on failure (SPEC §14.3). A second invalid result raises."""
    prompt_def = PROMPTS["research"]
    raw = await complete(prompt, logical_mode=prompt_def.logical_mode, temperature=prompt_def.temperature)
    try:
        return _parse_packet(raw)
    except (json.JSONDecodeError, ValidationError) as exc:
        repair_prompt = _build_repair_prompt(prompt, raw, exc)
        raw2 = await complete(
            repair_prompt,
            logical_mode=prompt_def.logical_mode,
            temperature=prompt_def.temperature,
            attempt_kind="repair",
        )
        try:
            return _parse_packet(raw2)
        except (json.JSONDecodeError, ValidationError) as exc2:
            raise ResearchError(
                "invalid_stage_output",
                "research stage produced invalid structured output after one "
                "repair attempt",
            ) from exc2


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def run_research(
    *,
    brief: dict,
    inputs: Sequence[dict],
    vault_id: int,
    retrieve: Callable[..., Awaitable["RAGRetrievalResult"]],
    complete: Callable[..., Awaitable[str]],
    limit: int,
    retry_limit: int,
) -> ResearchOutcome:
    """Run the Research stage (SPEC §11.2).

    Retrieves each derived facet separately via ``retrieve`` (never
    ``rag_engine._execute_retrieval``), snapshots the results into
    label-stable :class:`EvidenceSnapshot` rows, and — only when at least one
    piece of evidence was retrieved — calls ``complete`` once (with one
    allowed structured-output repair) to derive ``contradictions``/``gaps``
    grounded in that evidence. Facets, evidence, and retrieval status are
    always deterministic and never overridden by the model's output.
    """
    facets = _derive_facets(inputs)

    facet_results = [
        await _retrieve_facet(
            retrieve, facet, vault_id, limit=limit, retry_limit=retry_limit
        )
        for facet in facets
    ]

    evidence = _label_evidence(facet_results)
    requested_kinds, successful_kinds, failed_kinds = _aggregate_kinds(facet_results)
    any_failed = bool(failed_kinds)

    if evidence:
        if any_failed:
            retrieval_status: Literal["ok", "partial", "unavailable"] = "partial"
            blockers: tuple[str, ...] = ("retrieval_partial",)
            source_only = False
        else:
            retrieval_status = "ok"
            blockers = ()
            source_only = False
    else:
        if any_failed:
            retrieval_status = "unavailable"
            blockers = ("retrieval_unavailable",)
            source_only = False
        else:
            retrieval_status = "ok"
            blockers = ()
            source_only = True

    requested_list = _sorted_kinds(requested_kinds)
    successful_list = _sorted_kinds(successful_kinds)
    failed_list = _sorted_kinds(failed_kinds)

    # Input evidence is tracked independently from vault retrieval: the
    # ``source_only``/``retrieval_status`` computation above reflects the
    # vault only, while every eligible project input still becomes a
    # resolvable ``[D#]`` snapshot (SPEC §12.2) so citations and rewrite
    # context survive a source-only run.
    input_evidence = mint_input_evidence(inputs)

    def _evidence_items(snapshots: Sequence[EvidenceSnapshot]) -> list[ResearchEvidenceItem]:
        return [
            ResearchEvidenceItem(
                label=ev.label,
                kind=ev.source_kind,
                title=ev.title,
                passage=ev.passage,
                chunk_ref=ev.chunk_uid,
                observed_at=ev.source_updated_at,
                retrieval_score=ev.retrieval_score,
                content_sha256=ev.source_content_sha256,
                file_id=ev.file_id,
                chunk_uid=ev.chunk_uid,
                wiki_page_id=ev.wiki_page_id,
                wiki_claim_id=ev.wiki_claim_id,
                kms_entry_id=ev.kms_entry_id,
                draft_input_id=ev.draft_input_id,
            )
            for ev in snapshots
        ]

    if not evidence:
        # Nothing retrieved (genuinely empty vault or full outage) — nothing
        # for the model to reason about, so skip the model call entirely
        # rather than risk it fabricating contradictions/gaps from nothing.
        # The minted ``[D#]`` input snapshots still ship so uploaded sources
        # remain citable evidence even here.
        packet = ResearchPacket(
            facets=facets,
            retrieval_status=retrieval_status,
            requested_source_kinds=requested_list,
            successful_source_kinds=successful_list,
            failed_source_kinds=failed_list,
            evidence=_evidence_items(input_evidence),
            contradictions=[],
            gaps=[],
            source_only=source_only,
        )
        return ResearchOutcome(
            packet=packet,
            evidence=input_evidence,
            retrieval_status=retrieval_status,
            source_only=source_only,
            blockers=blockers,
        )

    evidence_items = _evidence_items(evidence) + _evidence_items(input_evidence)

    prompt = _build_research_prompt(brief=brief, inputs=inputs, evidence=evidence)
    model_packet = await _complete_packet(complete=complete, prompt=prompt)

    # Issue #787: explicit construction (never model_copy on the narrow
    # model) so the persisted artifact keeps every deterministic field and
    # the assembled packet is re-validated.
    packet = ResearchPacket(
        facets=facets,
        retrieval_status=retrieval_status,
        requested_source_kinds=requested_list,
        successful_source_kinds=successful_list,
        failed_source_kinds=failed_list,
        evidence=evidence_items,
        contradictions=model_packet.contradictions,
        gaps=model_packet.gaps,
        source_only=source_only,
    )
    return ResearchOutcome(
        packet=packet,
        evidence=tuple(evidence) + input_evidence,
        retrieval_status=retrieval_status,
        source_only=source_only,
        blockers=blockers,
    )
