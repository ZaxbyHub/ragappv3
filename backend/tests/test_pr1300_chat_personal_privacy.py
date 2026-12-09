"""PR #1300 F-001 / F-002 / session IDOR — personal memories stay author-only.

F-001: a chat answer that cited a personal memory still compiles into the
vault wiki, but every sentence citing the personal ``[M#]`` (its claim,
sources and extracted entities) and the personal memory itself never reach
the vault-readable wiki or the job's ``input_json`` (GET /api/wiki/claims,
/api/wiki/entities, /api/wiki/jobs, /api/wiki/jobs/{id}). The compiler
also ignores personal entries in jobs queued before the enqueue fix.

With a personal memory in the answer's context (cited, grouped as
``[M1, M2]``, or retrieved but uncited) only the sentences citing a
non-personal source compile; with none in context the answer compiles as
before.

Share links (#573, #1201 decision): GET /api/chat/sessions/{id} and fork stay
open to vault readers/writers who do not own the session.

F-002: nobody but its author — admins, share-link readers, a forker, a
batch-reconcile caller, a stream-replay reader — receives a personal memory
stored in ``chat_messages.memories`` or ``chat_stream_events``; the author
does. A fork persists only what the forking user may see.

Runs the real routes, the real enqueue helper, the real compiler and the
real SQLite schema (via the #1168 memory-scope harness).
"""

import asyncio
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(__file__))

from test_audit1115_k1_memory_scope import (  # noqa: E402
    ADMIN,
    ALICE,
    ALPHA,
    BOB,
    CAROL,
    _h,
    _MemoryScopeBase,
)

from app.api.deps import get_rag_engine  # noqa: E402
from app.config import settings  # noqa: E402
from app.services.memory_store import MemoryRecord  # noqa: E402
from app.services.rag_engine import RAGEngine  # noqa: E402
from app.services.wiki_compiler import WikiCompiler  # noqa: E402
from app.services.wiki_store import WikiStore  # noqa: E402

PERSONAL_TEXT = "Justice Sakyi is the AFOMIS Chief, a secret personal note"
SHARED_TEXT = "Maria Lopez is the BRAVO Deputy per the shared roster"
ANSWER = "Justice Sakyi is the AFOMIS Chief [M1]. Maria Lopez is the BRAVO Deputy [M2]."


class _Base(_MemoryScopeBase):
    def setUp(self):
        super().setUp()
        self._wiki_saved = (settings.wiki_enabled, settings.wiki_compile_on_query)
        settings.wiki_enabled = True
        settings.wiki_compile_on_query = True

    def tearDown(self):
        settings.wiki_enabled, settings.wiki_compile_on_query = self._wiki_saved
        super().tearDown()

    def _memory(self, user_id, content, scope) -> int:
        resp = self._create(user_id, content, scope, ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        return int(resp.json()["id"])

    def _memories_used(self, ids) -> list:
        """memories_used exactly as RAGEngine builds it for a cited answer."""
        conn = sqlite3.connect(self._db_path)
        try:
            records = []
            for mid in ids:
                row = conn.execute(
                    "SELECT id, content, vault_id, scope, created_by FROM memories WHERE id = ?",
                    (mid,),
                ).fetchone()
                records.append(
                    MemoryRecord(
                        id=row[0], content=row[1], category=None, tags=None, source=None,
                        vault_id=row[2], scope=row[3], created_by=row[4],
                    )
                )
        finally:
            conn.close()
        engine = RAGEngine.__new__(RAGEngine)
        done = engine._build_done_message(
            relevant_chunks=[],
            memories=records,
            score_type="distance",
            hybrid_status="disabled",
            fts_exceptions=0,
            rerank_status="disabled",
        )
        return done["memories_used"]

    def _stored_memories(self, session_id) -> str:
        conn = sqlite3.connect(self._db_path)
        try:
            return json.dumps(
                conn.execute(
                    "SELECT memories FROM chat_messages WHERE session_id = ?", (session_id,)
                ).fetchall()
            )
        finally:
            conn.close()

    def _job_inputs(self) -> list:
        conn = sqlite3.connect(self._db_path)
        try:
            jobs = WikiStore(conn).list_jobs(ALPHA)
        finally:
            conn.close()
        self.assertTrue(jobs, "no compile job was enqueued")
        return [
            json.loads(j.input_json) if isinstance(j.input_json, str) else j.input_json
            for j in jobs
        ]

    def _compile_jobs(self) -> None:
        inputs = self._job_inputs()
        conn = sqlite3.connect(self._db_path)
        try:
            compiler = WikiCompiler(conn, WikiStore(conn))
            for input_json in inputs:
                compiler.compile_query_job(ALPHA, input_json)
            conn.commit()
        finally:
            conn.close()

    def _carol_wiki_views(self) -> dict:
        views = {}
        for name in ("claims", "entities", "jobs"):
            resp = self.client.get(f"/api/wiki/{name}?vault_id={ALPHA}", headers=_h(CAROL))
            self.assertEqual(resp.status_code, 200, resp.text)
            views[name] = resp
        job_ids = [j["id"] for j in views["jobs"].json()["jobs"]]
        self.assertTrue(job_ids, "no compile job was enqueued")
        for jid in job_ids:
            resp = self.client.get(f"/api/wiki/jobs/{jid}?vault_id={ALPHA}", headers=_h(CAROL))
            self.assertEqual(resp.status_code, 200, resp.text)
            views[f"job{jid}"] = resp
        return views

    def _assert_no_personal_leak_and_shared_compiles(self, views):
        for name, resp in views.items():
            for needle in ("Sakyi", "secret personal", "AFOMIS"):
                self.assertNotIn(needle, resp.text, f"{needle!r} leaked via {name}")
        claims = views["claims"].json()["claims"]
        self.assertTrue(
            any("Maria Lopez is the BRAVO Deputy" in c["claim_text"] for c in claims),
            claims,
        )
        names = {e["canonical_name"] for e in views["entities"].json()["entities"]}
        self.assertIn("Maria Lopez", names)


class TestChatToWikiPersonalMemory(_Base):
    def test_memories_used_carries_scope_and_author(self):
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        used = self._memories_used([pid])
        self.assertEqual(used[0]["scope"], "personal")
        self.assertEqual(used[0]["created_by"], ALICE)

    def test_personal_sentences_dropped_from_compile_shared_sentences_compile(self):
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        from app.api.routes.chat import _enqueue_wiki_compile_job

        asyncio.run(
            _enqueue_wiki_compile_job(
                ALPHA, "who leads?", ANSWER, [], [], self._memories_used([pid, vid])
            )
        )
        self._compile_jobs()
        self._assert_no_personal_leak_and_shared_compiles(self._carol_wiki_views())

    def test_unscoped_memory_dicts_resolve_scope_from_memories_table(self):
        """Producers whose dicts lack ``scope`` are still filtered."""
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        used = self._memories_used([pid, vid])
        for m in used:
            m.pop("scope", None)
            m.pop("created_by", None)
        from app.api.routes.chat import _enqueue_wiki_compile_job

        asyncio.run(_enqueue_wiki_compile_job(ALPHA, "who leads?", ANSWER, [], [], used))
        job = json.dumps(self._job_inputs())
        self.assertNotIn("Sakyi", job)
        self.assertIn("Maria Lopez", job)

    def test_compiler_ignores_personal_memory_in_already_queued_job(self):
        """Defence in depth: a job queued before the enqueue fix (no scope in
        its dicts, personal content in input_json) compiles without the
        personal sentence, its source or its entities."""
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        used = self._memories_used([pid, vid])
        for m in used:
            m.pop("scope", None)
            m.pop("created_by", None)
        from app.services.wiki_citation_helpers import build_per_claim_sources

        legacy_input = {
            "user_query": "who leads?",
            "assistant_answer": ANSWER,
            "vault_id": ALPHA,
            "memories": used,
            "per_claim_sources": build_per_claim_sources(ANSWER, [], used, []),
            "wiki_refs": [],
            "doc_sources": [],
        }
        conn = sqlite3.connect(self._db_path)
        try:
            compiler = WikiCompiler(conn, WikiStore(conn))
            compiler.compile_query_job(ALPHA, legacy_input)
            conn.commit()
            sources = {
                r[0] for r in conn.execute(
                    "SELECT memory_id FROM wiki_claim_sources WHERE source_kind = 'memory'"
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertNotIn(pid, sources)
        self.assertIn(vid, sources)
        for name in ("claims", "entities"):
            resp = self.client.get(f"/api/wiki/{name}?vault_id={ALPHA}", headers=_h(CAROL))
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertNotIn("Sakyi", resp.text)
            self.assertIn("Maria Lopez", resp.text)


class TestChatSessionPrivacy(_Base):
    def _alice_session_with_memories(self):
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        resp = self.client.post(
            "/api/chat/sessions", json={"vault_id": ALPHA, "title": "t"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        sid = resp.json()["id"]
        used = self._memories_used([pid, vid])
        # A row stored before memories_used carried scope: resolved by id.
        legacy = dict(used[0])
        legacy.pop("scope", None)
        legacy.pop("created_by", None)
        legacy["memory_label"] = "M3"
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, memories, seq) "
                "VALUES (?, 'assistant', ?, ?, 1)",
                (sid, ANSWER, json.dumps(used + [legacy])),
            )
            conn.commit()
        finally:
            conn.close()
        return sid

    def test_share_link_reader_and_forker_get_200_without_personal_memories(self):
        """#573 share links stay open (#1201 decision; this test asserted 403
        under an earlier draft of this PR that owner-scoped the two routes):
        a non-owner vault reader opens the session and a non-owner vault
        writer forks it, and neither receives alice's personal memory."""
        sid = self._alice_session_with_memories()
        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(CAROL))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("secret personal", resp.text)
        mems = resp.json()["messages"][0]["memories"]
        self.assertEqual([m["memory_label"] for m in mems], ["M1", "M2", "M3"])
        self.assertEqual([m.get("redacted", False) for m in mems], [True, False, True])
        self.assertEqual(mems[1]["content"], SHARED_TEXT)
        # bob can write the vault but does not own the session.
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/fork", json={"message_index": 0}, headers=_h(BOB)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("secret personal", resp.text)
        self.assertNotIn("secret personal", self._stored_memories(resp.json()["id"]))

    def test_admin_does_not_see_personal_memories_author_does(self):
        sid = self._alice_session_with_memories()
        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(ADMIN))
        self.assertEqual(resp.status_code, 200, resp.text)
        mems = resp.json()["messages"][0]["memories"]
        # Personal entries keep their label (so [M#] does not fall back to a
        # positional, wrong memory in the UI) but lose their content.
        self.assertEqual([m["memory_label"] for m in mems], ["M1", "M2", "M3"])
        self.assertEqual([m.get("redacted", False) for m in mems], [True, False, True])
        self.assertEqual(mems[0]["content"], "")
        self.assertEqual(mems[1]["content"], SHARED_TEXT)
        self.assertNotIn("secret personal", resp.text)
        self.assertNotIn("Sakyi", json.dumps(mems))

        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(ALICE))
        self.assertEqual(resp.status_code, 200, resp.text)
        mems = resp.json()["messages"][0]["memories"]
        self.assertEqual([m["memory_label"] for m in mems], ["M1", "M2", "M3"])
        self.assertEqual(mems[0]["content"], PERSONAL_TEXT)

    def test_admin_fork_response_redacts_personal_memories(self):
        sid = self._alice_session_with_memories()
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/fork", json={"message_index": 0}, headers=_h(ADMIN)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("secret personal", resp.text)
        new_id = resp.json()["id"]
        resp = self.client.get(f"/api/chat/sessions/{new_id}", headers=_h(ADMIN))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("secret personal", resp.text)


