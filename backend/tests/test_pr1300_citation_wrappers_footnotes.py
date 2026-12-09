"""PR #1300 review RV6 — citation wrappers, footnotes, CRLF fences, scale,
and turns with no recorded author.

- I-1: a trailing citation wrapped in other characters ("([M1])",
  "*[M1]*", "**[M1]**", "^[M1]", "<sup>[M1]</sup>", "(Source: [M1])",
  "— [M1]", a "> [M1]" quote line, a "- [M1]" bullet, a "| | [M1] |" table
  row) was read as the FOLLOWING text's, so the personal sentence survived.
  A block now leads its segment whenever only non-alphanumeric characters,
  <sup> tags or a short source word stand before it, and a segment with no
  letter or digit besides citations is citation-only; the position rule and
  the fail-closed copy then apply as for a bare block.
- I-3: a footnote reference cites what its definition cites.
- I-4: a CRLF closing code fence closes the block.
- I-2: the dropper stays linear on 200KB adversarial inputs.
- I-5: a stream log whose turn has no chat_messages row has no author, so
  the session owner is not exempt from redaction.

Every I-1 form is checked on each path that drops by the rule: the session
GET redaction (content and ``unverifiable_claims``), a failed turn
(``memories`` NULL), stream replay (content and done frames), and the
strict wiki compile.
"""

import gc
import json
import sqlite3
import time

import pytest

from app.api.routes.chat import (
    _redact_foreign_personal_memories,
    _redact_stream_payloads_sync,
    _turn_author_sync,
)
from app.services.wiki_citation_helpers import (
    drop_personal_memory_evidence,
    drop_sentences_citing_labels,
)

AUTHOR, READER = 1, 2
SECRET = "Alice SECRET is pregnant."
OFFICE = "The office opens at 9 [S1]."
LUNCH = "Lunch is at noon [S2]."

# (name, answer). The block after the personal sentence is that sentence's
# citation; fail closed, its hidden label also drops the text right after
# it. Every case keeps LUNCH and nothing else (the table its uncited header
# too, outside strict mode).
WRAPPED = [
    ("paren", f"{SECRET} ([M1]) {OFFICE} {LUNCH}"),
    ("emphasis", f"{SECRET} *[M1]* {OFFICE} {LUNCH}"),
    ("bold", f"{SECRET} **[M1]** {OFFICE} {LUNCH}"),
    ("caret", f"{SECRET} ^[M1] {OFFICE} {LUNCH}"),
    ("sup", f"{SECRET} <sup>[M1]</sup> {OFFICE} {LUNCH}"),
    ("source_word", f"{SECRET} (Source: [M1]) {OFFICE} {LUNCH}"),
    ("dash", f"{SECRET} — [M1]\n\n{OFFICE}\n\n{LUNCH}"),
    ("paren_paragraph", f"{LUNCH}\n\n{SECRET} ([M1])\n\n{OFFICE}"),
    ("quote_line", f"{LUNCH}\n\n> Alice SECRET is pregnant\n> [M1]\n\n{OFFICE}"),
    ("bullet", f"{LUNCH}\n\n- Alice SECRET is pregnant\n- [M1]\n- {OFFICE}"),
    ("table_cell", (
        f"{LUNCH}\n\n| fact | src |\n|---|---|\n| Alice SECRET is pregnant | |\n"
        "| | [M1] |\n| The office opens at 9 | [S1] |"
    )),
]
IDS = [c[0] for c in WRAPPED]
TABLE_HEAD = f"{LUNCH}\n\n| fact | src |\n|---|---|"


def _kept(name):
    """What a non-strict drop keeps of WRAPPED case ``name``."""
    return TABLE_HEAD if name == "table_cell" else LUNCH


