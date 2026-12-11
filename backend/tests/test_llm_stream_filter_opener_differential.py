"""Behaviour differential for the streamed think filter's opener search (issue #1305).

The responsiveness fix replaces the way the filter finds a ``<think>``
opener. This spec pins the filter's OUTPUT: the real filter must produce
exactly what a reference implementation produces, where the reference
follows the filter's documented rules and recognises openers with the
ORIGINAL pattern text ``<think(?:\\s[^>]*)?>`` (the base commit's
``_THINK_OPEN_RE``).

The reference is written from the documented contract -- the prefix /
content / thinking modes, the ``<think>`` / ``Thinking Process:`` /
``_lhs`` open markers, the ``</think>`` / ``_rhs`` close markers, the
partial-marker hold and the finish() flush -- and it never reads the
production module's constants or patterns. It is therefore an oracle that
stays valid when the production opener search is replaced: if the fix
changes what the filter yields for a complete, malformed or chunk-split
opener, the real filter and the reference disagree and this spec fails.

Every case is delivered as a single chunk, as every two-part split, and
(as three-part splits are cheap) as every three-part split, so a change
that only shows up at a particular chunk boundary is caught too.

RED at base (the file does not exist yet), GREEN after the fix -- and it
must stay GREEN: the fix may change how the opener is found, never what
the filter yields.
"""

import random
import re
from pathlib import Path

import pytest

from app.services import llm_client as llm_client_module
from app.services.llm_client import _ThinkStreamFilter

# The backend package root, resolved from this file's own location (never a
# hardcoded absolute path): the spec must run against the tree it lives in.
_BACKEND_DIR = Path(__file__).resolve().parents[1]

# The ORIGINAL opener pattern text, kept here verbatim: the reference
# recognises openers exactly as the base commit did.
_REF_OPEN_RE = re.compile(r"<think(?:\s[^>]*)?>", re.IGNORECASE)
_REF_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)
_REF_PARTIAL_ATTR_RE = re.compile(r"<think\s[^>]*\Z", re.IGNORECASE)
_REF_PROCESS_MARKER = "Thinking Process:"
# The base commit's documented limits (the filter's hold limit and its
# thinking-block cap). The cases below stay far below the hold limit, so
# these values never decide an outcome; they are stated here so the
# reference is self-contained.
_REF_PREFIX_HOLD_LIMIT = 4096
_REF_MAX_THINKING_BUFFER = 1024 * 1024