def test_drop_sentences_groups_stranded_citations_like_per_claim_sources():
    """A citation stranded after the sentence split belongs to the previous
    sentence (as build_per_claim_sources attributes it), so that sentence is
    the one dropped; unaffected answers come back byte-identical."""
    from app.services.wiki_citation_helpers import drop_sentences_citing_labels

    answer = "Justice Sakyi is the AFOMIS Chief. [M1] Maria Lopez is the BRAVO Deputy [M2]."
    # RV5: a hidden label in a mid-line stranded block also marks the
    # following sentence (fail closed: the model may have meant either), so
    # dropping M1 takes both sentences.
    assert drop_sentences_citing_labels(answer, {"M1"}) == ""
    assert drop_sentences_citing_labels(answer, {"M2"}) == "Justice Sakyi is the AFOMIS Chief. [M1]"
    assert drop_sentences_citing_labels(answer, {"M9"}) is answer
    mixed = "Shared fact [S1][M1]. Other fact [S2]."
    assert drop_sentences_citing_labels(mixed, {"M1"}) == "Other fact [S2]."


# ---------------------------------------------------------------------------
# Every other session path (review round 2): batch echo, fork persistence,
# stream replay, and the wiki compile's grouped / uncited-sentence handling.
# ---------------------------------------------------------------------------


class _SessionPathsBase(_Base):

    def _seed_turn(self, scoped=True, runner=ALICE):
        """alice's session with one completed assistant turn citing her
        personal memory (M1) and a shared one (M2).

        The row records ``runner`` (alice), as every write path now stamps
        it. ``runner=None`` seeds a legacy row (written before PR #1300),
        which the redaction treats leniently (TestLegacyRowLeniency)."""
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        resp = self.client.post(
            "/api/chat/sessions", json={"vault_id": ALPHA, "title": "t"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        sid = resp.json()["id"]
        used = self._memories_used([pid, vid])
        if not scoped:
            # Rows stored before memories_used carried scope/created_by.
            for m in used:
                m.pop("scope", None)
                m.pop("created_by", None)
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, memories, seq, turn_id, "
                "status, runner_id) VALUES (?, 'assistant', ?, ?, 1, 'turn-abc', 'complete', ?)",
                (sid, ANSWER, json.dumps(used), runner),
            )
            conn.commit()
        finally:
            conn.close()
        return sid, pid, used

    def _stamp_turn(self, sid, turn, runner):
        """Record ``runner`` on a user row of stream turn ``turn`` (as the
        stream pre-write does): a turn with no row has no known author."""
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, seq, turn_id, "
                "status, runner_id) VALUES (?, 'user', 'q', 2, ?, 'complete', ?)",
                (sid, turn, runner),
            )
            conn.commit()
        finally:
            conn.close()

    def _delete_memory_row(self, mid):
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
            conn.commit()
        finally:
            conn.close()


