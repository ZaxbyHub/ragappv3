"""PR #1300 review: grouped-only personal citations and non-author reconcile.

1. A personal memory cited ONLY in a grouped block (``[M1, M2]`` /
   ``[S1, M1]``) must still be recorded in the turn's ``memories_used``, or
   session reads cannot tell its sentence is hidden and serve it to share-link
   readers and admins. Runs the real ``cited_memory_labels`` (the engine's
   call-site label extraction, built on the real ``parse_citations``) ->
   ``_build_done_message`` -> stored row -> GET session / stream replay.

2. A batch reconcile by a caller other than the session owner (an admin, or
   any vault writer on a legacy NULL-owner session) must not overwrite the
   author's stored, not-yet-complete row with the redacted copy it was
   served. The owner's reconcile is unchanged.

Runs the real routes and SQLite schema (via the #1168 memory-scope harness).
"""

import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(__file__))

import test_pr1300_chat_personal_privacy as _privacy  # noqa: E402
from test_audit1115_k1_memory_scope import ADMIN, ALICE, ALPHA, BOB, CAROL, _h  # noqa: E402
from test_pr1300_chat_personal_privacy import (  # noqa: E402
    PERSONAL_NEEDLES,
    PERSONAL_TEXT,
    SHARED_SENTENCE,
    SHARED_TEXT,
    _SessionPathsBase,
)

from app.api.deps import get_rag_engine  # noqa: E402
from app.services.rag_engine import cited_memory_labels  # noqa: E402

PERSONAL_SENTENCE_MM = "Justice Sakyi is the AFOMIS Chief [M1, M2]."
PERSONAL_SENTENCE_SM = "Justice Sakyi is the AFOMIS Chief [S1, M1]."


def test_cited_memory_labels_include_grouped_blocks():
    assert cited_memory_labels("A [M1, M2]. B [S1, M3]. C [M4].") == {"M1", "M2", "M3", "M4"}
    assert cited_memory_labels("Only docs [S1, S2] and [W1].") == set()


class TestGroupedOnlyPersonalCitationSessionRedaction(_SessionPathsBase):
    # Borrowed via the module so pytest does not re-collect those classes here.
    _records = _privacy.TestPersonalInContextFlag._records
    _done = _privacy.TestPersonalInContextFlag._done
    _replay = _privacy.TestStreamReplayRedaction._replay

    def _seed(self, personal_sentence):
        """alice's session holding a turn stored exactly as the engine builds
        it: memories_used from the real call-site label extraction."""
        answer = f"{personal_sentence} {SHARED_SENTENCE}"
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        done = self._done([pid, vid], cited_memory_labels(answer))
        # The grouped-only personal label is recorded (the bug: it was not).
        self.assertEqual([m["memory_label"] for m in done["memories_used"]], ["M1", "M2"])
        resp = self.client.post(
            "/api/chat/sessions", json={"vault_id": ALPHA, "title": "t"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        sid = resp.json()["id"]
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, memories, seq, turn_id, status) "
                "VALUES (?, 'assistant', ?, ?, 1, 't1', 'complete')",
                (sid, answer, json.dumps(done["memories_used"])),
            )
            conn.executemany(
                "INSERT INTO chat_stream_events (session_id, turn_id, seq, payload) VALUES (?, 't1', ?, ?)",
                [
                    (sid, 1, json.dumps({"type": "content", "content": answer})),
                    (sid, 2, json.dumps({
                        "type": "done", "sources": [],
                        "memories_used": done["memories_used"], "turn_id": "t1",
                    })),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        return sid, answer

    def _assert_no_personal(self, text, where):
        for needle in PERSONAL_NEEDLES:
            self.assertNotIn(needle, text, f"{needle!r} leaked via {where}")

    def _check(self, personal_sentence):
        sid, answer = self._seed(personal_sentence)
        for viewer in (CAROL, ADMIN):
            resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(viewer))
            self.assertEqual(resp.status_code, 200, resp.text)
            # The WHOLE response, not only the memories array.
            self._assert_no_personal(resp.text, f"GET session as {viewer}")
            self.assertEqual(resp.json()["messages"][0]["content"], SHARED_SENTENCE)
        wire = self._replay(sid, ADMIN, 0)
        self._assert_no_personal(wire, "admin stream replay")
        self.assertIn("Maria Lopez is the BRAVO Deputy", wire)

        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(ALICE))
        self.assertEqual(resp.status_code, 200, resp.text)
        msg = resp.json()["messages"][0]
        self.assertEqual(msg["content"], answer)
        self.assertEqual(msg["memories"][0]["content"], PERSONAL_TEXT)
        self.assertIn("Justice Sakyi is the AFOMIS Chief", self._replay(sid, ALICE, 0))

    def test_grouped_personal_and_shared_memory_citation(self):
        self._check(PERSONAL_SENTENCE_MM)

    def test_grouped_document_and_personal_memory_citation(self):
        self._check(PERSONAL_SENTENCE_SM)