class _ReferenceThinkFilter:
    """The filter's documented rules, with the ORIGINAL opener pattern.

    Independent of ``app.services.llm_client``: this is a second
    implementation of the documented behaviour, not a wrapper around the
    production filter.
    """

    def __init__(self) -> None:
        self.buffer = ""
        self._mode = "prefix"
        self._opener: str | None = None
        # Set once non-whitespace answer text has been returned.
        self._shown = False

    def _open(self, opener: str, end: int) -> None:
        self._mode = "thinking"
        self._opener = opener
        self.buffer = self.buffer[end:]

    def feed(self, text: str) -> str:
        self.buffer += text
        out: list[str] = []
        while self.buffer:
            if self._mode == "thinking":
                if self._opener == "lhs":
                    idx = self.buffer.find("_rhs")
                    close_end = idx + len("_rhs") if idx >= 0 else -1
                else:
                    close_match = _REF_CLOSE_RE.search(self.buffer)
                    close_end = close_match.end() if close_match else -1
                if close_end < 0:
                    # Still inside the block: drop accumulated reasoning
                    # periodically so the buffer cap protects against
                    # runaway thinking blocks.
                    if len(self.buffer) > _REF_MAX_THINKING_BUFFER // 2:
                        self.buffer = self.buffer[-256:]
                    break
                # No answer text yet: stay in the prefix region so a second
                # block whose ``<think`` is split across chunks is held.
                shown = self._shown or any(s.strip() for s in out)
                self._mode = "content" if shown else "prefix"
                self._opener = None
                self.buffer = self.buffer[close_end:]
            elif self._mode == "prefix":
                stripped = self.buffer.lstrip()
                ws = len(self.buffer) - len(stripped)
                open_match = _REF_OPEN_RE.match(stripped)
                if stripped.startswith("_lhs"):
                    out.append(self.buffer[:ws])
                    self._open("lhs", ws + len("_lhs"))
                elif stripped.startswith(_REF_PROCESS_MARKER):
                    out.append(self.buffer[:ws])
                    self._open("process", ws + len(_REF_PROCESS_MARKER))
                elif open_match:
                    out.append(self.buffer[:ws])
                    self._open("think", ws + open_match.end())
                elif (
                    "<think".startswith(stripped.lower())
                    or _REF_PROCESS_MARKER.startswith(stripped)
                    or "_lhs".startswith(stripped)
                    or _REF_PARTIAL_ATTR_RE.match(stripped)
                ) and len(self.buffer) <= _REF_PREFIX_HOLD_LIMIT:
                    # A marker may still be streaming in: hold (leading
                    # whitespace included) until it completes or diverges.
                    break
                else:
                    self._mode = "content"
            else:
                open_match = _REF_OPEN_RE.search(self.buffer)
                if open_match is None:
                    out.append(self.buffer)
                    self.buffer = ""
                    break
                out.append(self.buffer[: open_match.start()])
                self._open("think", open_match.end())
        result = "".join(out)
        if result.strip():
            self._shown = True
        return result

    def finish(self) -> str:
        held = "" if self._mode == "thinking" else self.buffer
        self.buffer = ""
        return held


# The cases. Each is a full stream content; the sweeps below deliver every
# one of them in every chunk split.
_CASES = [
    # A complete opener, and one with attributes.
    ("complete_opener", "<think>secret</think>Answer"),
    ("opener_with_attributes", '<think type="reasoning">secret</think>Answer'),
    ("opener_with_spaces_before_gt", "<think >secret</think>Answer"),
    ("opener_with_tab_attribute", '<think\ttype="x">secret</think>Answer'),
    # ``\s`` is Unicode-aware: a non-breaking space is opener whitespace too.
    ("opener_with_non_ascii_space", "<think\xa0type>secret</think>Answer"),
    ("opener_with_newline_in_tag", "<think\nfoo>secret</think>Answer"),
    ("opener_ends_at_first_gt", "<think a>b>secret</think>Answer"),
    ("empty_opener", "<think></think>Answer"),
    # Case variants.
    ("mixed_case_opener", "<THINK>secret</THINK>Answer"),
    ("mixed_case_opener_with_attributes", '<Think foo="bar">secret</think>Answer'),
    # Text before the opener, and an opener after answer text has streamed
    # (issue #227 rule: once answer text has streamed, an opener is
    # recognised only when it arrives whole within one feed).
    ("text_before_opener", "Intro text before <think>secret</think> tail"),
    ("opener_after_answer_text", "Answer <think>secret</think> tail"),
    ("unclosed_opener_after_answer_text", "Answer <think>never closed"),
    ("process_marker_after_answer_text", "Answer Thinking Process: steps."),
    ("lhs_after_answer_text", "Answer _lhshidden_rhsvisible"),
    # Several openers in one buffer.
    ("several_openers_in_one_buffer", "<think>a</think>X<think>b</think>Y"),
    ("second_block_after_close", "<think>a</think><think>SECRET</think>Ans"),
    # Malformed openers: an unclosed prefix that is not a tag, and a
    # non-space character after ``<think``.
    ("unclosed_prefix_not_a_tag", "<think"),
    ("unclosed_prefix_with_space", "<think "),
    ("unclosed_prefix_with_attribute", '<think type="r'),
    ("non_space_after_think", "<thinkx>not a tag</think>Answer"),
    # A rejected head that is not an opener, then a real one: the search must
    # continue past the rejected head instead of giving up.
    ("rejected_head_then_opener", "<thinkx>not a tag</think><think>secret</think>Answer"),
    # A second ``<think`` inside the first head's attribute run: the opener
    # ends at the first ``>``, so the whole run is one opener.
    ("nested_head_in_attribute_run", "<think a <think>b>secret</think>Answer"),
    ("punctuation_after_think", "<think-foo>not a tag</think>Answer"),
    ("thinking_tag_is_not_an_opener", "<thinking>notes</thinking>"),
    ("thinker_word", "<thinker>x"),
    ("close_without_open", "</think>Answer"),
    # The other documented markers.
    ("whitespace_before_opener", "\n<think>secret</think>Answer"),
    ("process_marker_block", "Thinking Process: r</think>A"),
    ("lhs_rhs_block", "_lhshidden_rhsvisible"),
    ("unclosed_block_never_leaks", "<think>never closed"),
]

