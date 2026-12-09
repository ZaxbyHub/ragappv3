"""PR #1300 review follow-ups on memory scope (issue #1168).

- PUT on another user's personal memory answers 404 whatever the body shape
  (no 422-vs-404 existence oracle).
- The published-to-wiki check's identical-page fallback only looks in vaults
  the memory could have been promoted into.
- promote_memory's under-lock recheck refuses a memory moved to another
  vault (or to the global tier) after promote read it.
- A promote that fails mid-write rolls its open transaction back, so the next
  promote on the same connection cannot commit the half-written step.
- Lookup indexes on wiki_claim_sources(memory_id), document_actions(file_id)
  and memories(created_by) exist on fresh and migrated databases and are used.
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import test_audit1115_k1_memory_scope as k1  # noqa: E402

from app.config import settings  # noqa: E402
from app.models.database import SCHEMA, run_migrations  # noqa: E402
from app.services.wiki_compiler import WikiCompiler  # noqa: E402
from app.services.wiki_store import WikiStore  # noqa: E402

ALPHA, BETA = k1.ALPHA, k1.BETA
ADMIN, ALICE, BOB = k1.ADMIN, k1.ALICE, k1.BOB
_h = k1._h


def _create_page(db_path: str, vault_id: int, markdown: str):
    conn = sqlite3.connect(db_path)
    try:
        return WikiStore(conn).create_page(
            vault_id=vault_id, title="Page", page_type="entity", markdown=markdown
        )
    finally:
        conn.close()


class TestPutPersonalMemoryIsNoExistenceOracle(k1._MemoryScopeBase):
    def test_vault_id_without_scope_on_anothers_personal_memory_is_404(self):
        resp = self._create(ALICE, "alice private orchid note", "personal", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])

        missing = self.client.put(
            "/api/memories/987654", json={"vault_id": ALPHA}, headers=_h(BOB)
        )
        self.assertEqual(missing.status_code, 404, missing.text)
        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"vault_id": ALPHA}, headers=_h(BOB)
        )
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(resp.json()["detail"], f"Memory with id {mem_id} not found")
        # The author still gets the shape error for the same body.
        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"vault_id": ALPHA}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertEqual(self._row(mem_id)["vault_id"], ALPHA)


class TestPublishedCheckIsVaultScoped(k1._MemoryScopeBase):
    def _make_personal(self, user_id: int, mem_id: int):
        return self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(user_id)
        )

    def test_identical_page_in_another_vault_does_not_block_rescope(self):
        content = "The kestrel budget review is moved to thursday."
        resp = self._create(BOB, content, "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        # Bob cannot read Beta; a page there with the same text is not his
        # memory's (a vault memory can only be promoted into its own vault).
        _create_page(self._db_path, BETA, content)
        resp = self._make_personal(BOB, mem_id)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "personal")

    def test_identical_page_in_the_memorys_vault_still_blocks_rescope(self):
        content = "The kestrel budget review is moved to friday."
        resp = self._create(BOB, content, "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        _create_page(self._db_path, ALPHA, content)
        resp = self._make_personal(BOB, mem_id)
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "vault")

    def test_identical_page_in_any_vault_blocks_a_global_memory(self):
        content = "The kestrel budget review is cancelled."
        resp = self._create(ADMIN, content, "global")
        mem_id = int(resp.json()["id"])
        # A global memory can be promoted into any vault.
        _create_page(self._db_path, BETA, content)
        resp = self._make_personal(ADMIN, mem_id)
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "global")


class TestPromoteRacesVaultMove(k1._MemoryScopeBase):
    CONTENT = k1.TestPromoteRacesRescopeToPersonal.CONTENT
    _wiki_counts = k1.TestPromoteRacesRescopeToPersonal._wiki_counts

    def _move_after_promote_reads(self, memory_id: int, vault_id, scope: str):
        import app.services.wiki_compiler as compiler_module

        original = compiler_module.extract_entities_from_text
        db_path = self._db_path
        fired = []

        def racing(text):
            if not fired:
                fired.append(True)
                other = sqlite3.connect(db_path)
                try:
                    other.execute(
                        "UPDATE memories SET vault_id = ?, scope = ? WHERE id = ?",
                        (vault_id, scope, memory_id),
                    )
                    other.commit()
                finally:
                    other.close()
            return original(text)

        return patch.object(compiler_module, "extract_entities_from_text", racing), fired

    def _assert_refused(self, vault_id, scope: str):
        resp = self._create(ALICE, self.CONTENT, "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])
        before = self._wiki_counts()
        racer, fired = self._move_after_promote_reads(mem_id, vault_id, scope)
        with racer:
            resp = self.client.post(
                "/api/wiki/promote-memory",
                json={"memory_id": mem_id, "vault_id": ALPHA},
                headers=_h(ALICE),
            )
        self.assertEqual(fired, [True], "the race was not injected")
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(self._wiki_counts(), before)
        self.assertEqual(self._row(mem_id)["vault_id"], vault_id)

    def test_promote_refuses_after_concurrent_move_to_another_vault(self):
        self._assert_refused(BETA, "vault")

    def test_promote_refuses_after_concurrent_rescope_to_global(self):
        self._assert_refused(None, "global")

    def test_curator_writes_nothing_after_a_concurrent_vault_move(self):
        claim = "the nimbus rollout starts in march"
        payload = json.dumps({"claims": [{
            "claim_text": claim,
            "claim_type": "fact",
            "subject": "nimbus rollout",
            "source_quote": claim,
            "chunk_id": "text_0",
            "confidence": 0.9,
        }]})
        keys = (
            "wiki_llm_curator_enabled",
            "wiki_llm_curator_url",
            "wiki_llm_curator_model",
            "wiki_llm_curator_mode",
            "wiki_llm_curator_require_quote_match",
            "wiki_llm_curator_require_chunk_id",
            "wiki_llm_curator_run_on_manual",
        )
        saved = {k: getattr(settings, k) for k in keys}
        self.addCleanup(lambda: [setattr(settings, k, v) for k, v in saved.items()])
        settings.wiki_llm_curator_enabled = True
        settings.wiki_llm_curator_url = "https://curator-invalid.example"
        settings.wiki_llm_curator_model = "stub-model"
        settings.wiki_llm_curator_mode = "active_if_verified"
        settings.wiki_llm_curator_require_quote_match = True
        settings.wiki_llm_curator_require_chunk_id = True
        settings.wiki_llm_curator_run_on_manual = True

        resp = self._create(
            ALICE, "the nimbus rollout starts in march for every office.", "vault", ALPHA
        )
        mem_id = int(resp.json()["id"])
        db_path = self._db_path

        class _MovingCuratorClient:
            def __init__(self, *a, **k):
                pass

            async def propose(self, *_a, **_k):
                c = sqlite3.connect(db_path)
                try:
                    c.execute("UPDATE memories SET vault_id = ? WHERE id = ?", (BETA, mem_id))
                    c.commit()
                finally:
                    c.close()
                return payload

        page = _create_page(self._db_path, ALPHA, "Rollouts")
        with patch("app.services.wiki_compiler.CuratorClient", _MovingCuratorClient):
            resp = self.client.post(
                "/api/wiki/promote-memory",
                json={"memory_id": mem_id, "vault_id": ALPHA, "target_page_id": page.id},
                headers=_h(ALICE),
            )
        self.assertEqual(resp.status_code, 404, resp.text)
        conn = sqlite3.connect(self._db_path)
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM wiki_claims WHERE claim_text = ?", (claim,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 0)


class TestFailedPromoteRollsBack(k1._MemoryScopeBase):
    def test_failed_promote_leaves_no_orphan_claim_and_releases_the_lock(self):
        first = self._create(ALICE, "Justice Sakyi is the AFOMIS Chief.", "vault", ALPHA)
        second = self._create(
            ALICE, "Major Justin Woods is the AFOMIS Director.", "vault", ALPHA
        )
        mem1, mem2 = int(first.json()["id"]), int(second.json()["id"])

        conn = sqlite3.connect(self._db_path, timeout=5)
        conn.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(conn.close)
        store = WikiStore(conn)
        compiler = WikiCompiler(conn, store)
        original_attach = store.attach_source

        def failing_attach(*args, **kwargs):
            if kwargs.get("memory_id") == mem1:
                raise RuntimeError("attach_source failed")
            return original_attach(*args, **kwargs)

        with patch.object(store, "attach_source", side_effect=failing_attach):
            with self.assertRaises(RuntimeError):
                compiler.promote_memory(memory_id=mem1, vault_id=ALPHA, is_admin=True)

            # The failed promote holds no write lock.
            self.assertFalse(conn.in_transaction)
            other = sqlite3.connect(self._db_path, timeout=0.1)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
            finally:
                other.close()

            # The next promote on the same connection (the reindex loop's
            # shape) must not commit memory 1's half-written claim.
            result = compiler.promote_memory(memory_id=mem2, vault_id=ALPHA, is_admin=True)
        self.assertEqual(len(result["claims"]), 1)

        check = sqlite3.connect(self._db_path)
        try:
            orphans = check.execute(
                "SELECT c.claim_text FROM wiki_claims c "
                "WHERE NOT EXISTS (SELECT 1 FROM wiki_claim_sources s WHERE s.claim_id = c.id)"
            ).fetchall()
            sourced = check.execute(
                "SELECT DISTINCT memory_id FROM wiki_claim_sources WHERE memory_id IS NOT NULL"
            ).fetchall()
        finally:
            check.close()
        self.assertEqual(orphans, [])
        self.assertEqual(sourced, [(mem2,)])


_LOOKUPS = {
    "idx_wiki_claim_sources_memory_id": (
        "SELECT 1 FROM wiki_claim_sources WHERE memory_id = ?",
        (1,),
    ),
    "idx_document_actions_file_id": (
        # documents.py uploader lookup.
        "SELECT u.username FROM document_actions da "
        "JOIN users u ON u.id = CAST(da.user_id AS INTEGER) "
        "WHERE da.file_id = ? AND da.action = 'upload' AND da.status = 'success' "
        "ORDER BY da.id ASC LIMIT 1",
        (1,),
    ),
    "idx_memories_created_by": (
        # users.py personal-memory delete on user deletion.
        "DELETE FROM memories WHERE scope = 'personal' AND created_by = ?",
        (1,),
    ),
}


class TestMemoryLookupIndexes(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self._dir, ignore_errors=True))
        self.db_path = str(Path(self._dir) / "app.db")

    def _assert_indexes_used(self):
        conn = sqlite3.connect(self.db_path)
        try:
            for index, (sql, params) in _LOOKUPS.items():
                plan = " ".join(
                    row[-1]
                    for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                )
                self.assertIn(index, plan, f"{index}: {plan}")
        finally:
            conn.close()

    def test_fresh_database_has_and_uses_the_indexes(self):
        self.assertIn("idx_wiki_claim_sources_memory_id ON wiki_claim_sources(memory_id)", SCHEMA)
        self.assertIn("idx_document_actions_file_id ON document_actions(file_id)", SCHEMA)
        run_migrations(self.db_path)
        self._assert_indexes_used()

    def test_existing_database_gains_the_indexes_on_migration(self):
        run_migrations(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            for index in _LOOKUPS:
                conn.execute(f"DROP INDEX {index}")
            conn.commit()
        finally:
            conn.close()
        run_migrations(self.db_path)
        self._assert_indexes_used()
        # Idempotent: a converged boot is a no-op.
        run_migrations(self.db_path)
        self._assert_indexes_used()


if __name__ == "__main__":
    unittest.main()