class TestNonOwnerReconcileKeepsAuthorsRow(_SessionPathsBase):
    def setUp(self):
        super().setUp()
        from app.main import app

        # tearDown (the #1168 harness) pops this override.
        app.dependency_overrides[get_rag_engine] = lambda: None

    def _seed_interrupted(self, null_owner=False, personal=True):
        # A null-owner session models "no author known": a legacy row
        # (no runner recorded) on a session with no owner. Rows written now
        # record their runner, which IS a known author.
        sid, _pid, used = self._seed_turn(runner=None if null_owner else ALICE)
        if not personal:
            used = [used[1]]
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "UPDATE chat_messages SET status = 'interrupted', memories = ? WHERE session_id = ?",
                (json.dumps(used), sid),
            )
            if null_owner:
                conn.execute("UPDATE chat_sessions SET user_id = NULL WHERE id = ?", (sid,))
            conn.commit()
            stored = conn.execute(
                "SELECT content, memories, status FROM chat_messages WHERE session_id = ?", (sid,)
            ).fetchone()
        finally:
            conn.close()
        return sid, used, stored

    def _stored(self, sid):
        conn = sqlite3.connect(self._db_path)
        try:
            return conn.execute(
                "SELECT content, memories, status FROM chat_messages WHERE session_id = ?", (sid,)
            ).fetchone()
        finally:
            conn.close()

    def _reconcile(self, sid, user_id, content, memories, status="failed"):
        return self.client.post(
            f"/api/chat/sessions/{sid}/messages/batch",
            json={"messages": [{
                "role": "assistant", "content": content, "turn_id": "turn-abc",
                "status": status, "memories": memories,
            }]},
            headers=_h(user_id),
        )

    def _redacted_view(self, sid, viewer):
        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(viewer))
        self.assertEqual(resp.status_code, 200, resp.text)
        msg = resp.json()["messages"][0]
        self.assertTrue(msg["memories"][0].get("redacted"))
        return msg

    def test_admin_reconcile_does_not_overwrite_authors_interrupted_row(self):
        sid, _used, stored = self._seed_interrupted()
        view = self._redacted_view(sid, ADMIN)
        resp = self._reconcile(sid, ADMIN, view["content"], view["memories"])
        self.assertEqual(resp.status_code, 200, resp.text)
        for needle in PERSONAL_NEEDLES:
            self.assertNotIn(needle, resp.text)
        self.assertEqual(self._stored(sid), stored)
        # The author still reads the whole answer and her memory.
        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(ALICE))
        msg = resp.json()["messages"][0]
        self.assertIn("Justice Sakyi is the AFOMIS Chief", msg["content"])
        self.assertEqual(msg["memories"][0]["content"], PERSONAL_TEXT)
        self.assertEqual(msg["status"], "interrupted")

    def test_owner_reconcile_still_overwrites_interrupted_row(self):
        sid, used, _stored = self._seed_interrupted()
        resp = self._reconcile(sid, ALICE, "Owner final answer [M1].", used[:1])
        self.assertEqual(resp.status_code, 200, resp.text)
        content, memories, status = self._stored(sid)
        self.assertEqual(content, "Owner final answer [M1].")
        self.assertEqual(json.loads(memories), used[:1])
        self.assertEqual(status, "failed")

    def test_null_owner_session_reconcile_keeps_row_with_hidden_personal_memory(self):
        sid, _used, stored = self._seed_interrupted(null_owner=True)
        view = self._redacted_view(sid, BOB)
        resp = self._reconcile(sid, BOB, view["content"], view["memories"])
        self.assertEqual(resp.status_code, 200, resp.text)
        for needle in PERSONAL_NEEDLES:
            self.assertNotIn(needle, resp.text)
        self.assertEqual(self._stored(sid), stored)

    def test_null_owner_session_reconcile_without_personal_memory_still_updates(self):
        sid, used, _stored = self._seed_interrupted(null_owner=True, personal=False)
        resp = self._reconcile(sid, BOB, "Bob final answer [M2].", used)
        self.assertEqual(resp.status_code, 200, resp.text)
        content, _memories, status = self._stored(sid)
        self.assertEqual(content, "Bob final answer [M2].")
        self.assertEqual(status, "failed")
