"""PR #1300 review RV4 — citation grammar, markdown structure, legacy rows.

1. The sentence dropper parses citation groups with the SAME grammar the
   session redaction detects cited labels by (``[K1, M1]``, ``[M1; M2]``),
   so a personal ``[M#]`` cited in such a group is dropped on GET, the
   fork's stored content, the batch echo and stream replay — not only
   detected.
2. The dropper splits on markdown blocks as well as sentence ends and keeps
   the original separators, so one hidden bullet does not take the rest of
   the list (or the next paragraph) with it.
3. Rows with no ``runner_id`` were written before PR #1300, when no personal
   memory existed: they skip the unknown-label rule and their scope-less
   entries whose memory row is gone count as non-personal. Stamped rows do
   not get that leniency, and every write path stamps.

Runs the real routes and the real SQLite schema (the #1168 harness).
"""

import asyncio
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(__file__))

import test_pr1300_chat_personal_privacy as _privacy  # noqa: E402
from test_audit1115_k1_memory_scope import ADMIN, ALICE, ALPHA, BOB, CAROL, _h  # noqa: E402
from test_pr1300_chat_personal_privacy import (  # noqa: E402
    PERSONAL_TEXT,
    SHARED_SENTENCE,
    SHARED_TEXT,
    _SessionPathsBase,
)

from app.api.deps import get_rag_engine  # noqa: E402
from app.api.routes.chat import _cited_memory_labels  # noqa: E402
from app.models.database import migrate_add_chat_turn_columns  # noqa: E402
from app.services.rag_engine import cited_memory_labels as engine_cited_memory_labels  # noqa: E402
from app.services.wiki_citation_helpers import drop_sentences_citing_labels  # noqa: E402

KMS_GROUPED = "Sakyi lives in Accra [K1, M1]."
SEMICOLON_GROUPED = "Justice Sakyi is the AFOMIS Chief [M1; M2]."
LEAK_NEEDLES = ("Sakyi", "Accra", "AFOMIS")

MARKDOWN = (
    "## Team\n\n- Sakyi is Chief [M1]\n- Lopez is Deputy [M2]\n- Budget is 5M [S1]"
    "\n\nSummary paragraph [S1]."
)
MARKDOWN_WITHOUT_M1 = (
    "## Team\n\n- Lopez is Deputy [M2]\n- Budget is 5M [S1]\n\nSummary paragraph [S1]."
)


# ---------------------------------------------------------------------------
# 1. One citation grammar for the detector and the dropper.
# ---------------------------------------------------------------------------

GRAMMAR_SAMPLES = [
    KMS_GROUPED,
    SEMICOLON_GROUPED,
    "Doc and memory [S1 ,M3]. Other [S2].",
    "Draft [D1;M4]. Other [S2].",
    "Wiki, KMS and memory [W2, K3; M5]. Other [S2].",
]


def test_detector_and_dropper_share_one_grammar():
    for text in GRAMMAR_SAMPLES:
        detected = _cited_memory_labels(text)
        assert detected, text
        # The engine records exactly the labels the session redaction detects.
        assert engine_cited_memory_labels(text) == detected, text
        for label in detected:
            kept = drop_sentences_citing_labels(text, {label})
            assert label not in _cited_memory_labels(kept), (text, label, kept)
    # Outside the grammar: neither detected nor dropped (they cannot disagree).
    for text in ("Range [M1-M2].", "See [notes on M1]."):
        assert _cited_memory_labels(text) == set(), text
        assert drop_sentences_citing_labels(text, {"M1", "M2"}) is text


def test_kms_and_semicolon_groups_are_dropped():
    assert drop_sentences_citing_labels(f"{KMS_GROUPED} Fin [S1].", {"M1"}) == "Fin [S1]."
    assert drop_sentences_citing_labels(f"{SEMICOLON_GROUPED} Fin [S1].", {"M2"}) == "Fin [S1]."


def test_strict_mode_counts_kms_as_a_non_personal_source():
    answer = "KMS fact [K1]. Uncited claim. Personal [M1]."
    assert drop_sentences_citing_labels(answer, set(), shared_labels=set()) == "KMS fact [K1]."