# Long feeds: delivered in every two-part split as well, so a fix that
# changes what the filter does with a long feed is caught. The three-part
# sweep is not run for these (a 6,000-character case has ~18 million
# three-part splits); the two-part sweep already covers every chunk
# boundary of the two-part deliveries.
_LONG_CASES = [
    ("long_plain_answer", "Answer " + "z" * 6000),
    ("long_answer_then_opener", "Answer " + "z" * 6000 + "<think>secret</think> tail"),
]

# The documented outputs of the filter (its class docstring and the
# existing characterization suite). They pin the contract the reference
# implements, so a reference that drifted from the documentation could not
# pass this spec silently.
_DOCUMENTED_OUTPUTS = [
    ("<THINK>a</Think>X", "X"),
    ('<Think foo="bar">a</THINK>X', "X"),
    ("<thinking>notes</thinking>", "<thinking>notes</thinking>"),
    ("<thinker>x", "<thinker>x"),
    ("ok _lhshidden_rhsclean", "ok _lhshidden_rhsclean"),
    ("Ok. Thinking Process: steps.", "Ok. Thinking Process: steps."),
    ("Thinking Process: a_rhs b</think>X", "X"),
    ("_lhsa</think>b_rhsX", "X"),
    ("\nThinking Process: r</think>A", "\nA"),
    ("Thinking Process: never closed", ""),
    ("_lhsnever closed", ""),
    ("  ", "  "),
    ('<think type="r', '<think type="r'),
]


def _run_real(chunks: "list[str]") -> "tuple[str, str]":
    """The real filter's (visible output, finish() result) for a delivery."""
    flt = _ThinkStreamFilter()
    visible = "".join(flt.feed(chunk) for chunk in chunks)
    return visible, flt.finish()


def _run_reference(chunks: "list[str]") -> "tuple[str, str]":
    """The reference filter's (visible output, finish() result)."""
    flt = _ReferenceThinkFilter()
    visible = "".join(flt.feed(chunk) for chunk in chunks)
    return visible, flt.finish()


def _preview(value: str, limit: int = 120) -> str:
    """A short, readable rendering of a (possibly very long) string."""
    if len(value) <= limit:
        return repr(value)
    return f"{value[:limit]!r}... (+{len(value) - limit} more chars)"


def _preview_chunks(chunks: "list[str]") -> str:
    return " | ".join(_preview(chunk, 60) for chunk in chunks)


def _preview_result(result: "tuple[str, str]") -> str:
    return f"(visible={_preview(result[0])}, finish={_preview(result[1])})"


def _assert_matches_reference(name: str, chunks: "list[str]") -> None:
    real = _run_real(chunks)
    reference = _run_reference(chunks)
    if real != reference:
        # pytest.fail (not an assert) so the report stays one readable line
        # instead of a multi-kilobyte assertion diff.
        pytest.fail(
            f"case {name!r} delivered as {_preview_chunks(chunks)}: the real "
            f"filter produced {_preview_result(real)} but the reference "
            f"(original opener pattern) produced {_preview_result(reference)}"
        )