class TestBatchEchoRedaction(_SessionPathsBase):
    def setUp(self):
        super().setUp()
        from app.main import app

        # tearDown (the #1168 harness) pops this override.
        app.dependency_overrides[get_rag_engine] = lambda: None

    def _batch(self, sid, user_id):
        return self.client.post(
            f"/api/chat/sessions/{sid}/messages/batch",
            json={"messages": [{"role": "assistant", "content": "x", "turn_id": "turn-abc"}]},
            headers=_h(user_id),
        )

    def test_admin_batch_reconcile_echo_redacts_authors_personal_memory(self):
        sid, _pid, _used = self._seed_turn()
        resp = self._batch(sid, ADMIN)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("secret personal", resp.text)
        mems = resp.json()["messages"][0]["memories"]
        self.assertEqual([m["memory_label"] for m in mems], ["M1", "M2"])
        self.assertEqual([m.get("redacted", False) for m in mems], [True, False])

    def test_author_batch_echo_keeps_personal_memory(self):
        sid, _pid, _used = self._seed_turn()
        resp = self._batch(sid, ALICE)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["messages"][0]["memories"][0]["content"], PERSONAL_TEXT)


class TestForkPersistsOnlyVisibleMemories(_SessionPathsBase):
    def _fork(self, sid, user_id):
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/fork", json={"message_index": 0}, headers=_h(user_id)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        if user_id != ALICE:
            self.assertNotIn("secret personal", resp.text)
        return resp.json()["id"]

    def test_admin_fork_stores_redacted_copy_that_survives_memory_deletion(self):
        sid, pid, _used = self._seed_turn(scoped=False)
        new_id = self._fork(sid, ADMIN)
        self.assertNotIn("secret personal", self._stored_memories(new_id))
        # Once the memory row is gone nothing could re-resolve the entry; the
        # admin's own fork must still not show it.
        self._delete_memory_row(pid)
        resp = self.client.get(f"/api/chat/sessions/{new_id}", headers=_h(ADMIN))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("secret personal", resp.text)
        mems = resp.json()["messages"][0]["memories"]
        self.assertEqual([m["memory_label"] for m in mems], ["M1", "M2"])
        self.assertEqual(mems[1]["content"], SHARED_TEXT)

    def test_unscoped_entry_with_deleted_row_belongs_to_original_owner(self):
        sid, pid, _used = self._seed_turn(scoped=False)
        self._delete_memory_row(pid)
        bob_fork = self._fork(sid, BOB)
        self.assertNotIn("secret personal", self._stored_memories(bob_fork))
        resp = self.client.get(f"/api/chat/sessions/{bob_fork}", headers=_h(BOB))
        self.assertNotIn("secret personal", resp.text)
        # The original owner forking her own session keeps her memory.
        alice_fork = self._fork(sid, ALICE)
        self.assertIn("secret personal", self._stored_memories(alice_fork))

    def test_author_fork_keeps_personal_memory_but_others_reading_it_do_not(self):
        sid, _pid, _used = self._seed_turn()
        alice_fork = self._fork(sid, ALICE)
        self.assertIn("secret personal", self._stored_memories(alice_fork))
        resp = self.client.get(f"/api/chat/sessions/{alice_fork}", headers=_h(CAROL))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("secret personal", resp.text)


class TestStreamReplayRedaction(_SessionPathsBase):
    def _seed_events(self, sid, used):
        done = json.dumps({"type": "done", "sources": [], "memories_used": used, "turn_id": "t1"})
        conn = sqlite3.connect(self._db_path)
        try:
            conn.executemany(
                "INSERT INTO chat_stream_events (session_id, turn_id, seq, payload) VALUES (?, 't1', ?, ?)",
                [(sid, 1, json.dumps({"type": "content", "content": "hi"})), (sid, 2, done)],
            )
            conn.commit()
        finally:
            conn.close()
        return done

    def _replay(self, sid, viewer, last_event_id):
        from unittest.mock import MagicMock

        from app.api.routes import chat as chat_routes
        from app.models.database import get_pool

        async def _run():
            resp = chat_routes.stream_chat_response(
                "q", [], MagicMock(), vault_id=ALPHA,
                durable_session_id=sid, durable_turn_id="t1",
                db_pool=get_pool(self._db_path), last_event_id=last_event_id,
                user_id=viewer,
            )
            out = []
            async for chunk in resp.body_iterator:
                out.append(chunk if isinstance(chunk, str) else chunk.decode())
            return "".join(out)

        return asyncio.run(_run())

    def test_admin_resume_gets_done_frame_without_authors_personal_memory(self):
        sid, _pid, used = self._seed_turn()
        self._seed_events(sid, used)
        wire = self._replay(sid, ADMIN, 1)
        self.assertIn('"type": "done"', wire)
        self.assertNotIn("secret personal", wire)
        self.assertIn("Maria Lopez", wire)
        self.assertIn('"redacted": true', wire)

    def test_author_resume_is_byte_identical(self):
        sid, _pid, used = self._seed_turn()
        done = self._seed_events(sid, used)
        wire = self._replay(sid, ALICE, 1)
        self.assertIn(f"data: {done}", wire)


class TestWikiCompileContextStrictness(_Base):
    def _enqueue_and_compile(self, answer, used, **kwargs):
        from app.api.routes.chat import _enqueue_wiki_compile_job

        asyncio.run(_enqueue_wiki_compile_job(ALPHA, "q", answer, [], [], used, **kwargs))
        self._compile_jobs()
        return self._carol_wiki_views()

    def _ids(self):
        return (
            self._memory(ALICE, PERSONAL_TEXT, "personal"),
            self._memory(ALICE, SHARED_TEXT, "vault"),
        )

    def test_grouped_citation_with_personal_label_is_dropped(self):
        pid, vid = self._ids()
        views = self._enqueue_and_compile(
            "Justice Sakyi is the AFOMIS Chief [M1, M2]. Maria Lopez is the BRAVO Deputy [M2].",
            self._memories_used([pid, vid]),
        )
        self._assert_no_personal_leak_and_shared_compiles(views)

    def test_uncited_sentence_dropped_when_personal_memory_cited(self):
        pid, vid = self._ids()
        views = self._enqueue_and_compile(
            "Justice Sakyi is the AFOMIS Chief. He reports to HQ weekly [M1]. "
            "Maria Lopez is the BRAVO Deputy [M2].",
            self._memories_used([pid, vid]),
        )
        self._assert_no_personal_leak_and_shared_compiles(views)

    def test_uncited_sentence_dropped_when_personal_memory_retrieved_but_uncited(self):
        pid, vid = self._ids()
        shared_only = [m for m in self._memories_used([pid, vid]) if m["memory_label"] == "M2"]
        views = self._enqueue_and_compile(
            "Justice Sakyi is the AFOMIS Chief. Maria Lopez is the BRAVO Deputy [M2].",
            shared_only,
            personal_memory_in_context=True,
        )
        self._assert_no_personal_leak_and_shared_compiles(views)

    def test_no_personal_memory_in_context_answer_unchanged(self):
        _pid, vid = self._ids()
        shared_only = [m for m in self._memories_used([_pid, vid]) if m["memory_label"] == "M2"]
        answer = "Justice Sakyi is the AFOMIS Chief. Maria Lopez is the BRAVO Deputy [M2]."
        from app.api.routes.chat import _enqueue_wiki_compile_job

        asyncio.run(_enqueue_wiki_compile_job(ALPHA, "q", answer, [], [], shared_only))
        self.assertEqual(self._job_inputs()[0]["assistant_answer"], answer)


