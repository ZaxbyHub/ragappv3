"""PR #1300 review RV5 — a leading citation block is attached by position.

A citation block at the head of a segment used to go to the PREVIOUS
segment wherever it stood, so ``"[M1] Alice's salary is 250k.\\n\\nThe
office opens at 9 [S1]."`` kept the personal sentence for a non-author
(and the paragraph-start form dropped the shared sentence instead). Now:

- at the start of the answer, of a paragraph or of a line the block
  belongs to the FOLLOWING text;
- after a sentence on the same line ("Fact one. [M1] Fact two.") it is the
  previous sentence's, as ``build_per_claim_sources`` attributes it;
- fail closed: a block holding a hidden label also marks the other
  neighbour (not across a paragraph break), copying only hidden labels so
  strict mode never gains a reason to keep an uncited sentence.

Each position is checked on every path that drops by this rule: the
session GET redaction (content and ``unverifiable_claims``), a failed turn
(``memories`` NULL, runner recorded), stream replay, and the strict wiki
compile. Also: a numbered-list marker is not a sentence end, a fenced code
block is one unit, and an answer with nothing dropped is returned as is.
"""

import json
import sqlite3

import pytest

from app.api.routes.chat import (
    _redact_foreign_personal_memories,
    _redact_stream_payloads_sync,
)
from app.services.wiki_citation_helpers import (
    drop_personal_memory_evidence,
    drop_sentences_citing_labels,
)

AUTHOR, READER = 1, 2
PERSONAL = "Alice's salary is 250k."
OFFICE = "The office opens at 9 [S1]."
LUNCH = "Lunch is at noon [S2]."

# (name, answer, what a reader other than the author must get).
POSITIONS = [
    ("answer_start", f"[M1] {PERSONAL}\n\n{OFFICE}", OFFICE),
    ("paragraph_start", f"{OFFICE}\n\n[M1] {PERSONAL}", OFFICE),
    # A single line break renders as a space: the block may close the line
    # above, so that sentence goes too (fail closed); the paragraph before
    # does not.
    ("line_start", f"{LUNCH}\n\n{OFFICE}\n[M1] {PERSONAL}", LUNCH),
    # Same line: the previous sentence's citation, and (fail closed) the
    # following sentence's too.
    ("mid_line", f"{OFFICE} [M1] {PERSONAL} {LUNCH}", LUNCH),
]
IDS = [p[0] for p in POSITIONS]