def _two_part_splits(text: str) -> "list[list[str]]":
    """The single chunk plus every two-part split of ``text``."""
    return [[text[:i], text[i:]] for i in range(len(text) + 1)]


def _three_part_splits(text: str) -> "list[list[str]]":
    """Every three-part split of ``text`` (including empty parts)."""
    splits = []
    for i in range(len(text) + 1):
        for j in range(i, len(text) + 1):
            splits.append([text[:i], text[i:j], text[j:]])
    return splits


def _random_cases(count: int = 40, seed: int = 1305) -> "list[str]":
    """Randomised marker soup from a fixed seed (reproducible every run)."""
    rng = random.Random(seed)
    pieces = [
        "<think",
        "<think>",
        "</think>",
        ">",
        " ",
        "\n",
        "x",
        "Thinking Process:",
        "_lhs",
        "_rhs",
        "<THINK",
        "think",
    ]
    cases = []
    for _ in range(count):
        parts = [rng.choice(pieces) for _ in range(rng.randint(1, 6))]
        cases.append("".join(parts))
    return cases


def test_filter_module_comes_from_the_tree_under_test() -> None:
    """The filter under test must be the tree's copy, not an installed one."""
    module_path = Path(llm_client_module.__file__).resolve()
    assert module_path.is_relative_to(_BACKEND_DIR), (
        f"app.services.llm_client was imported from {module_path}, "
        f"not from the tree under test ({_BACKEND_DIR})"
    )


def test_reference_uses_the_original_opener_pattern() -> None:
    """The reference must keep recognising openers the ORIGINAL way.

    If the reference were re-pointed at the production pattern, it would
    drift with the fix and the differential below would prove nothing.
    """
    assert _REF_OPEN_RE.pattern == r"<think(?:\s[^>]*)?>"
    assert _REF_CLOSE_RE.pattern == r"</think>"
    assert _REF_PARTIAL_ATTR_RE.pattern == r"<think\s[^>]*\Z"


def test_real_filter_and_reference_agree_with_documented_outputs() -> None:
    """Both implementations must match the filter's documented outputs."""
    for text, expected in _DOCUMENTED_OUTPUTS:
        flt = _ThinkStreamFilter()
        assert flt.feed(text) + flt.finish() == expected, text
        ref = _ReferenceThinkFilter()
        assert ref.feed(text) + ref.finish() == expected, text


@pytest.mark.parametrize("name,text", _CASES, ids=[name for name, _ in _CASES])
def test_real_filter_matches_reference_for_every_two_part_split(name, text) -> None:
    """Every two-part delivery of a case must match the reference."""
    for chunks in _two_part_splits(text):
        _assert_matches_reference(name, chunks)


@pytest.mark.parametrize("name,text", _CASES, ids=[name for name, _ in _CASES])
def test_real_filter_matches_reference_for_every_three_part_split(name, text) -> None:
    """Every three-part delivery of a case must match the reference."""
    for chunks in _three_part_splits(text):
        _assert_matches_reference(name, chunks)


@pytest.mark.parametrize(
    "name,text", _LONG_CASES, ids=[name for name, _ in _LONG_CASES]
)
def test_real_filter_matches_reference_for_long_feeds(name, text) -> None:
    """Long deliveries must match the reference too (a fix may not drop text)."""
    for chunks in _two_part_splits(text):
        _assert_matches_reference(name, chunks)


def test_real_filter_matches_reference_for_random_cases() -> None:
    """Randomised marker soup (fixed seed) must match the reference."""
    for index, text in enumerate(_random_cases()):
        for chunks in _two_part_splits(text):
            _assert_matches_reference(f"random#{index}", chunks)
