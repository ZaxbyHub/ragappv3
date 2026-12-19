"""Citation validation and repair for assistant responses.

Parses ``[S#]`` (document), ``[M#]`` (memory), ``[W#]`` (wiki), ``[K#]``
(KMS), and ``[D#]`` (Draft Room input) citation labels from assistant/draft
output, validates them against the available source/memory/wiki/kms/draft
labels, and repairs or strips invalid references before the response is
streamed to the client or persisted to chat history.

``[D#]`` (Draft Room project inputs) validates only when an explicit Draft
input registry is supplied by the caller (``draft_count`` /
``draft_inputs``); the default registry is empty, so with no registry
supplied ``[D#]`` is treated as invalid exactly like any other unknown label
— this preserves existing chat behavior unchanged.

Design goals:
- Never modify content during token streaming (UX guarantee).
- Run a single repair pass on the *complete* assistant text before save.
- Be deterministic and side-effect free so unit tests remain stable.
- Backward compatible: existing callers that only use S/M continue to work.
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# Match [S<digits>], [M<digits>], [W<digits>], [K<digits>], and [D<digits>]
# anywhere in text. Case-sensitive: S/M/W/K/D only — lowercase variants are
# treated as plain text.
_CITATION_RE = re.compile(r"\[(S|M|W|K|D)(\d+)\]")


@dataclass(frozen=True)
class CitationValidationResult:
    """Outcome of validating citations in an assistant response."""

    repaired_content: str
    valid_citations: Tuple[str, ...]
    invalid_citations: Tuple[str, ...]
    invalid_stripped: bool
    has_evidence: bool
    has_any_citation: bool
    uncited_factual_warning: bool
    invalid_wiki_citations: Tuple[str, ...] = field(default=())
    invalid_kms_citations: Tuple[str, ...] = field(default=())
    # [D#] labels rejected because no/insufficient Draft input registry was
    # supplied (see draft_count on validate_and_repair_citations).
    invalid_draft_citations: Tuple[str, ...] = field(default=())
    # Per-citation confidence scores [0.0, 1.0] — populated by score_citations().
    citation_confidence: Dict[str, float] = field(default_factory=dict)
    # Answer sentences that have no citation AND low overlap with all sources.
    unverifiable_claims: Tuple[str, ...] = field(default_factory=lambda: ())


def _labels_from_count(prefix: str, count: int) -> set[str]:
    """Build the contiguous label set 1..count for the given prefix."""
    return {f"{prefix}{i}" for i in range(1, count + 1)}


# The exact refusal sentence the default prompt prescribes (issue #709 /
# TQ-instruction-batch-4-11). prompt_builder embeds this constant in
# CITATION_INSTRUCTION so the prompt and the refusal detector below share ONE
# wording instead of drifting apart.
PROMPT_REFUSAL_SENTENCE = "This information is not available in the provided context."

# Substrings that mark an answer as a no-match refusal rather than factual
# claims. Includes the shared prompt sentence's key fragments plus
# "provided documents" so paraphrases of the instructed wording are caught.
REFUSAL_PHRASES = (
    "not available in the retrieved",
    "not available in the provided context",
    "not available in the provided documents",
    "i don't have enough",
    "no relevant",
    "the retrieved documents",
)


_LABEL_FORMAT_RE = re.compile(r"^([SMWKD])(\d+)$")


def _labels_from_items(
    items: Sequence[dict], prefix: str, key: str
) -> set[str]:
    """Extract the ACTUAL set of labels present on evidence items.

    Issue #510 AC-15 (#258 ENH-014 / DD-rag-003): citation validity is
    membership in the real label set, never a contiguous 1..max-index range
    guessed from the highest number seen — sparse labelings (S2, S4 present)
    must not make phantom labels (S1, S3) valid.
    """
    labels: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        label = it.get(key)
        if not isinstance(label, str):
            continue
        m = _LABEL_FORMAT_RE.match(label)
        if m and m.group(1) == prefix:
            labels.add(label)
    return labels


_CODE_SPAN_RE = re.compile(
    r"```.*?```|~~~.*?~~~|~~~~.*?~~~~|`[^`\n]*`",
    re.DOTALL,
)
_CODE_PLACEHOLDER_RE = re.compile("\x00(\\d+)\x01")


def _mask_code_regions(text: str) -> tuple[str, list[str]]:
    """Replace fenced and inline code spans with opaque placeholders."""
    spans: list[str] = []

    def _stash(match: re.Match) -> str:
        spans.append(match.group(0))
        return f"\x00{len(spans) - 1}\x01"

    return _CODE_SPAN_RE.sub(_stash, text), spans


def _unmask_code_regions(text: str, spans: list[str]) -> str:
    return _CODE_PLACEHOLDER_RE.sub(
        lambda m: spans[int(m.group(1))], text
    )


def _looks_factual(content: str) -> bool:
    """Heuristic: does the content look like it contains factual claims?

    True when the content has more than two sentences and is not a "no-match"
    refusal. Used to decide whether an answer with zero citations should be
    flagged when document/memory/wiki evidence is present.
    """
    if not content or len(content) < 80:
        return False
    lower = content.lower()
    if any(p in lower for p in REFUSAL_PHRASES):
        return False
    # Count sentence-terminating punctuation.
    return sum(1 for ch in content if ch in ".!?") >= 2


def validate_and_repair_citations(
    content: str,
    *,
    source_count: int,
    memory_count: int,
    wiki_count: int = 0,
    kms_count: int = 0,
    draft_count: int = 0,
    source_labels: Optional[set] = None,
    memory_labels: Optional[set] = None,
    wiki_labels: Optional[set] = None,
    kms_labels: Optional[set] = None,
    draft_labels: Optional[set] = None,
) -> CitationValidationResult:
    """Validate ``[S#]``, ``[M#]``, ``[W#]``, ``[K#]``, and ``[D#]`` citations in ``content``.

    Args:
        content: Complete assistant response text.
        source_count: Number of document sources available (label range S1..SN).
        memory_count: Number of memories available (label range M1..MN).
        wiki_count: Number of wiki evidence items available (range W1..WN).
            Defaults to 0 for backward compatibility — W citations will be
            treated as invalid when wiki_count is 0.
        kms_count: Number of KMS evidence items available (range K1..KN).
            Defaults to 0 for backward compatibility — K citations will be
            treated as invalid when kms_count is 0.
        draft_count: Number of Draft Room project inputs available (range
            D1..DN). Defaults to 0 — with no explicit Draft input registry
            supplied, [D#] citations are treated as invalid exactly as they
            were before Draft Room support was added. This keeps existing
            chat behavior unchanged; only Draft Room call sites should ever
            pass a non-zero value.
        source_labels/memory_labels/wiki_labels/kms_labels/draft_labels:
            Explicit label SETS (issue #510 AC-15). When provided they
            override the count-derived contiguous ranges, so validity is
            actual-set membership rather than a guessed 1..max range.

    Returns:
        CitationValidationResult with the repaired content, the set of valid
        and invalid labels found, and flags about evidence/warning state.
    """
    if not content:
        return CitationValidationResult(
            repaired_content="",
            valid_citations=(),
            invalid_citations=(),
            invalid_stripped=False,
            has_evidence=source_count > 0 or memory_count > 0 or wiki_count > 0 or kms_count > 0 or draft_count > 0,
            has_any_citation=False,
            uncited_factual_warning=False,
            invalid_wiki_citations=(),
            invalid_kms_citations=(),
            invalid_draft_citations=(),
        )

    valid_s = source_labels if source_labels is not None else _labels_from_count("S", source_count)
    valid_m = memory_labels if memory_labels is not None else _labels_from_count("M", memory_count)
    valid_w = wiki_labels if wiki_labels is not None else _labels_from_count("W", wiki_count)
    valid_k = kms_labels if kms_labels is not None else _labels_from_count("K", kms_count)
    valid_d = draft_labels if draft_labels is not None else _labels_from_count("D", draft_count)

    # Mask fenced and inline code BEFORE any repair (issue #510 CITE-001):
    # a citation-looking token inside code is literal code content, and the
    # whitespace tidy must never reflow code/string bytes. Code regions are
    # re-injected verbatim after the repair.
    masked, code_spans = _mask_code_regions(content)

    valid: List[str] = []
    invalid: List[str] = []
    invalid_wiki: List[str] = []
    invalid_kms: List[str] = []
    invalid_draft: List[str] = []

    def _replacer(match: re.Match) -> str:
        prefix, num = match.group(1), match.group(2)
        label = f"{prefix}{num}"
        is_valid = (
            (prefix == "S" and label in valid_s)
            or (prefix == "M" and label in valid_m)
            or (prefix == "W" and label in valid_w)
            or (prefix == "K" and label in valid_k)
            or (prefix == "D" and label in valid_d)
        )
        if is_valid:
            valid.append(label)
            return match.group(0)
        invalid.append(label)
        if prefix == "W":
            invalid_wiki.append(label)
        elif prefix == "K":
            invalid_kms.append(label)
        elif prefix == "D":
            invalid_draft.append(label)
        # Strip the invalid citation. Leave a single space so words don't merge.
        return ""

    repaired = _CITATION_RE.sub(_replacer, masked)
    if invalid:
        # Only tidy whitespace when an invalid citation was actually stripped,
        # and do it non-destructively on the code-masked text. Collapse runs
        # of spaces/tabs only mid-line (preceded by a non-space char) so
        # leading code indentation is preserved, and only drop spaces/tabs —
        # never newlines — left before sentence punctuation. Content with no
        # stripped citations is returned verbatim (modulo a trailing strip),
        # so code blocks are never mangled (issue #510 CITE-001: fenced and
        # inline code regions are masked above and re-injected byte-identical
        # below, so returned/saved code always matches the generated code).
        repaired = re.sub(r"(?<=\S)[ \t]{2,}", " ", repaired)
        repaired = re.sub(r"[ \t]+([.,;:!?])", r"\1", repaired)
    repaired = _unmask_code_regions(repaired.strip(), code_spans)

    has_evidence = (
        source_count > 0
        or memory_count > 0
        or wiki_count > 0
        or kms_count > 0
        or draft_count > 0
        or bool(valid_s)
        or bool(valid_m)
        or bool(valid_w)
        or bool(valid_k)
        or bool(valid_d)
    )
    has_any_citation = bool(valid)
    uncited_factual_warning = (
        has_evidence
        and not has_any_citation
        and _looks_factual(repaired)
    )

    return CitationValidationResult(
        repaired_content=repaired,
        valid_citations=tuple(dict.fromkeys(valid)),
        invalid_citations=tuple(dict.fromkeys(invalid)),
        invalid_stripped=bool(invalid),
        has_evidence=has_evidence,
        has_any_citation=has_any_citation,
        uncited_factual_warning=uncited_factual_warning,
        invalid_wiki_citations=tuple(dict.fromkeys(invalid_wiki)),
        invalid_kms_citations=tuple(dict.fromkeys(invalid_kms)),
        invalid_draft_citations=tuple(dict.fromkeys(invalid_draft)),
    )


def parse_citations(content: str) -> Tuple[List[str], List[str]]:
    """Return (sources_cited, memories_cited) labels as encountered, deduped.

    Useful for tests and for trace instrumentation. Order matches first
    occurrence in ``content``. Signature unchanged for backward compatibility.
    [W#], [K#], and [D#] citations are ignored here — use
    parse_wiki_citations(), parse_kms_citations(), or parse_draft_citations()
    instead.
    """
    sources: List[str] = []
    memories: List[str] = []
    for m in _CITATION_RE.finditer(content or ""):
        label = f"{m.group(1)}{m.group(2)}"
        if m.group(1) == "S" and label not in sources:
            sources.append(label)
        elif m.group(1) == "M" and label not in memories:
            memories.append(label)
    return sources, memories


def parse_wiki_citations(content: str) -> List[str]:
    """Return [W#] labels found in content, deduped, in first-occurrence order."""
    wikis: List[str] = []
    for m in _CITATION_RE.finditer(content or ""):
        if m.group(1) == "W":
            label = f"W{m.group(2)}"
            if label not in wikis:
                wikis.append(label)
    return wikis


def parse_kms_citations(content: str) -> List[str]:
    """Return [K#] labels found in content, deduped, in first-occurrence order."""
    kms: List[str] = []
    for m in _CITATION_RE.finditer(content or ""):
        if m.group(1) == "K":
            label = f"K{m.group(2)}"
            if label not in kms:
                kms.append(label)
    return kms


def parse_draft_citations(content: str) -> List[str]:
    """Return [D#] labels found in content, deduped, in first-occurrence order.

    Mirrors ``parse_wiki_citations``/``parse_kms_citations`` for symmetry.
    [D#] labels denote Draft Room project inputs; they carry no special
    meaning here beyond being parsed — validity still depends on the caller
    supplying a Draft input registry to ``validate_and_repair_citations`` or
    ``repair_against_sources_and_memories``.
    """
    drafts: List[str] = []
    for m in _CITATION_RE.finditer(content or ""):
        if m.group(1) == "D":
            label = f"D{m.group(2)}"
            if label not in drafts:
                drafts.append(label)
    return drafts


def labels_for_sources(sources: Iterable[dict]) -> List[str]:
    """Return the source_label values for an iterable of source dicts."""
    out: List[str] = []
    for s in sources:
        label = s.get("source_label") if isinstance(s, dict) else None
        if label:
            out.append(label)
    return out


def labels_for_memories(memories: Iterable[dict]) -> List[str]:
    """Return the memory_label values for an iterable of memory dicts."""
    out: List[str] = []
    for m in memories:
        label = m.get("memory_label") if isinstance(m, dict) else None
        if label:
            out.append(label)
    return out


def _tokenize(text: str) -> Set[str]:
    """Lowercase token set for a text: strip punctuation, split on whitespace."""
    table = str.maketrans("", "", string.punctuation)
    cleaned = text.translate(table).lower()
    return set(cleaned.split())


def _jaccard(tokens_a: Set[str], tokens_b: Set[str]) -> float:
    """Jaccard coefficient between two token sets. Returns 0 when both are empty."""
    if not tokens_a and not tokens_b:
        return 0.0
    intersection = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return intersection / union if union else 0.0


# -------------------------------------------------------------------------- #
# Sentence-split helpers (mirrors context_distiller logic for consistency)
# -------------------------------------------------------------------------- #
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")

#: A standalone ordered/unordered list marker fragment: digits, a single
#: letter, or a roman numeral followed by ``.`` or ``)`` (issue #1153 AC2 —
#: such fragments are sentence-splitters' artifacts, never claims).
_LIST_MARKER_RE = re.compile(r"^(?:\d{1,3}|[a-z]|[ivxlcdm]{1,5})[.)]$", re.IGNORECASE)
#: The same marker dangling at the END of a fragment (a lead-in line such as
#: "Consider these findings:\n1." keeps its sentence text but the marker tail
#: belongs to the FOLLOWING list sentence).
_TRAILING_MARKER_RE = re.compile(r"\n((?:\d{1,3}|[a-z]|[ivxlcdm]{1,5})[.)])\s*$", re.IGNORECASE)


def _merge_list_markers(fragments: List[str]) -> List[str]:
    """Fold sentence-splitter list-marker artifacts into their list sentences.

    ``_SENTENCE_RE`` splits after ``.``+whitespace, so an ordered list item
    ("1. Zebras migrate.") yields a standalone ``"1."`` fragment, and a
    lead-in line ending in ":\n1." keeps the marker dangling on the header
    fragment. Both are artifacts of splitting, not claims: a standalone
    marker is prepended to the following fragment, and a dangling marker
    tail is detached from its header and likewise prepended. Sentence text
    itself is never dropped or reordered (issue #1153 AC2).
    """
    out: List[str] = []
    # The pending marker run is kept as a list and joined only when consumed.
    # The previous string form re-concatenated and re-stripped the whole run on
    # every marker (quadratic on "1. 2. 3. ..." runs). Every part appended is a
    # marker: ``trailing`` is a regex capture without whitespace, and a
    # standalone ``piece`` matched ``_LIST_MARKER_RE`` so it starts with a
    # non-space and can only carry trailing whitespace ("1.\n", since ``$``
    # allows a final newline). For such a part, ``(s + " " + p).strip()`` equals
    # ``s + " " + p.rstrip()`` (and ``p.rstrip()`` when ``s`` is empty), so
    # joining ``rstrip()``-ped parts with one space is byte-identical.
    pending_parts: List[str] = []
    for fragment in fragments:
        piece = fragment
        # Detach a marker tail dangling on the current fragment first — the
        # detached marker belongs to the NEXT fragment, not this one.
        tail_match = _TRAILING_MARKER_RE.search(piece)
        if tail_match:
            header = piece[: tail_match.start()].rstrip()
            trailing = tail_match.group(1)
            if header:
                # Attach any markers already pending to THIS header sentence
                # (preserving document order), then carry the dangling
                # trailing marker to the next fragment. This keeps a leading
                # "1." with its "Intro:" header instead of moving it past the
                # header text (review r2: "1. Intro:" not "Intro:", "1. 2. …").
                out.append(
                    (" ".join(pending_parts) + " " + header)
                    if pending_parts
                    else header
                )
                pending_parts = [trailing]
            else:
                # No header text: the dangling marker continues the pending
                # run, keeping any earlier pending markers in order.
                pending_parts.append(trailing)
            continue
        if _LIST_MARKER_RE.match(piece):
            # Standalone marker: append to the pending run (preserving order)
            # so consecutive markers fold as "1. 2. 3." rather than reversed.
            pending_parts.append(piece.rstrip())
            continue
        if pending_parts:
            out.append(" ".join(pending_parts) + " " + piece)
            pending_parts = []
        else:
            out.append(piece)
    if pending_parts and out:
        # A trailing marker with nothing after it: keep it attached to the
        # last sentence rather than dropping content.
        out[-1] = (out[-1] + " " + " ".join(pending_parts)).strip()
    elif pending_parts:
        out.append(" ".join(pending_parts))
    return out


def _split_sentences(text: str) -> List[str]:
    """Split text into sentence strings, stripping leading whitespace.

    List-marker artifacts are folded back into their list sentences so every
    returned sentence is a whole claim (issue #1153 AC2).
    """
    if not text:
        return []
    raw = [s.strip() for s in _SENTENCE_RE.split(text) if s.strip()]
    return _merge_list_markers(raw)


# -------------------------------------------------------------------------- #
# Jaccard-based citation confidence
# -------------------------------------------------------------------------- #

#: Default Jaccard threshold below which an uncited sentence is "unverifiable".
UNVERIFIABLE_THRESHOLD = 0.15


def _sentence_overlap(claim_sentence: str, source_text: str) -> float:
    """Jaccard token overlap between a claim sentence and a source text.

    Uses the full source_text (all distilled content for that source index).
    Optionally a caller may supply a tighter span via ``source_span`` when
    provenance character offsets are available — but for the base case we
    compare against the full source text so every cited sentence has at least
    one overlapping source by construction.
    """
    claim_tokens = _tokenize(claim_sentence)
    source_tokens = _tokenize(source_text)
    return _jaccard(claim_tokens, source_tokens)


def _best_overlap_for_claim(
    claim_sentence: str, source_texts: Sequence[str]
) -> float:
    """Maximum Jaccard overlap between a claim sentence and any source text."""
    if not source_texts:
        return 0.0
    return max(_sentence_overlap(claim_sentence, src) for src in source_texts)


def _compute_citation_confidence(
    content: str,
    valid_citations: Sequence[str],
    source_texts: Sequence[str],
) -> Dict[str, float]:
    """Compute Jaccard-based confidence per valid citation label.

    Algorithm:
      1. Split the answer content into sentences (sentence-boundary aware).
      2. For each valid [S#] label, find the *first* sentence that contains it
         → that is the "claim sentence" for this citation.
      3. Look up the cited source text (sources[source_num - 1]).
      4. Score = Jaccard(claim_sentence tokens, source_text tokens).

    Returns a dict mapping label (e.g. "S1") → confidence score [0.0, 1.0].
    """
    if not valid_citations or not source_texts:
        return {}

    sentences = _split_sentences(content)
    label_to_sentence: Dict[str, str] = {}
    for sentence in sentences:
        for match in _CITATION_RE.finditer(sentence):
            label = f"{match.group(1)}{match.group(2)}"
            if label not in label_to_sentence:
                label_to_sentence[label] = sentence

    confidences: Dict[str, float] = {}
    for label in valid_citations:
        prefix = label[0]
        if prefix != "S":
            continue
        try:
            idx = int(label[1:]) - 1
        except ValueError:
            continue
        if idx < 0 or idx >= len(source_texts):
            continue
        claim = label_to_sentence.get(label, "")
        if not claim:
            continue
        source_text = source_texts[idx]
        confidences[label] = _sentence_overlap(claim, source_text)

    return confidences


def _find_unverifiable_claims(
    content: str,
    valid_citations: Sequence[str],
    source_texts: Sequence[str],
    threshold: float = UNVERIFIABLE_THRESHOLD,
) -> List[str]:
    """Return answer sentences (claims) that have no citation and low source overlap.

    Unverifiable claims are factual-sounding sentences that:
      - Have no [S#]/[M#]/[W#]/[K#] citation, AND
      - Score below ``threshold`` Jaccard overlap against *every* retrieved source.

    Returns sentences in document order (first-occurrence order).
    """
    if not _looks_factual(content) or not source_texts:
        return []

    cited_labels: Set[str] = set()
    for m in _CITATION_RE.finditer(content):
        cited_labels.add(f"{m.group(1)}{m.group(2)}")

    unverifiable: List[str] = []
    seen_uncited: Set[str] = set()
    for sentence in _split_sentences(content):
        if _CITATION_RE.search(sentence):
            continue
        if sentence in seen_uncited:
            continue
        seen_uncited.add(sentence)
        best = _best_overlap_for_claim(sentence, source_texts)
        if best < threshold:
            unverifiable.append(sentence)

    return unverifiable


def score_citations(
    content: str,
    source_texts: Sequence[str],
    sentence_provenance: Optional[Sequence[object]] = None,
    support_texts_by_label: Optional[Mapping[str, str]] = None,
) -> CitationValidationResult:
    """Compute citation confidence scores and unverifiable-claims list.

    This is a pure, side-effect-free extension to ``validate_and_repair_citations``.
    It adds:
      - ``citation_confidence``: Jaccard overlap score per valid [S#] citation,
        plus one entry per non-S label supplied in ``support_texts_by_label``
        that is actually cited in the content (issue #714: per-sentence support
        scoring for the memory/wiki/KMS families).
      - ``unverifiable_claims``: answer sentences with no citation AND low overlap
        (document sources only — unchanged by the registry).

    All scores are lexical-overlap diagnostics, never verification: a high score
    says the claim sentence shares words with the cited evidence body, nothing
    more. For the non-S families, registry membership IS the validity gate — the
    caller builds the registry from offered-and-cited evidence (the same
    label-membership base as ``repair_against_sources_and_memories``), so phantom
    labels never score. An empty registry body scores a natural 0.0 (flagged,
    not omitted).

    Callers that only need valid/invalid citation labels should continue calling
    ``validate_and_repair_citations`` directly.

    Args:
        content: Complete assistant response text.
        source_texts: Texts of the retrieved document sources, in order
            (sources[0] → S1, sources[1] → S2, …).
        sentence_provenance: Optional task-2.1 sentence provenance list
            (SentenceProvenance NamedTuples). When supplied the function may use
            provenance character offsets to narrow the source span used for
            overlap scoring. Currently unused in v1 (reserved for future use);
            the full source text is used for lexical overlap.
        support_texts_by_label: Optional mapping from a non-S citation label
            (e.g. ``"M1"``, ``"W2"``, ``"K3"``) to the evidence BODY text the
            prompt rendered for that label. Bodies only — rendered headers embed
            the label token itself, which would contaminate the token sets and
            inflate every overlap. Labels not cited in ``content`` are omitted.

    Returns:
        A CitationValidationResult (created from a minimal valid result) that
        carries ``citation_confidence`` and ``unverifiable_claims``. The result
        is not repaired (repaired_content == content); use
        ``validate_and_repair_citations`` separately when repair is also needed.
        ``valid_citations``/``has_any_citation`` remain document-[S#]-scoped;
        only ``citation_confidence`` spans all supplied families.
    """
    if not content:
        return CitationValidationResult(
            repaired_content="",
            valid_citations=(),
            invalid_citations=(),
            invalid_stripped=False,
            has_evidence=bool(source_texts),
            has_any_citation=False,
            uncited_factual_warning=False,
            citation_confidence={},
            unverifiable_claims=(),
        )

    valid_s = {f"S{i}" for i in range(1, len(source_texts) + 1)}
    valid: List[str] = []
    for m in _CITATION_RE.finditer(content):
        label = f"{m.group(1)}{m.group(2)}"
        if label not in valid and m.group(1) == "S" and label in valid_s:
            valid.append(label)
    valid_citations = tuple(dict.fromkeys(valid))

    citation_confidence = _compute_citation_confidence(
        content, valid_citations, source_texts
    )
    unverifiable = _find_unverifiable_claims(
        content, valid_citations, source_texts
    )

    if support_texts_by_label:
        registry_sentences: Dict[str, str] = {}
        for sentence in _split_sentences(content):
            for match in _CITATION_RE.finditer(sentence):
                label = f"{match.group(1)}{match.group(2)}"
                if label not in registry_sentences:
                    registry_sentences[label] = sentence
        for label, text in support_texts_by_label.items():
            if label in citation_confidence:
                continue
            claim = registry_sentences.get(label)
            if claim is None:
                continue
            citation_confidence[label] = _sentence_overlap(claim, text or "")

    return CitationValidationResult(
        repaired_content=content,
        valid_citations=valid_citations,
        invalid_citations=(),
        invalid_stripped=False,
        has_evidence=bool(source_texts),
        has_any_citation=bool(valid_citations),
        uncited_factual_warning=False,
        citation_confidence=citation_confidence,
        unverifiable_claims=tuple(unverifiable),
    )


def repair_against_sources_and_memories(
    content: str,
    sources: Sequence[dict],
    memories: Sequence[dict],
    wiki_evidence: Optional[Sequence[dict]] = None,
    kms_evidence: Optional[Sequence[dict]] = None,
    draft_inputs: Optional[Sequence[dict]] = None,
) -> CitationValidationResult:
    """Convenience: derive label SETS from source/memory/wiki/kms/draft dicts, then validate.

    Sources are expected to use 1-based ``source_label`` like ``S1``.
    Memories are expected to use 1-based ``memory_label`` like ``M1``.
    Wiki evidence items are expected to use 1-based ``wiki_label`` like ``W1``.
    KMS evidence items are expected to use 1-based ``kms_label`` like ``K1``.
    ``draft_inputs`` items are expected to use 1-based ``draft_label`` like
    ``D1``; this is an opt-in Draft Room registry.

    Issue #510 AC-15 (#258 ENH-014 / DD-rag-003): validity is the ACTUAL set
    of labels present on the evidence — sparse labelings (e.g. only S2 and
    S4) validate exactly those labels; phantom labels in the gaps (S1, S3)
    are invalid. Previously a max-index count inflated the valid set to a
    contiguous 1..N range.

    ``draft_inputs`` defaults to ``None`` (no Draft input registry), which
    yields an empty draft label set and preserves existing chat behavior —
    [D#] citations remain invalid unless a caller explicitly supplies
    ``draft_inputs``.
    """
    source_label_set = _labels_from_items(sources, "S", "source_label")
    memory_label_set = _labels_from_items(memories, "M", "memory_label")

    return validate_and_repair_citations(
        content,
        source_count=len(source_label_set),
        memory_count=len(memory_label_set),
        wiki_count=len(_labels_from_items(wiki_evidence or [], "W", "wiki_label")),
        kms_count=len(_labels_from_items(kms_evidence or [], "K", "kms_label")),
        draft_count=len(_labels_from_items(draft_inputs or [], "D", "draft_label")),
        source_labels=source_label_set,
        memory_labels=memory_label_set,
        wiki_labels=_labels_from_items(wiki_evidence or [], "W", "wiki_label"),
        kms_labels=_labels_from_items(kms_evidence or [], "K", "kms_label"),
        draft_labels=_labels_from_items(draft_inputs or [], "D", "draft_label"),
    )


def calculate_citation_lexical_overlap(
    content: str,
    passages_by_label: Mapping[str, str],
) -> Dict[str, float]:
    """Compute per-citation LEXICAL OVERLAP ONLY between claims and passages.

    For each citation label present in ``passages_by_label`` (e.g. Draft Room
    ``[D#]`` labels), this finds the first sentence in ``content`` that
    contains that label and computes the Jaccard token overlap between that
    sentence and the labeled passage text.

    This is purely a lexical (word-overlap) measurement. It is NOT support,
    NOT confidence, NOT correctness, and NOT entailment, and it MUST NEVER be
    used as a claim verdict (e.g. to decide "supported"/"unsupported"/
    "contradicted"). It only answers whether nearby claim words overlap the
    labeled passage's words — nothing about whether the passage actually
    substantiates the claim.

    Args:
        content: Complete text containing citation labels such as "[D1]".
        passages_by_label: Mapping from citation label (e.g. "D1") to the
            full passage text associated with that label.

    Returns:
        dict mapping label -> Jaccard overlap score in [0.0, 1.0], for every
        label in ``passages_by_label`` that is actually cited in ``content``.
        Labels with no citation in ``content`` are omitted.
    """
    if not content or not passages_by_label:
        return {}

    label_to_sentence: Dict[str, str] = {}
    for sentence in _split_sentences(content):
        for match in _CITATION_RE.finditer(sentence):
            label = f"{match.group(1)}{match.group(2)}"
            if label not in label_to_sentence:
                label_to_sentence[label] = sentence

    scores: Dict[str, float] = {}
    for label, passage in passages_by_label.items():
        claim_sentence = label_to_sentence.get(label)
        if not claim_sentence:
            continue
        scores[label] = _sentence_overlap(claim_sentence, passage or "")
    return scores


__all__ = [
    "CitationValidationResult",
    "validate_and_repair_citations",
    "parse_citations",
    "parse_wiki_citations",
    "parse_kms_citations",
    "parse_draft_citations",
    "labels_for_sources",
    "labels_for_memories",
    "repair_against_sources_and_memories",
    "score_citations",
    "calculate_citation_lexical_overlap",
    "UNVERIFIABLE_THRESHOLD",
]