def _personal_entry():
    return {"id": 7, "memory_label": "M1", "content": "pregnant", "scope": "personal",
            "created_by": AUTHOR}


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.executescript(
        """
        CREATE TABLE memories (id INTEGER PRIMARY KEY, scope TEXT, created_by INTEGER);
        CREATE TABLE chat_sessions (id INTEGER PRIMARY KEY, user_id INTEGER);
        CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, session_id INTEGER,
            turn_id TEXT, role TEXT, runner_id INTEGER);
        CREATE TABLE chat_stream_events (session_id INTEGER, turn_id TEXT,
            seq INTEGER, payload TEXT);
        INSERT INTO memories VALUES (7, 'personal', 1);
        INSERT INTO chat_sessions VALUES (1, 1);
        INSERT INTO chat_messages VALUES (1, 1, 't1', 'user', 1);
        INSERT INTO chat_messages VALUES (2, 1, 't1', 'assistant', 1);
        """
    )
    yield c
    c.close()


# ---------------------------------------------------------------------------
# I-1: wrapped trailing citations, on every path.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name,answer", WRAPPED, ids=IDS)
def test_dropper_attributes_wrapped_block_to_previous_sentence(name, answer):
    assert drop_sentences_citing_labels(answer, {"M1"}) == _kept(name)
    assert drop_sentences_citing_labels(answer, set(), set()) == LUNCH