class _Fixture(_SessionPathsBase):
    # Borrowed via the module so pytest does not re-collect those classes here.
    _events = _privacy.TestFailedTurnAndRunnerRedaction._events
    _replay_turn = _privacy.TestFailedTurnAndRunnerRedaction._replay_turn
    _get = _privacy.TestFailedTurnAndRunnerRedaction._get
    _stored_content = _privacy.TestAnswerSentenceRedaction._stored_content

    def _sql(self, query, args=()):
        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(query, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def _session(self, owner=ALICE):
        resp = self.client.post(
            "/api/chat/sessions", json={"vault_id": ALPHA, "title": "t"}, headers=_h(owner)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    def _insert(self, sid, content, memories, runner, turn="t1", status="complete", role="assistant"):
        conn = sqlite3.connect(self._db_path)
        try:
            cur = conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, memories, seq, turn_id, "
                "status, runner_id) VALUES (?, ?, ?, ?, (SELECT COALESCE(MAX(seq), 0) + 1 "
                "FROM chat_messages WHERE session_id = ?), ?, ?, ?)",
                (sid, role, content, None if memories is None else json.dumps(memories),
                 sid, turn, status, runner),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def _fork(self, sid, user_id):
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/fork", json={"message_index": 0}, headers=_h(user_id)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    def _batch(self, sid, user_id, content="x", turn="t1", status=None):
        from app.main import app

        # tearDown (the #1168 harness) pops this override.
        app.dependency_overrides[get_rag_engine] = lambda: None
        msg = {"role": "assistant", "content": content, "turn_id": turn}
        if status:
            msg["status"] = status
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/messages/batch", json={"messages": [msg]},
            headers=_h(user_id),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp

    def _assert_no_leak(self, text, where):
        for needle in LEAK_NEEDLES:
            self.assertNotIn(needle, text, f"{needle!r} leaked via {where}")


class TestGroupedKmsAndSemicolonCitationRedaction(_Fixture):
    """RV4 MEDIUM: ``[K1, M1]`` / ``[M1; M2]`` were detected as citing the
    personal M1 but not dropped, so the sentence reached every viewer."""

    def _seed(self, personal_sentence):
        sid = self._session()
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        used = self._memories_used([pid, vid])
        answer = f"{personal_sentence} {SHARED_SENTENCE}"
        self._insert(sid, answer, used, ALICE)
        return sid, used, answer

    def _check_every_path(self, personal_sentence):
        sid, used, answer = self._seed(personal_sentence)
        for viewer in (CAROL, ADMIN):
            resp = self._get(sid, viewer)
            self._assert_no_leak(resp.text, f"GET as {viewer}")
            self.assertEqual(resp.json()["messages"][0]["content"], SHARED_SENTENCE)
        self.assertEqual(self._get(sid, ALICE).json()["messages"][0]["content"], answer)

        bob_fork = self._fork(sid, BOB)
        self.assertEqual(self._stored_content(bob_fork), [SHARED_SENTENCE])

        resp = self._batch(sid, ADMIN)
        self._assert_no_leak(resp.text, "batch echo")
        self.assertEqual(resp.json()["messages"][0]["content"], SHARED_SENTENCE)

        self._events(sid, [
            json.dumps({"type": "content", "content": answer}),
            json.dumps({"type": "done", "sources": [], "memories_used": used, "turn_id": "t1"}),
        ])
        wire = self._replay_turn(sid, CAROL, "t1")
        self._assert_no_leak(wire, "stream replay")
        self.assertIn("Maria Lopez", wire)

    def test_kms_grouped_personal_citation_is_dropped_everywhere(self):
        self._check_every_path(KMS_GROUPED)

    def test_semicolon_grouped_personal_citation_is_dropped_everywhere(self):
        self._check_every_path(SEMICOLON_GROUPED)


# ---------------------------------------------------------------------------
# 2. Markdown structure survives a drop.
# ---------------------------------------------------------------------------


def test_hidden_bullet_keeps_heading_other_bullets_and_paragraph():
    assert drop_sentences_citing_labels(MARKDOWN, {"M1"}) == MARKDOWN_WITHOUT_M1
    # Dropping the last bullet keeps the paragraph break before the summary.
    assert drop_sentences_citing_labels(MARKDOWN, {"S1"}) == (
        "## Team\n\n- Sakyi is Chief [M1]\n- Lopez is Deputy [M2]"
    )
    # A nested item's indentation is its own; dropping it keeps the parent's.
    nested = "- a [S1]\n  - b [M1]\n- c [S1]"
    assert drop_sentences_citing_labels(nested, {"M1"}) == "- a [S1]\n- c [S1]"


def test_nothing_dropped_returns_the_input_object():
    assert drop_sentences_citing_labels(MARKDOWN, {"M9"}) is MARKDOWN
    strict_kept = "Doc [S1].\n\n- KMS [K1]"
    assert drop_sentences_citing_labels(strict_kept, set(), shared_labels=set()) is strict_kept


class TestMarkdownAnswerRedaction(_Fixture):
    def test_share_reader_keeps_the_list_structure(self):
        sid = self._session()
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        self._insert(sid, MARKDOWN, self._memories_used([pid, vid]), ALICE)
        resp = self._get(sid, CAROL)
        self.assertEqual(resp.json()["messages"][0]["content"], MARKDOWN_WITHOUT_M1)
        self.assertEqual(self._get(sid, ALICE).json()["messages"][0]["content"], MARKDOWN)


# ---------------------------------------------------------------------------
# 3. Legacy rows (no runner recorded) vs stamped rows.
# ---------------------------------------------------------------------------

LEGACY_GROUPED = "Maria Lopez is the BRAVO Deputy [M1]. The team meets Mondays [M1, M2]. Fin."
LEGACY_SINGLE = "Maria Lopez is the BRAVO Deputy [M1]. Fin."


class TestLegacyRowLeniency(_Fixture):
    def _scopeless_vault_entry(self):
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        used = self._memories_used([vid])
        for m in used:
            m.pop("scope", None)
            m.pop("created_by", None)
        return vid, used

    def test_legacy_row_skips_unknown_label_rule_stamped_row_does_not(self):
        """(a) A pre-#1168 row: the grouped-only M2 is missing from its
        memories (the old citation parse) but no personal memory existed."""
        _vid, used = self._scopeless_vault_entry()
        legacy = self._session()
        self._insert(legacy, LEGACY_GROUPED, used, None)
        stamped = self._session()
        self._insert(stamped, LEGACY_GROUPED, used, ALICE)
        self.assertEqual(self._get(legacy, CAROL).json()["messages"][0]["content"], LEGACY_GROUPED)
        self.assertEqual(
            self._get(stamped, CAROL).json()["messages"][0]["content"],
            "Maria Lopez is the BRAVO Deputy [M1]. Fin.",
        )

    def test_legacy_scopeless_entry_with_deleted_row_is_non_personal(self):
        """(b) The memory row is gone and the entry carries no scope: on a
        legacy row it was a vault/global memory; on a stamped row it is
        treated as the author's."""
        vid, used = self._scopeless_vault_entry()
        legacy = self._session()
        self._insert(legacy, LEGACY_SINGLE, used, None)
        stamped = self._session()
        self._insert(stamped, LEGACY_SINGLE, used, ALICE)
        self._delete_memory_row(vid)
        msg = self._get(legacy, CAROL).json()["messages"][0]
        self.assertEqual(msg["content"], LEGACY_SINGLE)
        self.assertEqual(msg["memories"][0]["content"], SHARED_TEXT)
        self.assertFalse(msg["memories"][0].get("redacted", False))
        msg = self._get(stamped, CAROL).json()["messages"][0]
        self.assertEqual(msg["content"], "Fin.")
        self.assertTrue(msg["memories"][0]["redacted"])

    def test_legacy_row_still_redacts_explicit_and_live_personal_scope(self):
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        used = self._memories_used([pid])  # scope: personal, stored on the entry
        explicit = self._session()
        self._insert(explicit, "Justice Sakyi is the AFOMIS Chief [M1]. Fin.", used, None)
        self._delete_memory_row(pid)
        msg = self._get(explicit, CAROL).json()["messages"][0]
        self._assert_no_leak(json.dumps(msg), "legacy row, explicit personal scope")
        self.assertEqual(msg["content"], "Fin.")

        # A scope-less entry whose LIVE memory row is (now) personal.
        pid2 = self._memory(ALICE, PERSONAL_TEXT, "personal")
        live_used = self._memories_used([pid2])
        for m in live_used:
            m.pop("scope", None)
            m.pop("created_by", None)
        live = self._session()
        self._insert(live, "Justice Sakyi is the AFOMIS Chief [M1]. Fin.", live_used, None)
        msg = self._get(live, CAROL).json()["messages"][0]
        self._assert_no_leak(json.dumps(msg), "legacy row, live personal scope")
        self.assertEqual(msg["content"], "Fin.")

    def test_fork_of_legacy_row_stays_legacy(self):
        _vid, used = self._scopeless_vault_entry()
        sid = self._session()
        self._insert(sid, LEGACY_GROUPED, used, None)
        bob_fork = self._fork(sid, BOB)
        self.assertEqual(self._stored_content(bob_fork), [LEGACY_GROUPED])
        self.assertEqual(
            self._sql("SELECT runner_id FROM chat_messages WHERE session_id = ?", (bob_fork,)),
            [(None,)],
        )
        self.assertEqual(self._get(bob_fork, BOB).json()["messages"][0]["content"], LEGACY_GROUPED)

    def test_replay_of_legacy_turn_skips_unknown_label_rule(self):
        """A done-less log: a legacy turn (rows, none stamped) is replayed
        as is; a stamped turn and a turn with no row at all fail closed."""
        from app.api.routes.chat import _sse_frame

        payloads = [json.dumps({"type": "content", "content": LEGACY_SINGLE})]
        legacy = self._session()
        self._insert(legacy, "q", None, None, turn="tl", status="pending", role="user")
        self._events(legacy, payloads, turn="tl")
        self.assertEqual(
            self._replay_turn(legacy, CAROL, "tl"),
            "".join(_sse_frame(p, i) for i, p in enumerate(payloads, start=1)),
        )

        stamped = self._session()
        self._insert(stamped, "q", None, ALICE, turn="tl", status="pending", role="user")
        self._events(stamped, payloads, turn="tl")
        self.assertNotIn("Maria Lopez", self._replay_turn(stamped, CAROL, "tl"))

        rowless = self._session()  # pre-write failed: frames but no row
        self._events(rowless, payloads, turn="tl")
        self.assertNotIn("Maria Lopez", self._replay_turn(rowless, CAROL, "tl"))


# ---------------------------------------------------------------------------
# 4. Every write path stamps the runner; the migration adds the column.
# ---------------------------------------------------------------------------


class TestRunnerStamping(_Fixture):
    def _runners(self, sid):
        return [r[0] for r in self._sql(
            "SELECT runner_id FROM chat_messages WHERE session_id = ? ORDER BY seq", (sid,)
        )]

    def test_add_message_stamps_the_caller(self):
        from app.main import app

        app.dependency_overrides[get_rag_engine] = lambda: None
        sid = self._session()
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/messages",
            json={"role": "assistant", "content": "Answer."}, headers=_h(ALICE),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._runners(sid), [ALICE])

    def test_batch_insert_stamps_the_caller(self):
        sid = self._session()
        self._batch(sid, ALICE, content="Answer.", turn="tb")
        self.assertEqual(self._runners(sid), [ALICE])

    def test_batch_reconcile_of_legacy_row_stamps_the_caller(self):
        sid = self._session()
        self._insert(sid, "partial", None, None, turn="tr", status="interrupted")
        self._batch(sid, ALICE, content="Final answer.", turn="tr", status="complete")
        self.assertEqual(self._stored_content(sid), ["Final answer."])
        self.assertEqual(self._runners(sid), [ALICE])

    def test_fork_keeps_the_source_runner(self):
        sid = self._session()
        self._insert(sid, "Admin's answer.", None, ADMIN)
        bob_fork = self._fork(sid, BOB)
        self.assertEqual(self._runners(bob_fork), [ADMIN])

    def test_stream_prewrite_and_finalize_stamp_the_runner(self):
        from unittest.mock import MagicMock

        from app.api.routes import chat as chat_routes
        from app.models.database import get_pool

        sid = self._session()

        async def _gen(*_a, **_k):
            yield {"type": "content", "content": "Streamed answer."}
            yield {"type": "done", "sources": [], "memories_used": []}

        async def _run():
            engine = MagicMock()
            engine.query = MagicMock(side_effect=_gen)
            engine.llm_client = None
            resp = chat_routes.stream_chat_response(
                "q", [], engine, vault_id=ALPHA, durable_session_id=sid,
                durable_turn_id="ts", db_pool=get_pool(self._db_path), user_id=ALICE,
            )
            async for _chunk in resp.body_iterator:
                pass
            for _ in range(200):
                if len(self._runners(sid)) == 2:
                    break
                await asyncio.sleep(0.01)

        asyncio.run(_run())
        self.assertEqual(
            self._sql(
                "SELECT role, runner_id FROM chat_messages WHERE session_id = ? ORDER BY seq",
                (sid,),
            ),
            [("user", ALICE), ("assistant", ALICE)],
        )


def test_migration_adds_runner_id_to_existing_database_idempotently(tmp_path):
    db_path = tmp_path / "pre-1300.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE chat_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                user_id INTEGER,
                title TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                sources TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO chat_sessions (vault_id, user_id, title) VALUES (1, 1, 'Legacy');
            INSERT INTO chat_messages (session_id, role, content) VALUES (1, 'assistant', 'old');
            """
        )
        conn.commit()

        def _cols():
            return [row[1] for row in conn.execute("PRAGMA table_info(chat_messages)")]

        assert "runner_id" not in _cols()
        migrate_add_chat_turn_columns(str(db_path))
        cols = _cols()
        assert cols.count("runner_id") == 1
        assert conn.execute("SELECT runner_id FROM chat_messages").fetchall() == [(None,)]
        migrate_add_chat_turn_columns(str(db_path))
        assert _cols() == cols
        assert conn.execute("SELECT content, runner_id FROM chat_messages").fetchall() == [
            ("old", None)
        ]
    finally:
        conn.close()
