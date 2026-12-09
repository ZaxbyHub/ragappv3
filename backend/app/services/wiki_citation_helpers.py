"""
Lightweight helpers for mapping [S#]/[M#]/[W#] citation labels to source dicts.

Kept in a separate module with no heavy imports so it can be tested
independently of the FastAPI/auth import chain.
"""

import bisect
import json
import re
from typing import Any, Dict, List, Optional

_CITE_RE = re.compile(r"\[(S|M|W)(\d+)\]")
_CITE_STRIP = re.compile(r"\[(?:S|M|W)\d+\]")


def build_per_claim_sources(
    answer: str,
    doc_sources: List[Dict[str, Any]],
    memories_as_dicts: List[Dict[str, Any]],
    wiki_refs: List[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Parse [S#]/[M#]/[W#] labels in each sentence and map them to source objects.

    Returns per_claim_sources: {sentence_text: [source_dicts]} for sentences that
    have at least one citation. Keys are citation-stripped so they match the
    sentence text produced by extract_entities_from_text when citations are
    pre-stripped from the assistant answer before extraction.

    Citation-only trailing segments (e.g. "[S1]" appearing as a standalone
    sentence after splitting on sentence boundaries) are merged back into the
    preceding factual sentence so their citations are properly attributed.
    """
    mem_by_num: Dict[str, Dict[str, Any]] = {}
    for m in memories_as_dicts:
        label = m.get("memory_label", "")
        if label.startswith("M") and label[1:].isdigit():
            mem_by_num[label[1:]] = m

    wiki_by_num: Dict[str, Dict[str, Any]] = {}
    for w in wiki_refs:
        label = w.get("wiki_label", "")
        if label.startswith("W") and label[1:].isdigit():
            wiki_by_num[label[1:]] = w

    # Pattern that matches a citation block at the very start of a segment,
    # e.g. "[S1] " or "[S1][M2] " before any factual text.
    _LEADING_CITES_RE = re.compile(r"^((?:\[(?:S|M|W)\d+\]\s*)+)(.*)", re.DOTALL)

    result: Dict[str, List[Dict[str, Any]]] = {}
    raw_segments = re.split(r"(?<=[.!?])\s+", answer.strip())

    # Build groups: (key_text, [(prefix, num_str), ...])
    # Citations at the START of a segment after a sentence-boundary split are
    # trailing citations for the PREVIOUS sentence (the split consumed the period
    # and following space, leaving "[S1]" stranded at the head of the next chunk).
    # Citations inline in or at the end of the factual content belong to the
    # current sentence.
    groups: List[tuple] = []  # (key_text, [(prefix, num_str)])

    for seg in raw_segments:
        seg = seg.strip()
        if not seg:
            continue

        # Peel off any leading citation block.
        lm = _LEADING_CITES_RE.match(seg)
        if lm:
            leading_part = lm.group(1).strip()
            factual_part = lm.group(2).strip()
        else:
            leading_part = ""
            factual_part = seg

        # Attribute leading citations to the PREVIOUS group (they are trailing
        # citations that landed in front of the next sentence after the split).
        if leading_part and groups:
            prev_key, prev_cites = groups[-1]
            groups[-1] = (prev_key, prev_cites + _CITE_RE.findall(leading_part))

        # Process the factual content of this segment.
        key = _CITE_STRIP.sub("", factual_part).strip()
        # Mirror the punctuation-space normalization applied in compile_query_job
        # so keys match the claim_text stored by the compiler.
        key = re.sub(r"\s+([.!?,;:])", r"\1", key)
        if not key:
            # No factual content — all citations already attributed above.
            continue

        factual_cites = _CITE_RE.findall(factual_part)
        groups.append((key, factual_cites))

    def _resolve_cite(prefix: str, num_str: str) -> "Optional[Dict[str, Any]]":
        idx = int(num_str) - 1
        if prefix == "S" and 0 <= idx < len(doc_sources):
            src = dict(doc_sources[idx])
            src["source_kind"] = "document"
            return src
        if prefix == "M" and num_str in mem_by_num:
            mem = dict(mem_by_num[num_str])
            mem["source_kind"] = "memory"
            raw_id = mem.get("memory_id") or mem.get("id")
            mem["memory_id"] = int(raw_id) if str(raw_id).isdigit() else None
            return mem
        if prefix == "W" and num_str in wiki_by_num:
            ref = dict(wiki_by_num[num_str])
            ref["source_kind"] = "wiki"
            return ref
        return None

    for key, cites in groups:
        if not cites:
            continue
        sources_for = [s for s in (_resolve_cite(p, n) for p, n in cites) if s is not None]
        if sources_for:
            result[key] = sources_for

    return result


# Citation blocks as the model writes them, grouped forms included:
# "[M1]", "[M1, M2]", "[S1, M2]", "[K1; M1]". ONE grammar, shared by every
# place that detects a cited label (chat session reads, stream replay, the
# engine's memories_used) and by the sentence dropper, so a label can never be
# detected as cited yet survive the drop. Labels are those citation_validator
# recognises (S/M/W/K/D); a group separates them with "," or ";".
_CITE_LABEL = r"(?:S|M|W|K|D)\d+"
_CITE_BLOCK = rf"\[{_CITE_LABEL}(?:\s*[,;]\s*{_CITE_LABEL})*\]"
_GROUPED_CITE_RE = re.compile(rf"\[({_CITE_LABEL}(?:\s*[,;]\s*{_CITE_LABEL})*)\]")
# A markdown footnote reference ("[^1]"; not its "[^1]:" definition). The
# dropper treats it as citing what its definition cites (hidden labels only).
_FOOTNOTE_REF = r"\[\^[^\[\]\s]{1,999}\](?!:)"
_FOOTNOTE_REF_RE = re.compile(r"\[\^([^\[\]\s]{1,999})\](?!:)")
# A footnote definition line, with its indented continuation lines.
_FOOTNOTE_DEF_RE = re.compile(
    r"^[ \t]*\[\^([^\[\]\s]{1,999})\]:([^\n]*(?:\n[ \t]+\S[^\n]*)*)", re.M
)
# What may stand before a citation block that still counts as LEADING its
# segment: anything but a letter or digit (wrappers, punctuation, markdown
# markers, whitespace), a <sup> tag, or a short source word ("Source:",
# "See", "Ref:", "cf."). "[" only opens a citation block. Each alternative
# parses a character run one way only, so a failing match backtracks
# linearly.
_LEAD_FILLER = r"(?:</?sup>|(?i:\b(?:sources?|see|refs?|cf)\b)|_|[^\w\[])"
_LEAD_CITE = rf"(?:{_CITE_BLOCK}|{_FOOTNOTE_REF})"
# Leading citation block(s) with their wrappers, then the closing wrapper
# characters ("([M1])", "**[M1]**", "<sup>[M1]</sup>"), then whitespace.
_GROUPED_LEADING_CITES_RE = re.compile(
    rf"^((?:{_LEAD_FILLER}*{_LEAD_CITE})+(?:</sup>|[^\w\s\[(<]|_)*\s*)(.*)", re.DOTALL
)
# Stripped before asking whether a segment holds any text: citation blocks,
# footnote references, <sup> tags and the leading source words, so a segment
# split off as just "cf." / "Ref." (the sentence-end rule splits after its
# dot) is citation-only and attaches to the sentence before it.
_NON_TEXT_RE = re.compile(
    rf"{_CITE_BLOCK}|{_FOOTNOTE_REF}|</?sup>|(?i:\b(?:sources?|see|refs?|cf)\b)"
)
_ALNUM_RE = re.compile(r"[^\W_]")

# Segment boundaries for drop_sentences_citing_labels: a paragraph break, a
# line that starts a markdown block (list item, heading, quote, table row,
# code fence), the line break after a closing code fence, or whitespace
# after a sentence end. A soft-wrapped line inside a paragraph is NOT a
# boundary (its sentence stays whole). The next line's indentation is left
# to its segment so nested list items keep it. The ``(?<![ \t])`` anchors
# start a line-break match only at the head of a space/tab run (a match from
# inside the run would also match from its head), so a long run is not
# rescanned from every position (PR #1300 RV6 I-2).
_SEGMENT_SEP_RE = re.compile(
    r"(?<![ \t])[ \t]*\n(?:[ \t]*\n)+"
    r"|(?<![ \t])[ \t]*\n(?=[ \t]*(?:[-*+][ \t]|\d{1,3}[.)][ \t]|#{1,6}[ \t]|>|\||```))"
    r"|(?<=```)[ \t]*\r?\n"
    r"|(?<=[.!?])\s+"
)
# A fenced code block, fences included (an unclosed fence runs to the end):
# one unit, never split inside. A CRLF closing fence closes it too; the
# closing fence's trailing blanks are left to the separator after it.
_CODE_FENCE_RE = re.compile(r"^[ \t]*```.*?(?:^[ \t]*```(?=[ \t]*\r?$)|\Z)", re.M | re.S)
# A numbered-list marker at line start ("1. ", "2) "): not a sentence end.
_LINE_INDENT_RE = re.compile(r"[ \t]*")
_LIST_MARKER_RE = re.compile(r"\d{1,3}[.)]")


def _grouped_cite_labels(text: str) -> "set[str]":
    return {
        label
        for block in _GROUPED_CITE_RE.findall(text)
        for label in re.split(r"\s*[,;]\s*", block)
    }


def cited_memory_labels(text: Any) -> "set[str]":
    """Every ``[M#]`` label ``text`` cites, grouped blocks included (the
    grammar :func:`drop_sentences_citing_labels` drops by)."""
    if not isinstance(text, str):
        return set()
    return {label for label in _grouped_cite_labels(text) if label.startswith("M")}


def drop_sentences_citing_labels(
    answer: str,
    labels: "set[str]",
    shared_labels: "Optional[set[str]]" = None,
) -> str:
    """Return ``answer`` without the sentences that cite any of ``labels``.

    ``labels`` are full citation labels such as ``"M2"``; grouped citations
    (``[M1, M2]``, ``[S1, M2]``, ``[K1; M2]``) are matched label by label,
    with the same grammar :func:`cited_memory_labels` detects them by. The
    answer is split into sentences and into markdown blocks (a paragraph
    break, or a line starting a list item, heading, quote or table row), so
    one dropped bullet does not take the rest of the list with it. A
    numbered-list marker (``1. ``) is not a sentence end, and a fenced
    code block is one unit (fences included) that is never split.

    A citation block leads its segment when only non-alphanumeric
    characters (wrappers, punctuation, markdown markers), ``<sup>`` tags
    or a short source word ("Source:", "See") stand before it: "([M1])",
    "**[M1]**", "<sup>[M1]</sup>", "> [M1]". A leading block belongs to
    the PREVIOUS segment only when it follows that sentence on the same
    line ("Fact one. [M1] Fact two.", as :func:`build_per_claim_sources`
    attributes it); a citation-only segment (no letter or digit besides
    citations, tags and source words: "- [M1]", "| | [M1] |", "cf.") does too. At the start of
    the answer, of a paragraph or of a line it belongs to the FOLLOWING
    text. A footnote reference ``[^x]`` cites the hidden labels its
    ``[^x]:`` definition cites (the definition itself cites them). Fail
    closed: the hidden labels of such a block (in ``labels``, or in strict
    mode an ``[M#]`` outside ``shared_labels``) also mark the other
    neighbour — the following segment, or the previous one unless a
    paragraph break separates them — so a hidden sentence is dropped
    whichever one the model meant. Only hidden labels are copied, so this
    never lets strict mode keep an otherwise uncited sentence.

    ``shared_labels`` (strict mode, PR #1300): when given, a sentence is
    kept only if it also cites at least one non-personal source — an
    ``[S#]``/``[W#]``/``[K#]`` label or an ``[M#]`` in ``shared_labels`` —
    and cites no ``[M#]`` outside ``shared_labels``: a memory label not
    positively known to be shared may be personal (memories_used misses
    labels cited only in grouped form). Used when a personal memory was in
    the answer's context, where an uncited sentence may restate it.

    The answer is returned unchanged (the same object) when nothing is
    dropped. Otherwise the kept segments keep their original text and are
    joined by the original separator between them (where a dropped run
    spanned several, the one with the most line breaks, so paragraph and
    list structure survive).
    """
    if not answer or (not labels and shared_labels is None):
        return answer

    def _hidden(cites: "set[str]") -> "set[str]":
        return {
            c for c in cites
            if c in labels
            or (shared_labels is not None and c[0] == "M" and c not in shared_labels)
        }

    # Footnotes: a "[^x]" reference cites the hidden labels its "[^x]:"
    # definition cites (the definition line itself cites them directly).
    footnotes: Dict[str, "set[str]"] = {}
    if "[^" in answer:
        for fm in _FOOTNOTE_DEF_RE.finditer(answer):
            fn_hidden = _hidden(_grouped_cite_labels(fm.group(2)))
            if fn_hidden:
                # GFM matches footnote labels case-insensitively.
                footnotes.setdefault(fm.group(1).casefold(), set()).update(fn_hidden)

    def _cites(text: str) -> "set[str]":
        found = _grouped_cite_labels(text)
        if footnotes:
            for ref in _FOOTNOTE_REF_RE.findall(text):
                found |= footnotes.get(ref.casefold(), set())
        return found

    def _no_text(text: str) -> bool:
        # Citation-only: no letter or digit once citations, tags and source
        # words go.
        return not _ALNUM_RE.search(_NON_TEXT_RE.sub("", text))

    fences = [(m.start(), m.end()) for m in _CODE_FENCE_RE.finditer(answer)]
    fence_starts = [f_start for f_start, _f_end in fences]
    seps = []
    line_start = scanned = 0
    # Indent end of the current line, computed once per line so a long
    # indent is not rescanned for every separator on it (PR #1300 RV7 I-1).
    indent_line, indent_end = -1, 0
    for m in _SEGMENT_SEP_RE.finditer(answer):
        # The start of m's line, found by scanning only the text since the
        # previous separator (linear overall).
        nl = answer.rfind("\n", scanned, m.start())
        if nl >= 0:
            line_start = nl + 1
        scanned = m.start()
        # Fences are sorted and disjoint: only the last one starting before
        # m ends can overlap it.
        f_idx = bisect.bisect_left(fence_starts, m.end()) - 1
        if f_idx >= 0 and fences[f_idx][1] > m.start():
            continue  # never split inside a fenced code block
        if "\n" not in m.group():
            if indent_line != line_start:
                indent_line = line_start
                indent_end = _LINE_INDENT_RE.match(answer, line_start).end()
            if indent_end <= m.start() and _LIST_MARKER_RE.fullmatch(
                answer, indent_end, m.start()
            ):
                continue  # "1. item": the list marker is not a sentence end
        seps.append(m)
    seg_starts = [0] + [m.end() for m in seps]
    seg_ends = [m.start() for m in seps] + [len(answer)]
    # Each group: [start, end, cited_labels] — a span of ``answer``.
    groups: List[List[Any]] = []
    # Hidden labels of a leading block that also mark the next group.
    pending: "set[str]" = set()
    for seg_start, seg_end in zip(seg_starts, seg_ends):
        raw = answer[seg_start:seg_end]
        seg = raw.strip()
        if not seg:
            continue
        start = seg_start + (len(raw) - len(raw.lstrip()))
        end = start + len(seg)
        # The whitespace before this segment says whether it starts the
        # answer (no group yet), a paragraph, a line, or follows the
        # previous sentence on the same line.
        gap = answer[groups[-1][1]:start] if groups else ""
        same_line = bool(groups) and "\n" not in gap
        new_paragraph = not groups or gap.count("\n") >= 2
        lm = _GROUPED_LEADING_CITES_RE.match(seg)
        if lm:
            fact_start = start + len(lm.group(1))
            cite_only = _no_text(answer[fact_start:end])
            # The leading block, its wrappers included (the whole segment
            # when nothing but wrappers follows it).
            lead_end = end if cite_only else start + len(lm.group(1).rstrip())
            block = _cites(answer[start:lead_end])
            hidden = _hidden(block)
            if cite_only or same_line:
                # Citation-only segment, or a trailing citation on the
                # previous sentence's line: the previous group's (its own
                # group at the start of the answer); fail closed onto the
                # following text.
                if groups:
                    groups[-1][1] = lead_end
                    groups[-1][2].update(block)
                else:
                    groups.append([start, lead_end, block | pending])
                    pending = set()
                pending |= hidden
                if cite_only:
                    continue
                start = fact_start
            elif hidden and not new_paragraph:
                # Line start: the following text's; fail closed onto the
                # previous sentence too.
                groups[-1][2].update(hidden)
        factual = answer[start:end]
        cites = _cites(factual)
        if _no_text(factual) and groups:
            # Citation-only remainder: attribute to the previous sentence,
            # as build_per_claim_sources does.
            groups[-1][1] = end
            groups[-1][2].update(cites)
            continue
        groups.append([start, end, cites | pending])
        pending = set()

    def _keep(cites: "set[str]") -> bool:
        if cites & labels:
            return False
        if shared_labels is None:
            return True
        if any(c[0] == "M" and c not in shared_labels for c in cites):
            return False
        return any(c[0] in ("S", "W", "K") or c in shared_labels for c in cites)

    keep = [_keep(cites) for _s, _e, cites in groups]
    if all(keep):
        return answer
    out: List[str] = []
    gap: Optional[str] = None
    # The retained gap's newline count is cached: recounting a long gap for
    # every dropped group after it would be quadratic.
    gap_newlines = -1
    for idx, (start, end, _cites) in enumerate(groups):
        if idx:
            sep = answer[groups[idx - 1][1]:start]
            sep_newlines = sep.count("\n")
            if gap is None or sep_newlines >= gap_newlines:
                gap, gap_newlines = sep, sep_newlines
        if keep[idx]:
            if out:
                out.append(gap or " ")
            out.append(answer[start:end])
            gap = None
    return "".join(out)


def _memory_int_id(mem: Dict[str, Any]) -> Optional[int]:
    raw = mem.get("memory_id") if mem.get("memory_id") is not None else mem.get("id")
    return int(raw) if str(raw).isdigit() else None


def drop_personal_memory_evidence(
    conn: Any,
    answer: str,
    memories: List[Dict[str, Any]],
    per_claim_sources: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    personal_memory_in_context: bool = False,
    personal_memory_labels: Optional[List[str]] = None,
) -> "tuple[str, List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]":
    """Remove personal-memory evidence before an answer reaches the vault wiki.

    Issue #1168 / PR #1300 F-001: a ``scope = 'personal'`` memory is visible
    only to its author, but the query wiki compile publishes to every vault
    reader. Every answer sentence that cites a personal memory's ``[M#]``
    label is dropped, the personal entries leave ``memories``, and personal
    memory sources leave ``per_claim_sources``. A memory dict without a
    ``scope`` (jobs queued before the dicts carried it) is resolved against
    the ``memories`` table by id through ``conn``.

    When a personal memory was in the answer's context — one is cited here,
    or ``personal_memory_in_context`` says the engine retrieved one the
    answer did not cite — an uncited sentence may restate it, so only the
    sentences citing at least one non-personal source are kept (strict
    mode of :func:`drop_sentences_citing_labels`). With no personal memory
    in context the answer is untouched.

    ``personal_memory_labels`` are the ``[M#]`` labels of every personal
    memory the engine retrieved, cited or not. They join the dropped label
    set, so a personal memory cited only in a grouped ``[M1, M2]`` — which
    the engine's citation parse misses, leaving it out of ``memories`` — is
    still dropped.
    """
    pcs = per_claim_sources or {}
    candidates = [m for m in memories if isinstance(m, dict)] + [
        s for srcs in pcs.values() for s in (srcs or [])
        if isinstance(s, dict) and s.get("source_kind") == "memory"
    ]
    unknown = {
        mid for mid in (_memory_int_id(m) for m in candidates if not m.get("scope"))
        if mid is not None
    }
    db_personal: set = set()
    if unknown:
        rows = conn.execute(
            "SELECT id FROM memories WHERE scope = 'personal' "
            "AND id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(unknown)),),
        ).fetchall()
        db_personal = {int(r[0]) for r in rows}

    def _is_personal(m: Dict[str, Any]) -> bool:
        if m.get("scope"):
            return m.get("scope") == "personal"
        return _memory_int_id(m) in db_personal

    labels = {
        str(m.get("memory_label")) for m in candidates
        if _is_personal(m) and m.get("memory_label")
    } | {str(label) for label in (personal_memory_labels or []) if label}
    kept_memories = [
        m for m in memories
        if not (isinstance(m, dict) and (_is_personal(m) or m.get("memory_label") in labels))
    ]
    kept_pcs: Dict[str, List[Dict[str, Any]]] = {}
    for key, srcs in pcs.items():
        kept = [
            s for s in (srcs or [])
            if not (isinstance(s, dict) and s.get("source_kind") == "memory" and _is_personal(s))
        ]
        if kept:
            kept_pcs[key] = kept
    any_personal = any(_is_personal(m) for m in candidates)
    shared_labels = (
        {str(m.get("memory_label")) for m in kept_memories if isinstance(m, dict) and m.get("memory_label")}
        if (personal_memory_in_context or any_personal or labels)
        else None
    )
    return drop_sentences_citing_labels(answer, labels, shared_labels), kept_memories, kept_pcs