class TestPersonalInContextFlag(_Base):
    def _records(self, ids):
        conn = sqlite3.connect(self._db_path)
        try:
            out = []
            for mid in ids:
                row = conn.execute(
                    "SELECT id, content, vault_id, scope, created_by FROM memories WHERE id = ?",
                    (mid,),
                ).fetchone()
                out.append(MemoryRecord(
                    id=row[0], content=row[1], category=None, tags=None, source=None,
                    vault_id=row[2], scope=row[3], created_by=row[4],
                ))
            return out
        finally:
            conn.close()

    def _done(self, ids, cited):
        engine = RAGEngine.__new__(RAGEngine)
        return engine._build_done_message(
            relevant_chunks=[], memories=self._records(ids), score_type="distance",
            hybrid_status="disabled", fts_exceptions=0, rerank_status="disabled",
            cited_labels=cited,
        )

    def test_engine_flags_uncited_personal_memory_in_context(self):
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        done = self._done([pid, vid], {"M2"})
        self.assertEqual([m["memory_label"] for m in done["memories_used"]], ["M2"])
        self.assertTrue(done["personal_memory_in_context"])
        self.assertFalse(self._done([vid], {"M1"})["personal_memory_in_context"])

    def _engine(self):
        from unittest.mock import MagicMock

        async def _gen():
            yield {"type": "content", "content": "Maria Lopez is the BRAVO Deputy [M1]."}
            yield {
                "type": "done", "sources": [], "personal_memory_in_context": True,
                "memories_used": [{"id": "1", "memory_label": "M1", "content": SHARED_TEXT}],
            }

        engine = MagicMock()
        engine.query = MagicMock(side_effect=lambda *a, **k: _gen())
        engine.llm_client = None
        return engine

    def test_stream_route_threads_flag_to_compile_and_not_to_client(self):
        from unittest.mock import AsyncMock, patch

        from app.api.routes import chat as chat_routes

        async def _run():
            resp = chat_routes.stream_chat_response("q", [], self._engine(), vault_id=ALPHA)
            out = []
            async for chunk in resp.body_iterator:
                out.append(chunk if isinstance(chunk, str) else chunk.decode())
            await asyncio.sleep(0.05)
            return "".join(out)

        with patch.object(chat_routes, "_enqueue_wiki_compile_job", new=AsyncMock()) as enq:
            wire = asyncio.run(_run())
        self.assertNotIn("personal_memory_in_context", wire)
        self.assertTrue(enq.await_args.kwargs["personal_memory_in_context"])

    def test_non_stream_route_threads_flag_to_compile(self):
        from unittest.mock import AsyncMock, patch

        from app.api.routes import chat as chat_routes

        async def _run():
            resp = await chat_routes.non_stream_chat_response("q", [], self._engine(), vault_id=ALPHA)
            await asyncio.sleep(0.05)
            return resp

        with patch.object(chat_routes, "_enqueue_wiki_compile_job", new=AsyncMock()) as enq:
            asyncio.run(_run())
        self.assertTrue(enq.await_args.kwargs["personal_memory_in_context"])


def test_drop_sentences_recognises_grouped_and_mixed_citations():
    from app.services.wiki_citation_helpers import drop_sentences_citing_labels

    answer = "Secret fact [M1, M2]. Mixed fact [S1, M1]. Shared fact [S1, M2]."
    assert drop_sentences_citing_labels(answer, {"M1"}) == "Shared fact [S1, M2]."
    # A grouped citation stranded by the sentence split joins the previous one;
    # holding a hidden label it also marks the following sentence (RV5 fail
    # closed: the block is ambiguous mid-line), so both go.
    assert drop_sentences_citing_labels("Secret fact. [M2, M1] Other [S1].", {"M1"}) == ""
    assert (
        drop_sentences_citing_labels("Secret fact. [M2, M1] Other [S1]. Doc [S2].", {"M1"})
        == "Doc [S2]."
    )
    # Strict mode keeps only sentences citing a non-personal source.
    strict = "Uncited claim. Shared memory [M2]. Doc [S1]. Unknown memory [M9]."
    assert (
        drop_sentences_citing_labels(strict, set(), shared_labels={"M2"})
        == "Shared memory [M2]. Doc [S1]."
    )


class TestGroupedPersonalCitationEndToEnd(_Base):
    """A personal memory cited ONLY in a grouped citation never compiles.

    parse_citations matches single ``[M#]`` blocks only; these tests feed
    its labels straight to _build_done_message, so memories_used omits M1
    and the personal-label set derived from it is empty (the engine itself
    now records grouped citations via cited_memory_labels, covered in
    test_pr1300_grouped_citation_reconcile.py). Two independent guards keep
    the personal fact out: strict mode drops any sentence citing an ``[M#]``
    not known to be shared, and the engine's ``personal_memory_labels``
    (every retrieved personal memory) is threaded to the compile job. These
    tests run the real parse_citations -> _build_done_message -> stream /
    non-stream route -> _enqueue_wiki_compile_job -> compile_query_job path.
    """

    _records = TestPersonalInContextFlag._records
    _done = TestPersonalInContextFlag._done

    def _route_engine(self, answer, ids):
        from unittest.mock import MagicMock

        from app.services.citation_validator import parse_citations

        _sources, cited_memories = parse_citations(answer)
        done = self._done(ids, set(cited_memories))

        async def _gen():
            yield {"type": "content", "content": answer}
            yield done

        engine = MagicMock()
        engine.query = MagicMock(side_effect=lambda *a, **k: _gen())
        engine.llm_client = None
        return engine, done

    def _run_route(self, answer, stream=True):
        from app.api.routes import chat as chat_routes

        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        engine, done = self._route_engine(answer, [pid, vid])
        # The precondition of the bug: the grouped personal label is
        # invisible to memories_used (parse_citations misses it).
        self.assertEqual([m["memory_label"] for m in done["memories_used"]], ["M2"])

        async def _run():
            if stream:
                resp = chat_routes.stream_chat_response("q", [], engine, vault_id=ALPHA)
                out = []
                async for chunk in resp.body_iterator:
                    out.append(chunk if isinstance(chunk, str) else chunk.decode())
                wire = "".join(out)
            else:
                wire = (await chat_routes.non_stream_chat_response(
                    "q", [], engine, vault_id=ALPHA
                )).model_dump_json()
            await asyncio.gather(*list(chat_routes._background_tasks))
            return wire

        from unittest.mock import AsyncMock, patch

        real_enqueue = chat_routes._enqueue_wiki_compile_job
        with patch.object(
            chat_routes, "_enqueue_wiki_compile_job", new=AsyncMock(wraps=real_enqueue)
        ) as enq:
            wire = asyncio.run(_run())
        # The route threads the engine's internal personal labels to the job.
        self.assertEqual(enq.await_args.kwargs["personal_memory_labels"], ["M1"])
        # Internal engine fields never reach the client.
        self.assertNotIn("personal_memory_labels", wire)
        self.assertNotIn("personal_memory_in_context", wire)
        inp = self._job_inputs()[0]
        blob = json.dumps(inp)
        for needle in ("Sakyi", "secret personal", "AFOMIS"):
            self.assertNotIn(needle, blob, f"{needle!r} leaked via input_json")
        self._compile_jobs()
        self._assert_no_personal_leak_and_shared_compiles(self._carol_wiki_views())

    def test_stream_grouped_personal_and_shared_memory_citation(self):
        self._run_route(
            "Justice Sakyi is the AFOMIS Chief [M1, M2]. Maria Lopez is the BRAVO Deputy [M2]."
        )

    def test_stream_grouped_document_and_personal_memory_citation(self):
        self._run_route(
            "Justice Sakyi is the AFOMIS Chief [S1, M1]. Maria Lopez is the BRAVO Deputy [M2]."
        )

    def test_non_stream_grouped_personal_and_shared_memory_citation(self):
        self._run_route(
            "Justice Sakyi is the AFOMIS Chief [M1, M2]. Maria Lopez is the BRAVO Deputy [M2].",
            stream=False,
        )

    def test_non_stream_grouped_document_and_personal_memory_citation(self):
        self._run_route(
            "Justice Sakyi is the AFOMIS Chief [S1, M1]. Maria Lopez is the BRAVO Deputy [M2].",
            stream=False,
        )

    def test_engine_lists_every_retrieved_personal_label_cited_or_not(self):
        pid = self._memory(ALICE, PERSONAL_TEXT, "personal")
        vid = self._memory(ALICE, SHARED_TEXT, "vault")
        self.assertEqual(self._done([pid, vid], {"M2"})["personal_memory_labels"], ["M1"])
        self.assertEqual(self._done([vid, pid], set())["personal_memory_labels"], ["M2"])
        self.assertEqual(self._done([vid], {"M1"})["personal_memory_labels"], [])

    def test_personal_labels_alone_drop_grouped_sentence(self):
        """personal_memory_labels guard, isolated: no in-context flag, no
        personal entry in memories — the labels alone drop the sentence."""
        from app.services.wiki_citation_helpers import drop_personal_memory_evidence

        shared = [{"id": "2", "memory_label": "M2", "scope": "vault", "content": SHARED_TEXT}]
        conn = sqlite3.connect(self._db_path)
        try:
            answer, kept, _ = drop_personal_memory_evidence(
                conn,
                "Justice Sakyi is the AFOMIS Chief [M1, M2]. Maria Lopez is the BRAVO Deputy [M2].",
                shared,
                personal_memory_labels=["M1"],
            )
        finally:
            conn.close()
        self.assertEqual(answer, "Maria Lopez is the BRAVO Deputy [M2].")
        self.assertEqual(kept, shared)