@pytest.mark.parametrize("name,answer", WRAPPED, ids=IDS)
def test_session_get_drops_wrapped_personal_sentence(conn, name, answer):
    msg = {"role": "assistant", "content": answer, "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["content"] == _kept(name)
    own = {"role": "assistant", "content": answer, "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [own], AUTHOR, AUTHOR, [AUTHOR])
    assert own["content"] is answer


@pytest.mark.parametrize("name,answer", WRAPPED, ids=IDS)
def test_unverifiable_claims_drop_wrapped_personal_sentence(conn, name, answer):
    msg = {"role": "assistant", "content": "Office hours [S1].",
           "unverifiable_claims": [answer], "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["unverifiable_claims"] == [_kept(name)]


@pytest.mark.parametrize("name,answer", WRAPPED, ids=IDS)
def test_failed_turn_drops_wrapped_personal_sentence(conn, name, answer):
    msg = {"role": "assistant", "content": answer, "memories": None}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["content"] == _kept(name)


@pytest.mark.parametrize("name,answer", WRAPPED, ids=IDS)
def test_stream_replay_drops_wrapped_personal_sentence(conn, name, answer):
    payloads = [
        json.dumps({"type": "content", "content": answer}),
        json.dumps({"type": "done", "memories_used": [_personal_entry()],
                    "repaired_content": answer,
                    "answer_contract": {"answer": answer},
                    "unverifiable_claims": [answer], "turn_id": "t1"}),
    ]
    conn.executemany(
        "INSERT INTO chat_stream_events VALUES (1, 't1', ?, ?)", list(enumerate(payloads, 1))
    )
    frames = list(enumerate(payloads, 1))
    parsed = [json.loads(p) for _s, p in _redact_stream_payloads_sync(conn, 1, "t1", READER, frames)]
    kept = _kept(name)
    assert [f["content"] for f in parsed if f["type"] == "content"] == [kept]
    done = parsed[-1]
    assert done["repaired_content"] == kept
    assert done["answer_contract"]["answer"] == kept
    assert done["unverifiable_claims"] == [kept]
    assert "SECRET" not in json.dumps(parsed)
    assert _redact_stream_payloads_sync(conn, 1, "t1", AUTHOR, frames) == frames


@pytest.mark.parametrize("name,answer", WRAPPED, ids=IDS)
def test_strict_wiki_compile_drops_wrapped_personal_sentence(conn, name, answer):
    kept, mems, _pcs = drop_personal_memory_evidence(conn, answer, [_personal_entry()])
    assert kept == LUNCH
    assert mems == []


def test_reviewer_example_drops_the_secret_sentence():
    answer = "Alice SECRET is pregnant. ([M1]) The office opens at 9 [S1]."
    for shared in (None, set()):
        assert "SECRET" not in drop_sentences_citing_labels(answer, {"M1"}, shared)


@pytest.mark.parametrize("answer", [
    f"{OFFICE} ([S2]) {LUNCH}",
    f"{OFFICE} *[S2]*\n\n{LUNCH}",
    f"- {OFFICE}\n- [S2]\n- {LUNCH}",
    f"{OFFICE} (Source: [M2]) {LUNCH}",
])
def test_wrapped_block_without_hidden_label_drops_nothing(answer):
    assert drop_sentences_citing_labels(answer, {"M1"}) is answer
    assert drop_sentences_citing_labels(answer, {"M1"}, {"M2"}) is answer


def test_wrapped_leading_block_at_line_start_belongs_to_following_text():
    """At the start of a paragraph the wrapped block is the following
    text's, as a bare block is (no fail-closed copy across the break)."""
    answer = f"{OFFICE}\n\n([M1]) {SECRET}"
    assert drop_sentences_citing_labels(answer, {"M1"}) == OFFICE
    assert drop_sentences_citing_labels(f"{OFFICE}\n\n*[S2]* Lunch.", set(), set()) == (
        f"{OFFICE}\n\n*[S2]* Lunch."
    )


# ---------------------------------------------------------------------------
# I-3: footnotes.
# ---------------------------------------------------------------------------


FOOTNOTES = [
    # (name, answer, result in non-strict and strict mode)
    ("glued", f"Alice SECRET is pregnant.[^1] {OFFICE}\n\n[^1]: [M1]", ""),
    ("spaced", f"Alice SECRET is pregnant [^1]. {OFFICE}\n\n[^1]: See [M1].", OFFICE),
    ("own_segment", f"{SECRET} [^1] {OFFICE} {LUNCH}\n\n[^1]: [M1]", LUNCH),
    ("grouped_def", f"Alice SECRET [^n]. {OFFICE}\n\n[^n]: [S3, M1]", OFFICE),
]


@pytest.mark.parametrize("name,answer,expected", FOOTNOTES, ids=[f[0] for f in FOOTNOTES])
def test_footnote_reference_cites_its_definition(name, answer, expected):
    assert drop_sentences_citing_labels(answer, {"M1"}) == expected
    # Strict mode: an [M#] outside shared_labels hides the footnote too.
    assert drop_sentences_citing_labels(answer, set(), set()) == expected
    assert drop_sentences_citing_labels(answer, set(), {"M2"}) == expected


def test_footnote_to_shared_label_keeps_its_reference():
    answer = f"Office hours [^2]. {LUNCH}\n\n[^2]: [S2]"
    assert drop_sentences_citing_labels(answer, {"M1"}) is answer
    shared = f"Office hours [^2] [S1]. {LUNCH}\n\n[^2]: [M2] [S2]"
    assert drop_sentences_citing_labels(shared, set(), {"M2"}) is shared


def test_footnote_paths_drop_personal_sentence(conn):
    answer = f"Alice SECRET is pregnant [^1]. {OFFICE}\n\n[^1]: [M1]"
    msg = {"role": "assistant", "content": answer, "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["content"] == OFFICE
    kept, _mems, _pcs = drop_personal_memory_evidence(conn, answer, [_personal_entry()])
    assert kept == OFFICE


# ---------------------------------------------------------------------------
# I-4: a CRLF closing fence closes the block.
# ---------------------------------------------------------------------------


def test_crlf_closing_fence_closes_the_block():
    answer = "```\r\nx = 1 [M1]\r\n```\r\n\r\nPublic [S1]."
    assert drop_sentences_citing_labels(answer, {"M1"}) == "Public [S1]."
    listed = "Intro [S1].\r\n```\r\na\r\n```\r\n- secret [M1]\r\n- pub [S2]"
    assert drop_sentences_citing_labels(listed, {"M1"}) == (
        "Intro [S1].\r\n```\r\na\r\n```\r\n- pub [S2]"
    )
    trailing_blanks = "```\nx [M1]\n```  \nPub [S1]."
    assert drop_sentences_citing_labels(trailing_blanks, {"M1"}) == "Pub [S1]."


# ---------------------------------------------------------------------------
# I-2: linear on large adversarial inputs (each was seconds to a minute).
# ---------------------------------------------------------------------------

SIZE = 200_000
# Each builder makes an adversarial input of about ``n`` characters.
SCALE_INPUTS = [
    ("fence_lines", lambda n: "```\n" * (n // 4)),
    ("fences_between_sentences", lambda n: "```\nx\n```\nA. B. [M1]\n" * (n // 22)),
    ("fences_with_separators", lambda n: "```\na. b. c. d. e. f.\n```\n" * (n // 25)),
    ("spaces", lambda n: " " * n + "x [M1]."),
    ("tabs", lambda n: "\t" * n + "x [M1]."),
    ("dots", lambda n: ". " * (n // 2)),
    # RV7 I-1: an indented line with many sentence ends (was ~33 s).
    ("indented_line_sentences", lambda n: "[M9] x.\n" + " " * (n // 2) + "a. " * (n // 6)),
    ("tab_indented_line_sentences", lambda n: "\t" * (n // 2) + "a! " * (n // 6)),
    ("normal_citations", lambda n: "".join(
        f"Fact {i} is here [S{i % 9 + 1}, M{i % 5 + 1}]. Other [M{i % 7 + 1}].\n"
        for i in range(n // 40 + 1)
    )[:n]),
]


def _best_time(answer, shared):
    # The cyclic GC is paused while timing: in a combined session its full
    # collections scale with the whole test heap, not with this input, and
    # would distort the growth ratio.
    best = float("inf")
    gc.collect()
    gc.disable()
    try:
        for _ in range(3):
            started = time.perf_counter()
            drop_sentences_citing_labels(answer, {"M1"}, shared)
            best = min(best, time.perf_counter() - started)
    finally:
        gc.enable()
    return best


@pytest.mark.parametrize("name,build", SCALE_INPUTS, ids=[s[0] for s in SCALE_INPUTS])
def test_dropper_scales_linearly_on_adversarial_inputs(name, build):
    """Quadrupling the input must not grow the time ~16x (quadratic): each
    of these inputs took seconds to a minute at 200KB before the fix and
    ~0.1 s after. A growth ratio, not a wall-clock bound, so a loaded CI
    worker (which slows both sizes alike) cannot fail it."""
    small, big = build(SIZE // 4), build(SIZE)
    for shared in (None, set()):
        t_small = _best_time(small, shared)
        t_big = _best_time(big, shared)
        assert t_big <= 8 * t_small + 0.05, (name, shared, t_small, t_big)


def test_footnote_label_cannot_contain_a_bracket():
    """RV8 I-1: a footnote label holds no "[" (as in CommonMark), so in
    "[^[^[^..." spam each "[^" fails at the next "[" instead of scanning up
    to 999 characters (that took ~1.6 s at 200KB)."""
    from app.services.wiki_citation_helpers import (
        _FOOTNOTE_DEF_RE,
        _FOOTNOTE_REF_RE,
    )

    assert _FOOTNOTE_REF_RE.findall("[^[^1]") == ["1"]
    assert _FOOTNOTE_REF_RE.search("[^a[b]") is None
    assert [m.group(1) for m in _FOOTNOTE_DEF_RE.finditer("[^a[b]: [M1]")] == []


# ---------------------------------------------------------------------------
# I-5: a turn with no row has no author; nobody is exempt.
# ---------------------------------------------------------------------------

ADMIN = 3


def test_turn_author(conn):
    assert _turn_author_sync(conn, 1, "t1") == (AUTHOR, False)
    assert _turn_author_sync(conn, 1, "rowless") == (None, False)
    conn.execute("INSERT INTO chat_messages VALUES (3, 1, 'tl', 'user', NULL)")
    assert _turn_author_sync(conn, 1, "tl") == (AUTHOR, True)  # legacy: the owner


def test_rowless_doneless_log_is_redacted_for_the_session_owner(conn):
    """An admin ran a turn in the owner's session; the pre-write failed (no
    row) and the process died (no done frame). The owner must not read the
    admin's [M#] sentence."""
    payloads = [json.dumps({"type": "content", "content": "The code is Zebulon 4471 [M1]. Fin."})]
    conn.executemany(
        "INSERT INTO chat_stream_events VALUES (1, 'tx', ?, ?)", list(enumerate(payloads, 1))
    )
    out = _redact_stream_payloads_sync(conn, 1, "tx", AUTHOR, list(enumerate(payloads, 1)), True)
    wire = json.dumps([json.loads(p) for _s, p in out])
    assert "Zebulon" not in wire
    assert [json.loads(p)["content"] for _s, p in out] == ["Fin."]


def test_rowless_turn_redacts_runner_personal_memory_for_owner(conn):
    conn.execute("INSERT INTO memories VALUES (9, 'personal', 3)")
    admin_entry = {"id": 9, "memory_label": "M1", "content": "Zebulon", "scope": "personal",
                   "created_by": ADMIN}
    payloads = [
        json.dumps({"type": "content", "content": "The code is Zebulon [M1]. Fin [S1]."}),
        json.dumps({"type": "done", "memories_used": [admin_entry], "turn_id": "tx"}),
    ]
    conn.executemany(
        "INSERT INTO chat_stream_events VALUES (1, 'tx', ?, ?)", list(enumerate(payloads, 1))
    )
    frames = list(enumerate(payloads, 1))
    owner = _redact_stream_payloads_sync(conn, 1, "tx", AUTHOR, frames)
    assert "Zebulon" not in "".join(p for _s, p in owner)
    # The runner's live tail: token frames pass through untouched, and the
    # done batch (its own personal memory, every label covered) is
    # byte-identical.
    assert _redact_stream_payloads_sync(conn, 1, "tx", ADMIN, frames[:1]) == frames[:1]
    assert _redact_stream_payloads_sync(conn, 1, "tx", ADMIN, frames[1:]) == frames[1:]


# ---------------------------------------------------------------------------
# RV7 I-2: "cf." / "Ref." split off at their dot still lead the citation;
# RV7 I-3: footnote labels match case-insensitively and up to GFM's length.
# ---------------------------------------------------------------------------

SOURCE_DOT = [
    ("cf_inline", "SECRET claim. cf. [M1] Pub [S1]. Tail [S2]."),
    # A citation-only hidden segment also marks the next paragraph (fail closed).
    ("cf_line", "SECRET claim.\ncf. [M1]\n\nNext [S1].\n\nTail [S2]."),
    ("cf_paren", "SECRET claim. (cf. [M1]) Pub [S1]. Tail [S2]."),
    ("ref_dot", "SECRET claim. Ref. [M1] Pub [S1]. Tail [S2]."),
]


@pytest.mark.parametrize("name,answer", SOURCE_DOT, ids=[c[0] for c in SOURCE_DOT])
def test_source_word_with_dot_leads_its_citation(conn, name, answer):
    for shared in (None, set()):
        out = drop_sentences_citing_labels(answer, {"M1"}, shared)
        assert "SECRET" not in out, (name, shared, out)
        assert out.endswith("Tail [S2]."), (name, shared, out)
    msg = {"role": "assistant", "content": answer, "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert "SECRET" not in msg["content"]


FOOTNOTE_FORMS = [
    ("case_variant", "Alice SECRET is pregnant[^Fn]. Pub [S1].\n\n[^fn]: [M1]"),
    ("long_label", f"SECRET claim[^{'a' * 40}]. Pub [S1].\n\n[^{'a' * 40}]: [M1]"),
]


@pytest.mark.parametrize("name,answer", FOOTNOTE_FORMS, ids=[c[0] for c in FOOTNOTE_FORMS])
def test_footnote_label_forms_cite_their_definition(conn, name, answer):
    for shared in (None, set()):
        out = drop_sentences_citing_labels(answer, {"M1"}, shared)
        assert out == "Pub [S1].", (name, shared, out)
    msg = {"role": "assistant", "content": answer, "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["content"] == "Pub [S1]."