def _personal_entry():
    return {"id": 7, "memory_label": "M1", "content": "salary", "scope": "personal",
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


@pytest.mark.parametrize("name,answer,expected", POSITIONS, ids=IDS)
def test_dropper_attaches_leading_block_by_position(name, answer, expected):
    assert drop_sentences_citing_labels(answer, {"M1"}) == expected


@pytest.mark.parametrize("name,answer,expected", POSITIONS, ids=IDS)
def test_session_get_drops_personal_sentence_for_non_author(conn, name, answer, expected):
    msg = {"role": "assistant", "content": answer, "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["content"] == expected
    assert "salary" not in msg["content"]
    # The author reads the answer unchanged.
    own = {"role": "assistant", "content": answer, "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [own], AUTHOR, AUTHOR, [AUTHOR])
    assert own["content"] is answer


@pytest.mark.parametrize("name,answer,expected", POSITIONS, ids=IDS)
def test_unverifiable_claims_drop_personal_sentence(conn, name, answer, expected):
    msg = {"role": "assistant", "content": "Office hours [S1].",
           "unverifiable_claims": [answer], "memories": [_personal_entry()]}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["unverifiable_claims"] == [expected]


@pytest.mark.parametrize("name,answer,expected", POSITIONS, ids=IDS)
def test_failed_turn_unknown_label_drops_personal_sentence(conn, name, answer, expected):
    """A failed turn stores no memories; the runner is recorded, so a label
    no visible entry covers is dropped for anyone else."""
    msg = {"role": "assistant", "content": answer, "memories": None}
    _redact_foreign_personal_memories(conn, [msg], READER, AUTHOR, [AUTHOR])
    assert msg["content"] == expected


@pytest.mark.parametrize("name,answer,expected", POSITIONS, ids=IDS)
def test_stream_replay_drops_personal_sentence(conn, name, answer, expected):
    payloads = [
        json.dumps({"type": "content", "content": answer}),
        json.dumps({"type": "done", "memories_used": [_personal_entry()],
                    "repaired_content": answer, "turn_id": "t1"}),
    ]
    conn.executemany(
        "INSERT INTO chat_stream_events VALUES (1, 't1', ?, ?)", list(enumerate(payloads, 1))
    )
    frames = list(enumerate(payloads, 1))
    out = _redact_stream_payloads_sync(conn, 1, "t1", READER, frames)
    parsed = [json.loads(p) for _s, p in out]
    assert [f["content"] for f in parsed if f["type"] == "content"] == [expected]
    done = parsed[-1]
    assert done["repaired_content"] == expected
    assert "salary" not in json.dumps(parsed)
    # The author replays byte-identical.
    assert _redact_stream_payloads_sync(conn, 1, "t1", AUTHOR, frames) == frames


@pytest.mark.parametrize("name,answer,expected", POSITIONS, ids=IDS)
def test_strict_wiki_compile_drops_personal_sentence(conn, name, answer, expected):
    kept, mems, _pcs = drop_personal_memory_evidence(conn, answer, [_personal_entry()])
    assert kept == expected
    assert mems == []


def test_fail_closed_copy_gives_strict_mode_no_keep_credit():
    """Only hidden labels are copied to the other neighbour: a mid-line
    ``[S1, M1]`` drops the following sentence instead of crediting it."""
    answer = "Fact one [S2]. Alice is pregnant. [S1, M1] Uncited restatement. Other [S3]."
    assert drop_sentences_citing_labels(answer, set(), set()) == "Fact one [S2]. Other [S3]."
    assert drop_sentences_citing_labels(answer, {"M1"}) == "Fact one [S2]. Other [S3]."
    # A non-hidden mid-line block stays the previous sentence's: it does not
    # credit the uncited following sentence in strict mode.
    plain = "Shared fact. [S1] Uncited restatement."
    assert drop_sentences_citing_labels(plain, set(), set()) == "Shared fact. [S1]"


def test_line_start_block_without_hidden_label_belongs_to_following_text():
    answer = "Intro.\n[S1] Office fact."
    # Strict mode: the [S1] credits the following line, not the intro.
    assert drop_sentences_citing_labels(answer, set(), set()) == "[S1] Office fact."


def test_citation_only_segment_fails_closed_onto_following_text():
    answer = "Shared fact [S1]. [M1]\n\nAlice is pregnant.\n\nOther [S2]."
    assert drop_sentences_citing_labels(answer, {"M1"}) == "Other [S2]."


def test_numbered_list_marker_is_not_a_sentence_end():
    answer = "Items:\n1. secret salary [M1]\n2. public [S1]\n3. other [S2]"
    assert drop_sentences_citing_labels(answer, {"M1"}) == (
        "Items:\n2. public [S1]\n3. other [S2]"
    )


def test_fenced_code_block_is_one_unit():
    answer = "Run:\n\n```\nx = 1. secret salary [M1]\ny = 2\n```\n\nPublic [S1]."
    assert drop_sentences_citing_labels(answer, {"M1"}) == "Run:\n\nPublic [S1]."
    inline = "Run:\n```python\n- secret [M1]\n```\nPublic [S1]."
    assert drop_sentences_citing_labels(inline, {"M1"}) == "Run:\nPublic [S1]."
    # Unclosed fence: the rest of the answer is the block.
    assert drop_sentences_citing_labels("Ok [S1].\n```\na. b [M1]", {"M1"}) == "Ok [S1]."


@pytest.mark.parametrize("answer", [
    "[S1] Lead.\n\nNext [S4]. [S2] Mid [S5].\n[S3] Line.",
    "1. one [S1]\n2. two [S2]",
    "```\na. b [S1]\n```\nText [S2].",
    f"{OFFICE}\n\n[M2] Shared memory fact.",
])
def test_nothing_dropped_returns_original_object(answer):
    assert drop_sentences_citing_labels(answer, {"M1"}) is answer
    assert drop_sentences_citing_labels(answer, {"M1"}, {"M2"}) is answer


# The RV5 reviewer's markdown probe, pinned: (name, answer, labels,
# shared_labels, result). Abbreviation fragments ("Mr.", "e.g.") may stay;
# no cited content does. Forms outside the citation grammar are neither
# detected nor dropped (returned as the same object).
MARKDOWN_CASES = [
    ("eg", "The plan, e.g. salary 100k [M1]. Public fact [S1].", {"M1"}, None,
     "The plan, e.g. Public fact [S1]."),
    ("eg_strict", "The plan, e.g. salary 100k [M1]. Public fact [S1].", {"M1"}, set(),
     "Public fact [S1]."),
    ("decimal", "Pi is 3.14 and secret [M1]. Other [S1].", {"M1"}, None, "Other [S1]."),
    ("url", "See https://x.com/a.b secret [M1]. Ok [S1].", {"M1"}, None, "Ok [S1]."),
    ("numlist", "Items:\n1. secret [M1]\n2. public [S1]\n3. other [S2]", {"M1"}, None,
     "Items:\n2. public [S1]\n3. other [S2]"),
    ("nested", "- top [S1]\n  - secret [M1]\n  - pub [S2]\n- end [S3]", {"M1"}, None,
     "- top [S1]\n  - pub [S2]\n- end [S3]"),
    ("crlf", "Secret fact [M1].\r\n\r\nPublic fact [S1].", {"M1"}, None, "Public fact [S1]."),
    ("crlf_list", "Intro [S1].\r\n- secret [M1]\r\n- pub [S2]", {"M1"}, None,
     "Intro [S1].\r\n- pub [S2]"),
    ("lead", "[M1] Secret at line start.\n\nPublic [S1].", {"M1"}, None, "Public [S1]."),
    ("lead2", "Public [S1].\n[M1] Secret at line start.", {"M1"}, None, ""),
    ("code", "Run:\n\n```\nx = 1. secret [M1]\n```\n\nPublic [S1].", {"M1"}, None,
     "Run:\n\nPublic [S1]."),
    ("code_list", "```\n- secret [M1]\n- y\n```", {"M1"}, None, ""),
    ("softwrap", "Secret starts here\nand continues [M1]. Public [S1].", {"M1"}, None,
     "Public [S1]."),
    ("nospace", "Secret.[M1] Public [S1].", {"M1"}, None, ""),
    ("abbr_cite_after", "Mr. Smith earns 100k [M1]. Pub [S1].", {"M1"}, None, "Mr. Pub [S1]."),
    ("ellipsis", "Secret... earns 100k [M1]. Pub [S1].", {"M1"}, None, "Secret... Pub [S1]."),
    ("closing_paren", "(Secret earns 100k.) [M1] Pub [S1].", {"M1"}, None, ""),
    ("quote_end", 'He said "secret." [M1] Pub [S1].', {"M1"}, None, ""),
    ("colon_lists", "Details: secret is X; also Y [M1]", {"M1"}, None, ""),
    ("star_bold", "**Secret** salary [M1]\n**Pub** [S1]", {"M1"}, None, ""),
    ("table", "| a | b |\n|---|---|\n| secret | x [M1] |\n| pub | y [S1] |", {"M1"}, None,
     "| a | b |\n|---|---|\n| pub | y [S1] |"),
    ("hyphen_sp", "Secret A [M1]\n-pub [S1]", {"M1"}, None, ""),
    ("label_space", "Secret [M 1]. Pub [S1].", {"M1"}, None, None),
    ("lower", "Secret [m1]. Pub [S1].", {"M1"}, None, None),
    ("cite_paren", "Secret (M1). Pub [S1].", {"M1"}, None, None),
    ("fullwidth", "Secret 【M1】. Pub [S1].", {"M1"}, None, None),
    ("range", "Secret [M1-M2]. Pub [S1].", {"M2"}, None, None),
    ("double", "Secret [[M1]]. Pub [S1].", {"M1"}, None, "Pub [S1]."),
    ("caret", "Secret [^M1]. Pub [S1].", {"M1"}, None, None),
    ("same_obj", "A [S1]. B [S2].", {"M1"}, None, None),
    ("strict_K", "Fact [K1]. Secret uncited. Other [M2].", set(), {"M2"},
     "Fact [K1]. Other [M2]."),
    ("strict_D", "Fact [D1]. Uncited.", set(), set(), ""),
]


@pytest.mark.parametrize(
    "name,answer,labels,shared,expected", MARKDOWN_CASES, ids=[c[0] for c in MARKDOWN_CASES]
)
def test_markdown_probe_cases(name, answer, labels, shared, expected):
    out = drop_sentences_citing_labels(answer, labels, shared)
    if expected is None:
        assert out is answer
    else:
        assert out == expected