def test_strict_mode_drops_grouped_memory_label_not_known_shared():
    """Strict-mode guard, isolated: an [M#] outside shared_labels (here M1,
    absent from memories_used because it was cited only in grouped form)
    drops its sentence even when the sentence also cites a shared label."""
    from app.services.wiki_citation_helpers import drop_sentences_citing_labels

    answer = "Secret [M1, M2]. Secret doc [S1, M1]. Shared [M2]. Doc [S1]."
    assert (
        drop_sentences_citing_labels(answer, set(), shared_labels={"M2"})
        == "Shared [M2]. Doc [S1]."
    )


# ---------------------------------------------------------------------------
# Answer sentences citing a hidden personal memory (maintainer decision on
# PR #1300): every viewer but the memory's author gets the assistant answer
# without the sentences citing it — session reads, share links, fork, batch
# echo and stream replay/attach — by the wiki compile's sentence rule
# (non-strict: uncited restatements are a documented, accepted gap).
# ---------------------------------------------------------------------------

SHARED_SENTENCE = "Maria Lopez is the BRAVO Deputy [M2]."
PERSONAL_NEEDLES = ("Sakyi", "AFOMIS", "secret personal")


class TestAnswerSentenceRedaction(_SessionPathsBase):
    def _seed(self, answer=ANSWER):
        sid, pid, used = self._seed_turn()
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "UPDATE chat_messages SET content = ?, unverifiable_claims = ? WHERE session_id = ?",
                (answer, json.dumps(["Justice Sakyi is the AFOMIS Chief [M1].", "An uncited claim."]), sid),
            )
            conn.commit()
        finally:
            conn.close()
        return sid, pid, used

    def _assert_no_personal(self, text, where):
        for needle in PERSONAL_NEEDLES:
            self.assertNotIn(needle, text, f"{needle!r} leaked via {where}")

    def _stored_content(self, sid):
        conn = sqlite3.connect(self._db_path)
        try:
            return [r[0] for r in conn.execute(
                "SELECT content FROM chat_messages WHERE session_id = ? ORDER BY seq", (sid,)
            ).fetchall()]
        finally:
            conn.close()

    def test_share_reader_and_admin_get_answer_without_personal_sentence(self):
        sid, _pid, _used = self._seed()
        for viewer in (CAROL, ADMIN):
            resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(viewer))
            self.assertEqual(resp.status_code, 200, resp.text)
            # The WHOLE response, not only the memories array.
            self._assert_no_personal(resp.text, f"GET session as {viewer}")
            msg = resp.json()["messages"][0]
            self.assertEqual(msg["content"], SHARED_SENTENCE)
            self.assertEqual(msg["unverifiable_claims"], ["An uncited claim."])

    def test_author_gets_the_whole_answer(self):
        sid, _pid, _used = self._seed()
        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(ALICE))
        self.assertEqual(resp.status_code, 200, resp.text)
        msg = resp.json()["messages"][0]
        self.assertEqual(msg["content"], ANSWER)
        self.assertEqual(len(msg["unverifiable_claims"]), 2)
        self.assertEqual(msg["memories"][0]["content"], PERSONAL_TEXT)

    def test_grouped_personal_citation_sentence_is_dropped(self):
        sid, _pid, _used = self._seed(
            "Justice Sakyi is the AFOMIS Chief [M1, M2]. " + SHARED_SENTENCE
        )
        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(CAROL))
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_personal(resp.text, "GET session (grouped)")
        self.assertEqual(resp.json()["messages"][0]["content"], SHARED_SENTENCE)

    def test_fork_persists_redacted_answer_for_non_author_only(self):
        sid, _pid, _used = self._seed()
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/fork", json={"message_index": 0}, headers=_h(BOB)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_personal(resp.text, "fork response")
        bob_fork = resp.json()["id"]
        self.assertEqual(self._stored_content(bob_fork), [SHARED_SENTENCE])
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/fork", json={"message_index": 0}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._stored_content(resp.json()["id"]), [ANSWER])

    def test_admin_batch_echo_drops_personal_sentence_author_keeps_it(self):
        from app.main import app

        app.dependency_overrides[get_rag_engine] = lambda: None
        sid, _pid, _used = self._seed()
        body = {"messages": [{"role": "assistant", "content": "x", "turn_id": "turn-abc"}]}
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/messages/batch", json=body, headers=_h(ADMIN)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_personal(resp.text, "batch echo")
        self.assertEqual(resp.json()["messages"][0]["content"], SHARED_SENTENCE)
        # The stored row is untouched (completion fence) and the author's
        # echo carries the whole answer.
        self.assertEqual(self._stored_content(sid), [ANSWER])
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/messages/batch", json=body, headers=_h(ALICE)
        )
        self.assertEqual(resp.json()["messages"][0]["content"], ANSWER)

    # -- stream replay / attach -------------------------------------------

    def _seed_turn_events(self, sid, used, with_done=True):
        payloads = [
            json.dumps({"type": "stage", "stage": "drafting"}),
            json.dumps({"type": "reasoning_delta", "text": "Alice noted Justice Sakyi"}),
            json.dumps({"type": "content", "content": "Justice Sakyi is the "}),
            json.dumps({"type": "content", "content": "AFOMIS Chief [M1]. "}),
            json.dumps({"type": "content", "content": SHARED_SENTENCE}),
        ]
        if with_done:
            payloads.append(json.dumps({
                "type": "done", "sources": [], "memories_used": used, "turn_id": "t1",
                "repaired_content": ANSWER,
                "answer_contract": {"answer": ANSWER, "citations": [], "abstained": False},
                "unverifiable_claims": ["Justice Sakyi is the AFOMIS Chief [M1].", "Uncited."],
            }))
        conn = sqlite3.connect(self._db_path)
        try:
            conn.executemany(
                "INSERT INTO chat_stream_events (session_id, turn_id, seq, payload) VALUES (?, 't1', ?, ?)",
                [(sid, i, p) for i, p in enumerate(payloads, start=1)],
            )
            conn.commit()
        finally:
            conn.close()
        return payloads

    _replay = TestStreamReplayRedaction._replay

    @staticmethod
    def _wire_frames(wire):
        return [json.loads(line[len("data: "):]) for line in wire.splitlines()
                if line.startswith("data: ")]

    def test_admin_replay_has_no_personal_sentence_in_any_frame(self):
        sid, _pid, used = self._seed_turn()
        self._seed_turn_events(sid, used)
        for after in (0, 3):  # full replay, and a resume mid-answer
            wire = self._replay(sid, ADMIN, after)
            self._assert_no_personal(wire, f"admin replay after {after}")
            frames = self._wire_frames(wire)
            contents = [f["content"] for f in frames if f["type"] == "content"]
            self.assertEqual(contents, [SHARED_SENTENCE])
            self.assertNotIn("reasoning_delta", [f["type"] for f in frames])
            done = frames[-1]
            self.assertEqual(done["type"], "done")
            self.assertEqual(done["repaired_content"], SHARED_SENTENCE)
            self.assertEqual(done["answer_contract"]["answer"], SHARED_SENTENCE)
            self.assertEqual(done["unverifiable_claims"], ["Uncited."])
            self.assertIn("Maria Lopez", wire)

    def test_author_replay_is_byte_identical(self):
        from app.api.routes.chat import _sse_frame

        sid, _pid, used = self._seed_turn()
        payloads = self._seed_turn_events(sid, used)
        wire = self._replay(sid, ALICE, 0)
        self.assertEqual(
            wire, "".join(_sse_frame(p, i) for i, p in enumerate(payloads, start=1))
        )

    def test_non_author_replay_byte_identical_when_nothing_redacted(self):
        from app.api.routes.chat import _sse_frame

        sid, _pid, _used = self._seed_turn()
        # Both cited labels resolve to vault memories. (Dropping the
        # personal M1 entry from memories_used, as this test once did, now
        # leaves [M1] cited but uncovered, and a non-author loses every
        # sentence citing a label nothing covers — the failed-turn rule.)
        shared_only = self._memories_used([
            self._memory(ALICE, "Vault note one", "vault"),
            self._memory(ALICE, "Vault note two", "vault"),
        ])
        payloads = self._seed_turn_events(sid, shared_only)
        wire = self._replay(sid, ADMIN, 0)
        self.assertEqual(
            wire, "".join(_sse_frame(p, i) for i, p in enumerate(payloads, start=1))
        )

    def test_turn_without_done_fails_closed_for_non_owner(self):
        """A log cut off before its done frame (process killed mid-turn)
        cannot say which memory is personal: a reader other than the
        turn's runner gets no sentence citing any [M#]; the runner gets the
        frames byte-identical. With no row recorded for the turn (its
        pre-write failed) there is no known runner, so the session owner is
        redacted too (RV6 I-5: the owner fallback let an admin's turn leak
        to the owner)."""
        from app.api.routes.chat import _sse_frame

        sid, _pid, used = self._seed_turn()
        payloads = self._seed_turn_events(sid, used, with_done=False)
        wire = self._replay(sid, ADMIN, 0)
        self._assert_no_personal(wire, "admin replay of a done-less log")
        self.assertNotIn("Maria Lopez", wire)  # cites [M2]: unknown scope, dropped
        self.assertNotIn("AFOMIS Chief", self._replay(sid, ALICE, 0))
        self._stamp_turn(sid, "t1", ALICE)
        wire = self._replay(sid, ALICE, 0)
        self.assertEqual(
            wire, "".join(_sse_frame(p, i) for i, p in enumerate(payloads, start=1))
        )

    def test_admin_attaching_to_live_turn_never_gets_personal_deltas(self):
        """A duplicate POST by another user attaches to alice's LIVE turn:
        it is held until the turn finishes and then gets the redacted turn;
        alice's own connection streams the raw deltas."""
        from unittest.mock import MagicMock

        from app.api.routes import chat as chat_routes
        from app.models.database import get_pool

        sid, _pid, used = self._seed_turn()

        async def _run():
            gate = asyncio.Event()

            async def _gen():
                yield {"type": "content", "content": "Justice Sakyi is the AFOMIS Chief [M1]. "}
                await gate.wait()
                yield {"type": "content", "content": SHARED_SENTENCE}
                yield {"type": "done", "sources": [], "memories_used": used}

            engine = MagicMock()
            engine.query = MagicMock(side_effect=lambda *a, **k: _gen())
            engine.llm_client = None
            pool = get_pool(self._db_path)

            def _start(viewer):
                return chat_routes.stream_chat_response(
                    "q", [], engine, vault_id=ALPHA, durable_session_id=sid,
                    durable_turn_id="t-live", db_pool=pool, user_id=viewer,
                    is_admin=viewer == ADMIN,
                )

            async def _collect(resp):
                out = []
                async for chunk in resp.body_iterator:
                    out.append(chunk if isinstance(chunk, str) else chunk.decode())
                return "".join(out)

            alice_task = asyncio.create_task(_collect(_start(ALICE)))
            for _ in range(200):
                if (sid, "t-live") in chat_routes._turn_registry():
                    break
                await asyncio.sleep(0.01)
            admin_task = asyncio.create_task(_collect(_start(ADMIN)))
            await asyncio.sleep(0.2)
            gate.set()
            return await asyncio.wait_for(asyncio.gather(alice_task, admin_task), 20)

        alice_wire, admin_wire = asyncio.run(_run())
        self.assertIn("Justice Sakyi is the AFOMIS Chief [M1]", alice_wire)
        self._assert_no_personal(admin_wire, "admin live attach")
        contents = [f["content"] for f in self._wire_frames(admin_wire) if f["type"] == "content"]
        self.assertEqual(contents, [SHARED_SENTENCE])
        self.assertEqual(self._wire_frames(admin_wire)[-1]["type"], "done")


class TestFailedTurnAndRunnerRedaction(_SessionPathsBase):
    """PR #1300 review RV3: a failed or interrupted turn stores and logs no
    memories (``memories`` NULL, ``memories_used: []``), so a viewer other
    than the turn's runner loses every sentence citing an ``[M#]`` nothing
    covers; and the runner, not the session owner, is the turn's author."""

    PERSONAL_CITE = "Justice Sakyi is the AFOMIS Chief [M1]. "
    UNCITED = "No memory here."

    _replay = TestStreamReplayRedaction._replay
    _wire_frames = staticmethod(TestAnswerSentenceRedaction._wire_frames)
    _assert_no_personal = TestAnswerSentenceRedaction._assert_no_personal
    _stored_content = TestAnswerSentenceRedaction._stored_content

    def _events(self, sid, payloads, turn="t1"):
        conn = sqlite3.connect(self._db_path)
        try:
            conn.executemany(
                "INSERT INTO chat_stream_events (session_id, turn_id, seq, payload) "
                "VALUES (?, ?, ?, ?)",
                [(sid, turn, i, p) for i, p in enumerate(payloads, start=1)],
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _failed_tail(code="STREAM_INTERRUPTED"):
        # Exactly what every error/interrupt terminal path of chat.py logs.
        return [
            json.dumps({"type": "error", "message": "Chat stream interrupted", "code": code}),
            json.dumps({"type": "done", "sources": [], "memories_used": [], "wiki_used": [],
                        "kms_used": [], "score_type": "distance", "turn_id": "t1"}),
        ]

    def _replay_turn(self, sid, viewer, turn):
        from unittest.mock import MagicMock

        from app.api.routes import chat as chat_routes
        from app.models.database import get_pool

        async def _run():
            resp = chat_routes.stream_chat_response(
                "q", [], MagicMock(), vault_id=ALPHA, durable_session_id=sid,
                durable_turn_id=turn, db_pool=get_pool(self._db_path),
                last_event_id=0, user_id=viewer,
            )
            out = []
            async for chunk in resp.body_iterator:
                out.append(chunk if isinstance(chunk, str) else chunk.decode())
            return "".join(out)

        return asyncio.run(_run())

    def _run_live(self, sid, turn, runner, attacher, gen_factory, log_filter=None):
        """``runner`` starts a durable turn driven by ``gen_factory``;
        ``attacher`` (if any) attaches to it while live. Returns the wires."""
        from unittest.mock import MagicMock, patch

        from app.api.routes import chat as chat_routes
        from app.models.database import get_pool

        real_log = chat_routes._log_stream_event_sync

        def _log(db_pool, session_id, turn_id, seq, payload):
            if log_filter is None or log_filter(payload):
                real_log(db_pool, session_id, turn_id, seq, payload)

        async def _run():
            gate = asyncio.Event()
            engine = MagicMock()
            engine.query = MagicMock(side_effect=lambda *a, **k: gen_factory(gate))
            engine.llm_client = None
            pool = get_pool(self._db_path)

            def _start(viewer):
                return chat_routes.stream_chat_response(
                    "q", [], engine, vault_id=ALPHA, durable_session_id=sid,
                    durable_turn_id=turn, db_pool=pool, user_id=viewer,
                    is_admin=viewer == ADMIN,
                )

            async def _collect(resp):
                out = []
                async for chunk in resp.body_iterator:
                    out.append(chunk if isinstance(chunk, str) else chunk.decode())
                return "".join(out)

            tasks = [asyncio.create_task(_collect(_start(runner)))]
            for _ in range(200):
                if (sid, turn) in chat_routes._turn_registry():
                    break
                await asyncio.sleep(0.01)
            if attacher is not None:
                tasks.append(asyncio.create_task(_collect(_start(attacher))))
            await asyncio.sleep(0.2)
            gate.set()
            return await asyncio.wait_for(asyncio.gather(*tasks), 20)

        with patch.object(chat_routes, "_log_stream_event_sync", _log):
            return asyncio.run(_run())

    def _assistant_row(self, sid, turn):
        conn = sqlite3.connect(self._db_path)
        try:
            return conn.execute(
                "SELECT content, memories, status, runner_id FROM chat_messages "
                "WHERE session_id = ? AND turn_id = ? AND role = 'assistant'",
                (sid, turn),
            ).fetchone()
        finally:
            conn.close()

    def _get(self, sid, viewer):
        resp = self.client.get(f"/api/chat/sessions/{sid}", headers=_h(viewer))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp

    def test_interrupted_turn_replay_drops_cited_sentence_for_non_runner(self):
        """RV3 P1: content citing [M1], then the synthetic error + done with
        ``memories_used: []`` the producer's finally logs."""
        from app.api.routes.chat import _sse_frame

        sid, _pid, _used = self._seed_turn()
        payloads = [
            json.dumps({"type": "reasoning_delta", "text": "Alice noted Justice Sakyi"}),
            json.dumps({"type": "content", "content": self.PERSONAL_CITE}),
            json.dumps({"type": "content", "content": self.UNCITED + " "}),
            *self._failed_tail(),
        ]
        self._events(sid, payloads)
        # The pre-write stamped the runner (a turn with no row has no
        # author, so nobody would get it byte-identical: RV6 I-5).
        self._stamp_turn(sid, "t1", ALICE)
        for viewer in (ADMIN, CAROL):
            wire = self._replay(sid, viewer, 0)
            self._assert_no_personal(wire, f"interrupted-turn replay as {viewer}")
            frames = self._wire_frames(wire)
            self.assertEqual(
                [f["content"] for f in frames if f["type"] == "content"], [self.UNCITED]
            )
            self.assertEqual([f["type"] for f in frames][-2:], ["error", "done"])
        # The turn's author (its recorded runner) gets the log
        # byte-identical.
        self.assertEqual(
            self._replay(sid, ALICE, 0),
            "".join(_sse_frame(p, i) for i, p in enumerate(payloads, start=1)),
        )

    def test_failed_row_with_null_memories_redacted_on_get_fork_and_batch(self):
        """RV3 P2: a failed/interrupted durable row stores content but
        ``memories`` NULL — share reader, admin, forker and the batch echo
        lose the sentence citing the uncovered [M1]; the author keeps it."""
        from app.main import app

        sid, _pid, _used = self._seed_turn()
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "UPDATE chat_messages SET content = ?, memories = NULL, "
                "status = 'interrupted', unverifiable_claims = ? WHERE session_id = ?",
                (self.PERSONAL_CITE + self.UNCITED,
                 json.dumps([self.PERSONAL_CITE.strip(), "Uncited."]), sid),
            )
            conn.commit()
        finally:
            conn.close()
        for viewer in (CAROL, ADMIN):
            resp = self._get(sid, viewer)
            self._assert_no_personal(resp.text, f"GET failed row as {viewer}")
            msg = resp.json()["messages"][0]
            self.assertEqual(msg["content"], self.UNCITED)
            self.assertEqual(msg["unverifiable_claims"], ["Uncited."])
        self.assertEqual(
            self._get(sid, ALICE).json()["messages"][0]["content"],
            self.PERSONAL_CITE + self.UNCITED,
        )

        resp = self.client.post(
            f"/api/chat/sessions/{sid}/fork", json={"message_index": 0}, headers=_h(BOB)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_personal(resp.text, "fork response of a failed row")
        self.assertEqual(self._stored_content(resp.json()["id"]), [self.UNCITED])
        # The fork persists no hidden sentence in its stored claims either.
        conn = sqlite3.connect(self._db_path)
        try:
            (stored_claims,) = conn.execute(
                "SELECT unverifiable_claims FROM chat_messages WHERE session_id = ?",
                (resp.json()["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(json.loads(stored_claims), ["Uncited."])

        app.dependency_overrides[get_rag_engine] = lambda: None
        body = {"messages": [{"role": "assistant", "content": "x", "turn_id": "turn-abc"}]}
        resp = self.client.post(
            f"/api/chat/sessions/{sid}/messages/batch", json=body, headers=_h(ADMIN)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_personal(resp.text, "batch echo of a failed row")
        self.assertEqual(resp.json()["messages"][0]["content"], self.UNCITED)
        self.assertEqual(self._stored_content(sid), [self.PERSONAL_CITE + self.UNCITED])

    def test_engine_error_midstream_admin_attach_and_get_drop_cited_sentence(self):
        """RV3 P3: the engine streams a sentence citing alice's personal
        memory and then raises; the admin attached to the live turn and the
        admin's GET of the durable failed row both lose it."""
        sid, _pid, _used = self._seed_turn()
        personal = self.PERSONAL_CITE

        async def _gen(gate):
            yield {"type": "content", "content": personal}
            await gate.wait()
            raise RuntimeError("boom")

        alice_wire, admin_wire = self._run_live(sid, "t-err", ALICE, ADMIN, _gen)
        self.assertIn("Justice Sakyi is the AFOMIS Chief [M1]", alice_wire)
        self._assert_no_personal(admin_wire, "admin attach to a failing turn")
        self.assertEqual(self._wire_frames(admin_wire)[-1]["type"], "done")
        content, memories, status, runner = self._assistant_row(sid, "t-err")
        self.assertEqual((memories, status, runner), (None, "failed", ALICE))
        self._assert_no_personal(self._get(sid, ADMIN).text, "admin GET of failed turn")
        self.assertIn("Justice Sakyi", self._get(sid, ALICE).text)

    def test_done_less_in_process_log_fails_closed_after_hold(self):
        """A finished producer whose done frame never reached the log: the
        non-runner released by the hold reads a complete, done-less log and
        fails closed."""
        sid, _pid, _used = self._seed_turn()
        personal = self.PERSONAL_CITE

        async def _gen(gate):
            yield {"type": "content", "content": personal}
            await gate.wait()
            yield {"type": "content", "content": SHARED_SENTENCE}
            yield {"type": "done", "sources": [], "memories_used": []}

        _alice_wire, admin_wire = self._run_live(
            sid, "t-nodone", ALICE, ADMIN, _gen,
            log_filter=lambda p: '"done"' not in p,
        )
        self._assert_no_personal(admin_wire, "admin attach to a done-less log")

    def test_admin_runner_turn_in_owner_session_is_redacted_for_the_owner(self):
        """RV3 P5 / I-2: an admin runs a turn in alice's session citing the
        ADMIN's personal memory. The runner, not the session owner, is the
        author: alice loses the sentence on replay (done-less log and the
        failed one), on GET, and the admin keeps it."""
        from app.api.routes.chat import _sse_frame

        sid, _pid, _used = self._seed_turn()
        self._memory(ADMIN, "Admin private: Zebulon code 4471", "personal")
        admin_sentence = "The code is Zebulon 4471 [M1]. "

        async def _gen(gate):
            yield {"type": "content", "content": admin_sentence}
            await gate.wait()
            raise RuntimeError("process going away")

        (admin_wire,) = self._run_live(sid, "t5", ADMIN, None, _gen)
        self.assertIn("Zebulon", admin_wire)
        self.assertEqual(self._assistant_row(sid, "t5")[3], ADMIN)
        self.assertNotIn("Zebulon", self._replay_turn(sid, ALICE, "t5"))
        self.assertNotIn("Zebulon", self._get(sid, ALICE).text)
        self.assertIn("Zebulon", self._get(sid, ADMIN).text)

        # Process killed mid-turn: no terminal frames in the log.
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "DELETE FROM chat_stream_events WHERE session_id = ? AND turn_id = 't5' "
                "AND payload NOT LIKE '%\"type\": \"content\"%'",
                (sid,),
            )
            conn.commit()
            payloads = [r[0] for r in conn.execute(
                "SELECT payload FROM chat_stream_events WHERE session_id = ? "
                "AND turn_id = 't5' ORDER BY seq", (sid,)
            ).fetchall()]
            seqs = [r[0] for r in conn.execute(
                "SELECT seq FROM chat_stream_events WHERE session_id = ? "
                "AND turn_id = 't5' ORDER BY seq", (sid,)
            ).fetchall()]
        finally:
            conn.close()
        self.assertTrue(any("Zebulon" in p for p in payloads))
        self.assertNotIn("Zebulon", self._replay_turn(sid, ALICE, "t5"))
        self.assertEqual(
            self._replay_turn(sid, ADMIN, "t5"),
            "".join(_sse_frame(p, s) for s, p in zip(seqs, payloads)),
        )

    def test_admin_reconciles_its_own_turn_in_another_users_session(self):
        """RV3 I-3: the reconcile guard keys on the turn's recorded runner —
        an admin's reconcile of the turn it ran in alice's session lands;
        alice's reconcile of that turn keeps the stored row."""
        from app.main import app

        sid, _pid, _used = self._seed_turn()

        async def _gen(gate):
            yield {"type": "content", "content": "Partial answer. "}
            await gate.wait()
            raise RuntimeError("boom")

        self._run_live(sid, "t-adm", ADMIN, None, _gen)
        self.assertEqual(self._assistant_row(sid, "t-adm")[2], "failed")
        app.dependency_overrides[get_rag_engine] = lambda: None

        def _reconcile(viewer, content):
            body = {"messages": [{"role": "assistant", "content": content,
                                  "turn_id": "t-adm", "status": "interrupted"}]}
            resp = self.client.post(
                f"/api/chat/sessions/{sid}/messages/batch", json=body, headers=_h(viewer)
            )
            self.assertEqual(resp.status_code, 200, resp.text)

        _reconcile(ALICE, "Alice overwrite.")
        self.assertEqual(self._assistant_row(sid, "t-adm")[0], "Partial answer.")
        _reconcile(ADMIN, "Admin reconciled answer.")
        self.assertEqual(self._assistant_row(sid, "t-adm")[0], "Admin reconciled answer.")

    def test_memory_rescoped_after_the_turn_follows_its_live_scope(self):
        """RV3 I-4: the stored scope is a snapshot; a vault memory alice
        later withdraws to personal is hidden from other viewers of the old
        turn, and a personal one she later shares becomes visible."""
        sid, pid, used = self._seed_turn()
        vid = int(used[1]["id"])
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute("UPDATE memories SET scope = 'personal' WHERE id = ?", (vid,))
            conn.execute("UPDATE memories SET scope = 'vault' WHERE id = ?", (pid,))
            conn.commit()
        finally:
            conn.close()
        resp = self._get(sid, CAROL)
        self.assertNotIn("Maria Lopez", resp.text)
        self.assertIn("Justice Sakyi is the AFOMIS Chief [M1].", resp.text)
        self.assertEqual(
            [m.get("redacted", False) for m in resp.json()["messages"][0]["memories"]],
            [False, True],
        )
