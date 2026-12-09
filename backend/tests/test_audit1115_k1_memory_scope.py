"""Issue #1168 (audit 1115, workstream K) — memory scope: personal vs vault.

AC1 ``test_personal_memory_is_used_only_for_author``: a memory created with
personal scope is used only in answers to its author.
AC2 ``test_vault_memory_is_used_for_vault_readers``: a memory created with
vault scope is used in answers to every reader of that vault — including
pre-migration (legacy) vault memories — and stops being used for a reader
whose membership is revoked.

"Answers" are exercised through the real chain, in two hops:

1. ``POST /api/chat`` with the asking user's real JWT and the real policy
   evaluator. The route's vault gate decides whether the user may ask at all
   (403 after a revoked membership), and the kwargs it threads into
   ``RAGEngine.query`` (vault_id, include_global, user_id) are captured by a
   pass-through engine double.
2. Those exact kwargs drive a real ``RAGEngine.query`` whose memory store is
   the real SQLite-backed ``MemoryStore`` (LLM / embedder / vector store are
   stubbed, as in ``test_rag_engine_memory_scope.py``). The memories the
   engine's retrieval step returns are the memories the answer can use.

Two authors (alice, bob), two vaults (Alpha=10, Beta=20), legacy rows written
before the scope migration (the columns are dropped and the migration re-run,
the real upgrade path), and a membership revoked through the real
vault-members route.
"""

import asyncio
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from _db_pool import SimpleConnectionPool  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api.deps import (  # noqa: E402
    get_db,
    get_memory_store,
    get_rag_engine,
    get_vector_store,
)
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.models.database import run_migrations  # noqa: E402
from app.services.auth_service import (  # noqa: E402
    compute_client_fingerprint,
    create_access_token,
    hash_password,
)
from app.services.memory_store import MemoryStore  # noqa: E402
from app.services.rag_engine import RAGEngine  # noqa: E402

ALPHA = 10
BETA = 20

SUPERADMIN, ADMIN, ALICE, BOB, CAROL, DAVE = 1, 2, 3, 4, 5, 6
_USERS = {
    SUPERADMIN: ("root", "superadmin"),
    ADMIN: ("admin1", "admin"),
    ALICE: ("alice", "member"),
    BOB: ("bob", "member"),
    CAROL: ("carol", "member"),
    DAVE: ("dave", "member"),
}
# (vault, user, permission): alice writes both vaults, bob writes Alpha only,
# carol reads Alpha only, dave reads Beta only.
_MEMBERSHIPS = [
    (ALPHA, ALICE, "write"),
    (BETA, ALICE, "write"),
    (ALPHA, BOB, "write"),
    (ALPHA, CAROL, "read"),
    (BETA, DAVE, "read"),
]

# Legacy rows written before migrate_add_memory_scope (no scope, no author).
LEGACY_ALPHA = 9001
LEGACY_GLOBAL = 9002
LEGACY_BETA = 9003


def _token(user_id: int) -> str:
    username, role = _USERS[user_id]
    return create_access_token(
        user_id, username, role, client_fingerprint=compute_client_fingerprint("")
    )


def _h(user_id: int) -> dict:
    return {"Authorization": f"Bearer {_token(user_id)}"}


def _make_engine(real_store: MemoryStore, recorded: list) -> RAGEngine:
    """RAGEngine with the heavy deps stubbed and the REAL memory store.

    Same construction as ``test_rag_engine_memory_scope._make_engine``; the
    store double forwards ``search_memories`` to the real store and records
    what it returned, so the assertion is on the engine's own retrieval.
    """
    with (
        patch("app.services.rag_engine.EmbeddingService"),
        patch("app.services.rag_engine.VectorStore"),
        patch("app.services.rag_engine.MemoryStore"),
        patch("app.services.rag_engine.LLMClient"),
    ):
        eng = RAGEngine()

    vec = [0.1] * 8

    async def _embed(text):
        return vec

    eng.embedding_service.embed_passage = _embed
    eng.embedding_service.embed_single = _embed

    def _search(*args, **kwargs):
        records = real_store.search_memories(*args, **kwargs)
        recorded.append({"kwargs": dict(kwargs), "records": records})
        return records

    store = MagicMock()
    store.embedding_service = None
    store.detect_memory_intent = MagicMock(return_value=None)
    store.search_memories = MagicMock(side_effect=_search)
    eng.memory_store = store
    return eng


class _MemoryScopeBase(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.client.headers["user-agent"] = ""
        self._temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._temp_dir, ignore_errors=True)
        saved = (
            settings.jwt_secret_key,
            settings.users_enabled,
            settings.data_dir,
            settings.ollama_chat_url,
            settings.chat_model,
        )

        def _restore_settings():
            (
                settings.jwt_secret_key,
                settings.users_enabled,
                settings.data_dir,
                settings.ollama_chat_url,
                settings.chat_model,
            ) = saved

        # Registered before any mutation so a setUp failure (e.g. in
        # _build_upgraded_legacy_db) still restores the shared settings —
        # tearDown does not run when setUp raises, cleanups do.
        self.addCleanup(_restore_settings)
        settings.data_dir = Path(self._temp_dir)
        settings.jwt_secret_key = "test-secret-key-for-testing-at-least-32-chars-long"
        settings.users_enabled = True
        # The /api/chat probes need a configured chat pair (issue #570); the
        # engine is replaced, so nothing is ever sent to it.
        settings.ollama_chat_url = "http://localhost:11434"
        settings.chat_model = "test-model"

        from app.models.database import _pool_cache, _pool_cache_lock

        with _pool_cache_lock:
            for _path, pool in list(_pool_cache.items()):
                pool.close_all()
            _pool_cache.clear()

        self._db_path = str(Path(self._temp_dir) / "app.db")
        self._build_upgraded_legacy_db()

        self.pool = SimpleConnectionPool(self._db_path)
        self.store = MemoryStore(self.pool)

        def override_get_db():
            conn = self.pool.get_connection()
            try:
                yield conn
            finally:
                self.pool.release_connection(conn)

        vector_store = MagicMock()
        vector_store.delete_by_vault = MagicMock(return_value=0)
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_memory_store] = lambda: self.store
        app.dependency_overrides[get_vector_store] = lambda: vector_store

    def tearDown(self):
        from app.models.database import _pool_cache, _pool_cache_lock

        for dep in (get_db, get_memory_store, get_vector_store, get_rag_engine):
            app.dependency_overrides.pop(dep, None)
        with _pool_cache_lock:
            for _path, pool in list(_pool_cache.items()):
                pool.close_all()
            _pool_cache.clear()
        self.pool.close_all()

    # -- fixtures ---------------------------------------------------------

    def _build_upgraded_legacy_db(self):
        """Seed users/vaults/members, write legacy memories, then upgrade.

        The database is first brought to the current schema, then the #1168
        columns are dropped so the memories table has its pre-migration
        shape; legacy rows are written in that shape (memories_fts stays in
        sync through its triggers) and ``run_migrations`` is run again — the
        same boot-time upgrade an existing deployment performs.
        """
        run_migrations(self._db_path)
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("DELETE FROM vault_members")
            conn.execute("DELETE FROM users WHERE id != 0")
            pw = hash_password("testpass")
            for uid, (uname, role) in _USERS.items():
                conn.execute(
                    "INSERT INTO users (id, username, hashed_password, full_name, role, is_active) "
                    "VALUES (?, ?, ?, ?, ?, 1)",
                    (uid, uname, pw, uname.title(), role),
                )
            conn.execute(
                "INSERT INTO vaults (id, name, description) VALUES (?, 'Alpha', '')",
                (ALPHA,),
            )
            conn.execute(
                "INSERT INTO vaults (id, name, description) VALUES (?, 'Beta', '')",
                (BETA,),
            )
            for vault_id, user_id, permission in _MEMBERSHIPS:
                conn.execute(
                    "INSERT INTO vault_members (vault_id, user_id, permission, granted_by) "
                    "VALUES (?, ?, ?, ?)",
                    (vault_id, user_id, permission, SUPERADMIN),
                )
            # A pre-#1168 database has no index on the dropped column either.
            conn.execute("DROP INDEX IF EXISTS idx_memories_created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN scope")
            for mem_id, vault_id, content in (
                (LEGACY_ALPHA, ALPHA, "legacy quasar alpha note"),
                (LEGACY_GLOBAL, None, "legacy quasar global note"),
                (LEGACY_BETA, BETA, "legacy quasar beta note"),
            ):
                conn.execute(
                    "INSERT INTO memories (id, content, vault_id) VALUES (?, ?, ?)",
                    (mem_id, content, vault_id),
                )
            conn.commit()
        finally:
            conn.close()
        run_migrations(self._db_path)

    def _row(self, memory_id: int) -> dict:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id, content, vault_id, scope, created_by FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _create(self, user_id: int, content: str, scope: str, vault_id=None):
        body = {"content": content, "scope": scope}
        if vault_id is not None:
            body["vault_id"] = vault_id
        return self.client.post("/api/memories", json=body, headers=_h(user_id))

    def _answer_memories(self, user_id: int, vault_id, question: str):
        """Memories an answer to ``question`` by ``user_id`` can use.

        Returns None when the chat route refuses the question (403), else
        the set of memory contents the real engine retrieval returned for
        the kwargs the real route threaded.
        """
        captured = {}

        async def _capture_query(*args, **kwargs):
            captured.update(kwargs)
            yield {"type": "content", "content": "ok"}

        route_engine = MagicMock()
        route_engine.query = _capture_query
        app.dependency_overrides[get_rag_engine] = lambda: route_engine
        try:
            body = {"message": question, "stream": False}
            if vault_id is not None:
                body["vault_id"] = vault_id
            resp = self.client.post("/api/chat", json=body, headers=_h(user_id))
        finally:
            app.dependency_overrides.pop(get_rag_engine, None)
        if resp.status_code == 403:
            return None
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(captured.get("user_id"), user_id, captured)

        recorded: list = []
        engine = _make_engine(self.store, recorded)

        async def _drain():
            try:
                async for _chunk in engine.query(
                    question,
                    [],
                    stream=False,
                    vault_id=captured.get("vault_id"),
                    require_vault=captured.get("require_vault", False),
                    user_id=captured.get("user_id"),
                    include_global=captured.get("include_global", False),
                    can_write_memory=False,
                ):
                    pass
            except Exception:  # noqa: BLE001 — stubbed LLM cannot finish
                pass

        asyncio.run(_drain())
        self.assertEqual(len(recorded), 1, "engine memory retrieval did not run")
        self.assertEqual(recorded[0]["kwargs"].get("user_id"), user_id)
        return {r.content for r in recorded[0]["records"]}

    def _search_contents(self, user_id: int, vault_id: int, query: str):
        resp = self.client.get(
            f"/api/memories/search?query={query}&vault_id={vault_id}",
            headers=_h(user_id),
        )
        if resp.status_code == 403:
            return None
        self.assertEqual(resp.status_code, 200, resp.text)
        return {r["content"] for r in resp.json()["results"]}

    def _list_contents(self, user_id: int, vault_id=None):
        url = "/api/memories" + (f"?vault_id={vault_id}" if vault_id is not None else "")
        resp = self.client.get(url, headers=_h(user_id))
        if resp.status_code == 403:
            return None
        self.assertEqual(resp.status_code, 200, resp.text)
        return {m["content"] for m in resp.json()["memories"]}


class TestPersonalScope(_MemoryScopeBase):
    def test_personal_memory_is_used_only_for_author(self):
        alice_alpha = "zephyr personal alice alpha note"
        alice_any = "zephyr personal alice anywhere note"
        bob_alpha = "zephyr personal bob alpha note"

        resp = self._create(ALICE, alice_alpha, "personal", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["scope"], "personal")
        self.assertEqual(resp.json()["vault_id"], ALPHA)
        alice_alpha_id = int(resp.json()["id"])
        self.assertEqual(
            self._row(alice_alpha_id),
            {
                "id": alice_alpha_id,
                "content": alice_alpha,
                "vault_id": ALPHA,
                "scope": "personal",
                "created_by": ALICE,
            },
        )
        resp = self._create(ALICE, alice_any, "personal")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNone(resp.json()["vault_id"])
        resp = self._create(BOB, bob_alpha, "personal", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        bob_alpha_id = int(resp.json()["id"])

        personal = {alice_alpha, alice_any, bob_alpha}
        question = "what about zephyr"

        # Answers: each author gets only their own personal memories.
        self.assertEqual(
            self._answer_memories(ALICE, ALPHA, question) & personal,
            {alice_alpha, alice_any},
        )
        self.assertEqual(
            self._answer_memories(BOB, ALPHA, question) & personal, {bob_alpha}
        )
        # Another reader of the same vault, and an admin (who also sees
        # global memories), get none of them.
        self.assertEqual(self._answer_memories(CAROL, ALPHA, question) & personal, set())
        self.assertEqual(self._answer_memories(ADMIN, ALPHA, question) & personal, set())
        self.assertEqual(self._answer_memories(ADMIN, None, question) & personal, set())
        # A personal memory carrying a vault is used in that vault's answers;
        # one without a vault follows its author everywhere.
        self.assertEqual(
            self._answer_memories(ALICE, BETA, question) & personal, {alice_any}
        )

        # The management surfaces agree with retrieval.
        self.assertEqual(
            self._search_contents(ALICE, ALPHA, "zephyr") & personal,
            {alice_alpha, alice_any},
        )
        self.assertEqual(self._search_contents(BOB, ALPHA, "zephyr") & personal, {bob_alpha})
        self.assertEqual(self._search_contents(CAROL, ALPHA, "zephyr") & personal, set())
        self.assertEqual(self._list_contents(ALICE, ALPHA) & personal, {alice_alpha, alice_any})
        self.assertEqual(self._list_contents(CAROL, ALPHA) & personal, set())
        self.assertEqual(self._list_contents(ADMIN, ALPHA) & personal, set())
        self.assertEqual(self._list_contents(SUPERADMIN) & personal, set())

        # Denied actions: nobody but the author can edit or delete it, and the
        # refusal does not reveal that the row exists.
        for intruder in (BOB, ADMIN, SUPERADMIN):
            resp = self.client.put(
                f"/api/memories/{alice_alpha_id}",
                json={"content": "tampered"},
                headers=_h(intruder),
            )
            self.assertEqual(resp.status_code, 404, resp.text)
            resp = self.client.delete(f"/api/memories/{alice_alpha_id}", headers=_h(intruder))
            self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(self._row(alice_alpha_id)["content"], alice_alpha)
        # Permitted: the author edits and deletes their own.
        resp = self.client.put(
            f"/api/memories/{bob_alpha_id}",
            json={"content": "zephyr personal bob edited note"},
            headers=_h(BOB),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["scope"], "personal")
        resp = self.client.delete(f"/api/memories/{bob_alpha_id}", headers=_h(BOB))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNone(self._row(bob_alpha_id))

    def test_personal_memory_cannot_be_promoted_into_vault_wiki(self):
        """A vault writer must not publish another user's personal memory into
        the shared vault wiki (system jobs pass is_admin=True; still refused)."""
        from app.services.wiki_compiler import WikiCompiler
        from app.services.wiki_store import WikiStore

        resp = self._create(ALICE, "zephyr personal promotion probe", "personal", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        memory_id = int(resp.json()["id"])
        conn = sqlite3.connect(self._db_path)
        try:
            compiler = WikiCompiler(conn, WikiStore(conn))
            with self.assertRaises(ValueError):
                compiler.promote_memory(memory_id=memory_id, vault_id=ALPHA, is_admin=True)
            pages = conn.execute(
                "SELECT COUNT(*) FROM wiki_pages WHERE vault_id = ?", (ALPHA,)
            ).fetchone()[0]
            self.assertEqual(pages, 0)
        finally:
            conn.close()

    def test_scope_is_validated_on_create_and_update(self):
        # Vault scope needs a vault the caller can WRITE to.
        resp = self._create(CAROL, "reader vault write", "vault", ALPHA)
        self.assertEqual(resp.status_code, 403, resp.text)
        resp = self._create(BOB, "foreign vault write", "vault", BETA)
        self.assertEqual(resp.status_code, 403, resp.text)
        resp = self._create(ALICE, "vault without vault", "vault")
        self.assertEqual(resp.status_code, 422, resp.text)
        # Global scope: admin only, and never with a vault.
        resp = self._create(ALICE, "member global", "global")
        self.assertEqual(resp.status_code, 403, resp.text)
        resp = self._create(ADMIN, "global with vault", "global", ALPHA)
        self.assertEqual(resp.status_code, 422, resp.text)
        # Personal scope: the vault it carries must be readable by the author.
        resp = self._create(DAVE, "personal in unreadable vault", "personal", ALPHA)
        self.assertEqual(resp.status_code, 403, resp.text)
        resp = self._create(CAROL, "reader personal note", "personal", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = self.client.post(
            "/api/memories",
            json={"content": "bad scope", "scope": "team", "vault_id": ALPHA},
            headers=_h(ALICE),
        )
        self.assertEqual(resp.status_code, 422, resp.text)

        # Personal without an author: a principal with no user id.
        from app.api.deps import get_current_active_user

        app.dependency_overrides[get_current_active_user] = lambda: {
            "id": None,
            "username": "anon",
            "role": "superadmin",
            "is_active": True,
        }
        try:
            resp = self.client.post(
                "/api/memories",
                json={"content": "authorless personal", "scope": "personal"},
            )
        finally:
            app.dependency_overrides.pop(get_current_active_user, None)
        self.assertEqual(resp.status_code, 422, resp.text)

        conn = sqlite3.connect(self._db_path)
        try:
            stored = {
                r[0]
                for r in conn.execute("SELECT content FROM memories").fetchall()
            }
        finally:
            conn.close()
        self.assertEqual(
            stored - {
                "legacy quasar alpha note",
                "legacy quasar global note",
                "legacy quasar beta note",
            },
            {"reader personal note"},
            "a refused create persisted a row",
        )

        # Update: scope changes are validated like create.
        resp = self._create(ALICE, "zephyr vault to personal", "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])
        self.assertEqual(self._row(mem_id)["created_by"], ALICE)
        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"vault_id": BETA}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        resp = self.client.put(
            f"/api/memories/{mem_id}",
            json={"scope": "vault", "vault_id": None},
            headers=_h(ALICE),
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        # Taking a vault memory away from the vault's readers is a removal:
        # a non-author writer is denied (DELETE needs vault admin too).
        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(BOB)
        )
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "vault")
        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["scope"], "personal")
        self.assertEqual(
            self._row(mem_id),
            {
                "id": mem_id,
                "content": "zephyr vault to personal",
                "vault_id": ALPHA,
                "scope": "personal",
                "created_by": ALICE,
            },
        )
        # Now alice's personal memory: bob (a writer of the vault) can no
        # longer touch it, and it left the vault's readers' answers.
        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "vault"}, headers=_h(BOB)
        )
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertNotIn(
            "zephyr vault to personal",
            self._answer_memories(CAROL, ALPHA, "what about zephyr"),
        )


class TestVaultScope(_MemoryScopeBase):
    def test_vault_memory_is_used_for_vault_readers(self):
        # Pre-migration rows were upgraded: with a vault -> vault scope,
        # without -> still global; no author could be inferred.
        self.assertEqual(
            self._row(LEGACY_ALPHA),
            {
                "id": LEGACY_ALPHA,
                "content": "legacy quasar alpha note",
                "vault_id": ALPHA,
                "scope": "vault",
                "created_by": None,
            },
        )
        self.assertEqual(self._row(LEGACY_GLOBAL)["scope"], "global")
        self.assertEqual(self._row(LEGACY_BETA)["scope"], "vault")

        alpha_note = "quasar vault alpha note"
        beta_note = "quasar vault beta note"
        resp = self._create(ALICE, alpha_note, "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["scope"], "vault")
        alpha_id = int(resp.json()["id"])
        self.assertEqual(self._row(alpha_id)["created_by"], ALICE)
        resp = self._create(ALICE, beta_note, "vault", BETA)
        self.assertEqual(resp.status_code, 200, resp.text)
        # A second author writing into a vault they cannot write to is denied.
        resp = self._create(BOB, "quasar bob beta note", "vault", BETA)
        self.assertEqual(resp.status_code, 403, resp.text)

        question = "what about quasar"
        alpha_set = {alpha_note, "legacy quasar alpha note"}
        beta_set = {beta_note, "legacy quasar beta note"}

        # Every reader of Alpha — the author, another writer, a read-only
        # member — gets Alpha's vault memories (new and migrated), and only
        # Alpha's.
        for reader in (ALICE, BOB, CAROL):
            self.assertEqual(
                self._answer_memories(reader, ALPHA, question),
                alpha_set,
                f"user {reader}",
            )
            self.assertEqual(self._search_contents(reader, ALPHA, "quasar"), alpha_set)
        # Readers of Beta get Beta's, never Alpha's.
        for reader in (ALICE, DAVE):
            self.assertEqual(
                self._answer_memories(reader, BETA, question), beta_set, f"user {reader}"
            )
        # A non-reader of Alpha cannot ask Alpha at all.
        self.assertIsNone(self._answer_memories(DAVE, ALPHA, question))
        self.assertIsNone(self._search_contents(DAVE, ALPHA, "quasar"))
        # Admins additionally get global memories (unchanged #404 rule).
        self.assertEqual(
            self._answer_memories(ADMIN, ALPHA, question),
            alpha_set | {"legacy quasar global note"},
        )

        # Revoke carol's Alpha membership through the real route.
        resp = self.client.delete(
            f"/api/vaults/{ALPHA}/members/{CAROL}", headers=_h(SUPERADMIN)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNone(self._answer_memories(CAROL, ALPHA, question))
        self.assertIsNone(self._search_contents(CAROL, ALPHA, "quasar"))
        self.assertIsNone(self._list_contents(CAROL, ALPHA))
        # Remaining readers are unaffected.
        self.assertEqual(self._answer_memories(BOB, ALPHA, question), alpha_set)

    def test_remember_directive_records_its_author_on_a_vault_memory(self):
        """The chat "remember ..." directive writes a VAULT memory (shared with
        the vault's readers) and records the asking user as its author."""
        content = "the quasar badge code is 4471"
        engine = _make_engine(self.store, [])
        engine.memory_store.detect_memory_intent = MagicMock(return_value=content)
        engine.memory_store.find_memory_by_content = self.store.find_memory_by_content
        engine.memory_store.add_memory = self.store.add_memory

        async def _drain():
            async for _chunk in engine.query(
                f"remember that {content}",
                [],
                stream=False,
                vault_id=ALPHA,
                require_vault=True,
                user_id=BOB,
                can_write_memory=True,
            ):
                pass

        asyncio.run(_drain())
        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT vault_id, scope, created_by FROM memories WHERE content = ?",
                (content,),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [(ALPHA, "vault", BOB)])
        self.assertIn(content, self._answer_memories(CAROL, ALPHA, "what about quasar"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class TestScopeMigrationOnUnindexedLegacyRows(unittest.TestCase):
    """The scope backfill must not depend on the FTS index holding the legacy
    rows: it only writes ``scope``, so it must not fire the FTS update trigger
    (whose FTS5 'delete' errors on rows the index never held and would abort
    boot), and it must leave that trigger exactly as it was."""

    def test_backfill_survives_unindexed_rows_and_keeps_fts_trigger(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        db_path = str(Path(tmp) / "app.db")
        run_migrations(db_path)

        conn = sqlite3.connect(db_path)
        try:
            trigger_before = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='memories_fts_update'"
            ).fetchone()[0]
            # A pre-#1168 database has no index on the dropped column either.
            conn.execute("DROP INDEX IF EXISTS idx_memories_created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN scope")
            # Rows the FTS index never held (written while the triggers were
            # absent, as on databases that predate them).
            conn.execute("DROP TRIGGER memories_fts_insert")
            conn.execute(
                "INSERT INTO memories (id, content, vault_id) "
                "VALUES (1, 'unindexed vault row', 10), (2, 'unindexed global row', NULL)"
            )
            conn.execute(
                "INSERT INTO memories_fts(memories_fts) VALUES('delete-all')"
            )
            conn.commit()
        finally:
            conn.close()

        run_migrations(db_path)

        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT id, scope, created_by FROM memories ORDER BY id"
            ).fetchall()
            self.assertEqual(rows, [(1, "vault", None), (2, "global", None)])
            trigger_after = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='memories_fts_update'"
            ).fetchone()
            self.assertIsNotNone(trigger_after, "FTS update trigger was lost")
            self.assertEqual(trigger_after[0], trigger_before)
            journal = conn.execute(
                "SELECT detail FROM migration_journal "
                "WHERE migration_name = 'migrate_add_memory_scope'"
            ).fetchall()
            self.assertIn(("legacy memory rows scoped: 2",), journal)
        finally:
            conn.close()

    def test_failed_backfill_is_journalled_reraised_and_keeps_fts_trigger(self):
        """A backfill failure inside the BEGIN IMMEDIATE transaction rolls back
        (the suspended FTS update trigger is restored with it), journals a
        ``failed`` outcome and re-raises so boot reports it; the next run
        converges."""
        from app.models.database import migrate_add_memory_scope

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        db_path = str(Path(tmp) / "app.db")
        run_migrations(db_path)

        conn = sqlite3.connect(db_path)
        try:
            trigger_before = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='memories_fts_update'"
            ).fetchone()[0]
            # A pre-#1168 database has no index on the dropped column either.
            conn.execute("DROP INDEX IF EXISTS idx_memories_created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN created_by")
            conn.execute("ALTER TABLE memories DROP COLUMN scope")
            conn.execute(
                "INSERT INTO memories (id, content, vault_id) "
                "VALUES (1, 'failing vault row', 10), (2, 'failing global row', NULL)"
            )
            conn.execute(
                "CREATE TRIGGER fail_scope_backfill BEFORE UPDATE OF scope ON memories "
                "BEGIN SELECT RAISE(ABORT, 'injected backfill failure'); END"
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(sqlite3.Error):
            migrate_add_memory_scope(db_path)

        conn = sqlite3.connect(db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT id, scope FROM memories ORDER BY id").fetchall(),
                [(1, None), (2, None)],
            )
            trigger_after = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='memories_fts_update'"
            ).fetchone()
            self.assertIsNotNone(trigger_after, "FTS update trigger was lost")
            self.assertEqual(trigger_after[0], trigger_before)
            journal = conn.execute(
                "SELECT phase, outcome, detail FROM migration_journal "
                "WHERE migration_name = 'migrate_add_memory_scope'"
            ).fetchall()
            self.assertEqual(len(journal), 1, journal)
            self.assertEqual(journal[0][:2], ("failed", "error"))
            self.assertIn("injected backfill failure", journal[0][2])
            conn.execute("DROP TRIGGER fail_scope_backfill")
            conn.commit()
        finally:
            conn.close()

        migrate_add_memory_scope(db_path)
        conn = sqlite3.connect(db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT id, scope FROM memories ORDER BY id").fetchall(),
                [(1, "vault"), (2, "global")],
            )
        finally:
            conn.close()


class TestScopeMutationRaces(_MemoryScopeBase):
    """Edit/delete authorization must hold against the row as it is under
    the write lock, not as it was read before the lock: a concurrent
    re-scope to personal must not let a vault writer/admin overwrite or
    delete the author's now-personal memory."""

    def _rescope_to_personal_before_lock(self, memory_id: int):
        import contextlib

        import app.api.routes.memories as mroutes

        original = mroutes._atomic_memory_write
        db_path = self._db_path

        @contextlib.asynccontextmanager
        async def racing(conn):
            # The author's concurrent re-scope commits between this request's
            # authorization read and its write lock.
            other = sqlite3.connect(db_path)
            try:
                other.execute(
                    "UPDATE memories SET scope = 'personal' WHERE id = ?", (memory_id,)
                )
                other.commit()
            finally:
                other.close()
            async with original(conn):
                yield

        return patch.object(mroutes, "_atomic_memory_write", racing)

    def test_update_rechecks_authorization_under_the_lock(self):
        resp = self._create(ALICE, "race original alice note", "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])
        with self._rescope_to_personal_before_lock(mem_id):
            resp = self.client.put(
                f"/api/memories/{mem_id}",
                json={"content": "bob overwrote it"},
                headers=_h(BOB),
            )
        # Same answer a fresh request against the personal row gets.
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(
            self._row(mem_id),
            {
                "id": mem_id,
                "content": "race original alice note",
                "vault_id": ALPHA,
                "scope": "personal",
                "created_by": ALICE,
            },
        )

    def test_delete_rechecks_authorization_under_the_lock(self):
        resp = self._create(ALICE, "race delete alice note", "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])
        with self._rescope_to_personal_before_lock(mem_id):
            resp = self.client.delete(f"/api/memories/{mem_id}", headers=_h(SUPERADMIN))
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "personal")
        self.assertEqual(self._row(mem_id)["content"], "race delete alice note")

    def test_update_by_the_author_still_succeeds_after_a_concurrent_rescope(self):
        resp = self._create(ALICE, "race author note", "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        with self._rescope_to_personal_before_lock(mem_id):
            resp = self.client.put(
                f"/api/memories/{mem_id}",
                json={"content": "race author note edited"},
                headers=_h(ALICE),
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["scope"], "personal")
        self.assertEqual(self._row(mem_id)["content"], "race author note edited")


class TestRescopeToPersonalRules(_MemoryScopeBase):
    """Only the author may make a memory personal (vault admins and app
    admins included are refused, and an authorless legacy row cannot become
    personal), and a memory published into any vault wiki cannot become
    personal until it is removed from the wiki."""

    def _claims_from(self, memory_id: int):
        conn = sqlite3.connect(self._db_path)
        try:
            return conn.execute(
                "SELECT c.id, c.vault_id, c.status FROM wiki_claims c "
                "JOIN wiki_claim_sources s ON s.claim_id = c.id "
                "WHERE s.memory_id = ? ORDER BY c.id",
                (memory_id,),
            ).fetchall()
        finally:
            conn.close()

    def test_only_the_author_can_make_a_memory_personal(self):
        resp = self._create(ALICE, "alice authored vault fact", "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        for non_author in (SUPERADMIN, ADMIN, BOB):
            resp = self.client.put(
                f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(non_author)
            )
            self.assertEqual(resp.status_code, 403, f"user {non_author}: {resp.text}")
        self.assertEqual(
            self._row(mem_id),
            {
                "id": mem_id,
                "content": "alice authored vault fact",
                "vault_id": ALPHA,
                "scope": "vault",
                "created_by": ALICE,
            },
        )
        # Legacy rows carry no author: nobody can make them personal.
        for caller in (SUPERADMIN, ADMIN):
            for legacy in (LEGACY_ALPHA, LEGACY_GLOBAL):
                resp = self.client.put(
                    f"/api/memories/{legacy}", json={"scope": "personal"}, headers=_h(caller)
                )
                self.assertEqual(resp.status_code, 403, resp.text)
                self.assertIn("author", resp.json()["detail"])
        self.assertEqual(self._row(LEGACY_ALPHA)["scope"], "vault")
        self.assertIsNone(self._row(LEGACY_ALPHA)["created_by"])
        self.assertEqual(self._row(LEGACY_GLOBAL)["scope"], "global")
        # Admins keep their vault-policy powers: the superadmin can still
        # delete alice's vault memory.
        resp = self.client.delete(f"/api/memories/{mem_id}", headers=_h(SUPERADMIN))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNone(self._row(mem_id))
        # The author can.
        resp = self._create(ALICE, "alice second vault fact", "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._row(mem_id)["created_by"], ALICE)

    def test_global_memory_in_a_wiki_cannot_become_personal(self):
        content = "Justice Sakyi is the AFOMIS Chief."
        resp = self._create(ADMIN, content, "global")
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])
        resp = self.client.post(
            "/api/wiki/promote-memory",
            json={"memory_id": mem_id, "vault_id": ALPHA, "status": "verified"},
            headers=_h(ADMIN),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        claims = self._claims_from(mem_id)
        self.assertTrue(claims)

        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(ADMIN)
        )
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn("wiki", resp.json()["detail"])
        self.assertEqual(self._row(mem_id)["scope"], "global")
        self.assertEqual(self._claims_from(mem_id), claims)

    def test_vault_memory_in_a_wiki_cannot_become_personal_until_removed(self):
        content = "Justice Sakyi is the AFOMIS Chief. Secret plan zebra."
        resp = self._create(ALICE, content, "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        resp = self.client.post(
            "/api/wiki/promote-memory",
            json={"memory_id": mem_id, "vault_id": ALPHA},
            headers=_h(ALICE),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        page_id = resp.json()["page"]["id"]
        claims = self._claims_from(mem_id)
        self.assertTrue(claims)

        def rescope():
            return self.client.put(
                f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(ALICE)
            )

        resp = rescope()
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "vault")
        self.assertEqual(self._claims_from(mem_id), claims)

        # Removing the claims is not enough while the page holding the
        # memory's text remains readable by the vault.
        for claim_id, _vault, _status in claims:
            resp = self.client.delete(f"/api/wiki/claims/{claim_id}", headers=_h(ALICE))
            self.assertEqual(resp.status_code, 204, resp.text)
        resp = rescope()
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "vault")
        resp = self.client.get(f"/api/wiki/pages/{page_id}?vault_id={ALPHA}", headers=_h(CAROL))
        self.assertEqual(resp.status_code, 200, resp.text)

        resp = self.client.delete(
            f"/api/wiki/pages/{page_id}?vault_id={ALPHA}", headers=_h(SUPERADMIN)
        )
        self.assertEqual(resp.status_code, 204, resp.text)
        resp = rescope()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "personal")
        # And a personal memory still cannot be promoted back.
        resp = self.client.post(
            "/api/wiki/promote-memory",
            json={"memory_id": mem_id, "vault_id": ALPHA},
            headers=_h(ALICE),
        )
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(self._claims_from(mem_id), [])


    def test_page_created_record_alone_blocks_rescope_after_page_edit(self):
        """A promoted page whose body was later edited (and whose claims were
        removed) is still traced to the memory by its page_created record."""
        content = "The orchid team ships on fridays only."
        resp = self._create(ALICE, content, "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        resp = self.client.post(
            "/api/wiki/promote-memory",
            json={"memory_id": mem_id, "vault_id": ALPHA},
            headers=_h(ALICE),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        page_id = resp.json()["page"]["id"]
        for claim_id, _vault, _status in self._claims_from(mem_id):
            resp = self.client.delete(f"/api/wiki/claims/{claim_id}", headers=_h(ALICE))
            self.assertEqual(resp.status_code, 204, resp.text)
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "UPDATE wiki_pages SET markdown = ? WHERE id = ?",
                ("Edited by a curator after promotion.", page_id),
            )
            conn.commit()
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM wiki_claim_sources WHERE memory_id = ?", (mem_id,)
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "vault")

    def test_page_matching_memory_text_alone_blocks_rescope(self):
        """A legacy page (no claims, no page_created record) in the memory's
        own vault whose body is exactly the memory's text blocks the
        re-scope."""
        content = "The heron project budget is frozen until audit."
        resp = self._create(ALICE, content, "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        conn = sqlite3.connect(self._db_path)
        try:
            from app.services.wiki_store import WikiStore

            WikiStore(conn).create_page(
                vault_id=ALPHA, title="Heron", page_type="entity", markdown=content
            )
        finally:
            conn.close()

        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "vault")


class TestUserDeletionRemovesPersonalMemories(_MemoryScopeBase):
    """Deleting a user deletes that user's personal memories in the same
    transaction (FTS kept consistent by the triggers); their vault and global
    memories, and everyone else's personal memories, are untouched."""

    def _seed(self):
        ids = {}
        for key, user, content, scope, vault in (
            ("alice_p_alpha", ALICE, "nebula alice personal alpha", "personal", ALPHA),
            ("alice_p_any", ALICE, "nebula alice personal anywhere", "personal", None),
            ("alice_vault", ALICE, "nebula alice vault fact", "vault", ALPHA),
            ("bob_p", BOB, "nebula bob personal", "personal", ALPHA),
            ("admin_global", ADMIN, "nebula admin global", "global", None),
        ):
            resp = self._create(user, content, scope, vault)
            self.assertEqual(resp.status_code, 200, resp.text)
            ids[key] = int(resp.json()["id"])
        return ids

    def _fts_ids(self, term: str):
        conn = sqlite3.connect(self._db_path)
        try:
            return {
                r[0]
                for r in conn.execute(
                    "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", (term,)
                ).fetchall()
            }
        finally:
            conn.close()

    def test_deleting_a_user_deletes_only_their_personal_memories(self):
        ids = self._seed()
        resp = self.client.delete(f"/api/users/{ALICE}", headers=_h(SUPERADMIN))
        self.assertEqual(resp.status_code, 200, resp.text)

        self.assertIsNone(self._row(ids["alice_p_alpha"]))
        self.assertIsNone(self._row(ids["alice_p_any"]))
        # Her vault memory stays a vault memory, authorship kept as recorded.
        self.assertEqual(
            self._row(ids["alice_vault"]),
            {
                "id": ids["alice_vault"],
                "content": "nebula alice vault fact",
                "vault_id": ALPHA,
                "scope": "vault",
                "created_by": ALICE,
            },
        )
        self.assertEqual(self._row(ids["bob_p"])["scope"], "personal")
        self.assertEqual(self._row(ids["admin_global"])["scope"], "global")
        self.assertEqual(self._row(LEGACY_ALPHA)["content"], "legacy quasar alpha note")
        # FTS follows the rows.
        self.assertEqual(
            self._fts_ids("nebula"),
            {ids["alice_vault"], ids["bob_p"], ids["admin_global"]},
        )
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('integrity-check')")
        finally:
            conn.close()

    def test_refused_user_deletion_keeps_their_personal_memories(self):
        import app.api.routes.users as users_routes

        ids = self._seed()
        # The in-transaction recheck refuses after the fast-path passed: the
        # personal-memory delete must roll back with the user delete.
        with patch.object(
            users_routes, "_vaults_orphaned_by_user_delete", side_effect=[[], [ALPHA]]
        ):
            resp = self.client.delete(f"/api/users/{ALICE}", headers=_h(SUPERADMIN))
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(self._row(ids["alice_p_alpha"])["scope"], "personal")
        self.assertEqual(self._row(ids["alice_p_any"])["scope"], "personal")
        self.assertIn(ids["alice_p_any"], self._fts_ids("nebula"))

    def test_last_superadmin_refusal_after_memory_delete_keeps_personal_memories(self):
        """The last-superadmin guard refuses AFTER the personal-memory DELETE
        has run in the same transaction: the rollback must restore them."""
        ids = self._seed()
        # Alice becomes an inactive superadmin: the fast-path checks pass, and
        # inside the transaction the guard counts one active superadmin (the
        # caller), so the guarded DELETE matches no row and the route refuses.
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "UPDATE users SET role = 'superadmin', is_active = 0 WHERE id = ?",
                (ALICE,),
            )
            conn.commit()
        finally:
            conn.close()

        resp = self.client.delete(f"/api/users/{ALICE}", headers=_h(SUPERADMIN))
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn("last superadmin", resp.json()["detail"])
        self.assertEqual(self._row(ids["alice_p_alpha"])["scope"], "personal")
        self.assertEqual(self._row(ids["alice_p_any"])["scope"], "personal")
        self.assertIn(ids["alice_p_alpha"], self._fts_ids("nebula"))
        self.assertIn(ids["alice_p_any"], self._fts_ids("nebula"))
        conn = sqlite3.connect(self._db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM users WHERE id = ?", (ALICE,)).fetchone()[0],
                1,
            )
        finally:
            conn.close()


class TestAdminSeesOwnPersonalMemories(_MemoryScopeBase):
    """An admin's or superadmin's own personal memories are listed and
    searchable for them (vault view and all-vault view), while staying
    hidden from the other admin."""

    def test_admin_and_superadmin_see_their_own_personal_memories(self):
        admin_alpha = "orchid admin personal alpha"
        admin_any = "orchid admin personal anywhere"
        root_any = "orchid root personal anywhere"
        for user, content, vault in (
            (ADMIN, admin_alpha, ALPHA),
            (ADMIN, admin_any, None),
            (SUPERADMIN, root_any, None),
        ):
            resp = self._create(user, content, "personal", vault)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["scope"], "personal")
        personal = {admin_alpha, admin_any, root_any}

        # Vault view.
        self.assertEqual(self._list_contents(ADMIN, ALPHA) & personal, {admin_alpha, admin_any})
        self.assertEqual(self._list_contents(SUPERADMIN, ALPHA) & personal, {root_any})
        self.assertEqual(self._list_contents(ADMIN, BETA) & personal, {admin_any})
        # All-vault view.
        self.assertEqual(self._list_contents(ADMIN) & personal, {admin_alpha, admin_any})
        self.assertEqual(self._list_contents(SUPERADMIN) & personal, {root_any})
        # Search.
        self.assertEqual(
            self._search_contents(ADMIN, ALPHA, "orchid") & personal, {admin_alpha, admin_any}
        )
        self.assertEqual(self._search_contents(SUPERADMIN, ALPHA, "orchid") & personal, {root_any})


class TestPromoteRacesRescopeToPersonal(_MemoryScopeBase):
    """A promotion that read the memory while it was still a vault memory
    must not publish it once its author has re-scoped it to personal: the
    scope is re-checked under the write lock that first writes wiki rows
    (and again before each later write), so the promotion refuses with the
    same not-found answer and writes nothing."""

    CONTENT = "Justice Sakyi is the AFOMIS Chief. Major Justin Woods is the AFOMIS Director."

    def _wiki_counts(self):
        conn = sqlite3.connect(self._db_path)
        try:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
                for table in (
                    "wiki_pages",
                    "wiki_claims",
                    "wiki_claim_sources",
                    "wiki_entities",
                    "wiki_relations",
                    "wiki_activity_log",
                )
            }
        finally:
            conn.close()

    def _rescope_after_promote_reads(self, memory_id: int):
        """Commit the author's re-scope right after promote_memory has read the
        memory (it extracts entities from the content it read) and before
        its first wiki write."""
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
                        "UPDATE memories SET scope = 'personal' WHERE id = ?", (memory_id,)
                    )
                    other.commit()
                finally:
                    other.close()
            return original(text)

        return patch.object(compiler_module, "extract_entities_from_text", racing), fired

    def _assert_promote_refused(self, memory_id: int, body_extra: dict):
        before = self._wiki_counts()
        racer, fired = self._rescope_after_promote_reads(memory_id)
        with racer:
            resp = self.client.post(
                "/api/wiki/promote-memory",
                json={"memory_id": memory_id, "vault_id": ALPHA, **body_extra},
                headers=_h(ALICE),
            )
        self.assertEqual(fired, [True], "the race was not injected")
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertEqual(self._wiki_counts(), before)
        self.assertEqual(self._row(memory_id)["scope"], "personal")
        conn = sqlite3.connect(self._db_path)
        try:
            sources = conn.execute(
                "SELECT COUNT(*) FROM wiki_claim_sources WHERE memory_id = ?", (memory_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(sources, 0)

    def test_promote_creating_a_page_refuses_after_concurrent_rescope(self):
        resp = self._create(ALICE, self.CONTENT, "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_promote_refused(int(resp.json()["id"]), {})

    def test_promote_into_an_existing_page_refuses_after_concurrent_rescope(self):
        conn = sqlite3.connect(self._db_path)
        try:
            from app.services.wiki_store import WikiStore

            page = WikiStore(conn).create_page(
                vault_id=ALPHA, title="AFOMIS", page_type="entity", markdown="AFOMIS"
            )
        finally:
            conn.close()
        resp = self._create(ALICE, self.CONTENT, "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_promote_refused(int(resp.json()["id"]), {"target_page_id": page.id})

    def test_promote_without_a_race_still_publishes(self):
        resp = self._create(ALICE, self.CONTENT, "vault", ALPHA)
        mem_id = int(resp.json()["id"])
        resp = self.client.post(
            "/api/wiki/promote-memory",
            json={"memory_id": mem_id, "vault_id": ALPHA},
            headers=_h(ALICE),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(resp.json()["claims"]), 2)
        # Page creation and its provenance record commit together.
        conn = sqlite3.connect(self._db_path)
        try:
            provenance = conn.execute(
                "SELECT COUNT(*) FROM wiki_activity_log WHERE action = 'page_created' "
                "AND target_id = ? AND json_extract(details_json, '$.source_memory_id') = ?",
                (resp.json()["page"]["id"], mem_id),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(provenance, 1)


class TestCuratorClaimsFromPromotedMemory(_MemoryScopeBase):
    """Curator claims written while promoting a memory carry that memory as a
    source (the direct promote's source shape), so the memory cannot then be
    re-scoped to personal while they remain in the wiki."""

    CONTENT = "the nimbus rollout starts in march for every regional office."
    CLAIM = "the nimbus rollout starts in march"

    def setUp(self):
        super().setUp()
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

    def test_curator_claims_block_a_rescope_to_personal(self):
        import json

        payload = json.dumps({"claims": [{
            "claim_text": self.CLAIM,
            "claim_type": "fact",
            "subject": "nimbus rollout",
            "source_quote": self.CLAIM,
            "chunk_id": "text_0",
            "confidence": 0.9,
        }]})

        class _StubCuratorClient:
            def __init__(self, *a, **k):
                pass

            async def propose(self, *_a, **_k):
                return payload

        conn = sqlite3.connect(self._db_path)
        try:
            from app.services.wiki_store import WikiStore

            page = WikiStore(conn).create_page(
                vault_id=ALPHA, title="Rollouts", page_type="entity", markdown="Rollouts"
            )
        finally:
            conn.close()
        resp = self._create(ALICE, self.CONTENT, "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])

        with patch("app.services.wiki_compiler.CuratorClient", _StubCuratorClient):
            resp = self.client.post(
                "/api/wiki/promote-memory",
                json={"memory_id": mem_id, "vault_id": ALPHA, "target_page_id": page.id},
                headers=_h(ALICE),
            )
        self.assertEqual(resp.status_code, 200, resp.text)

        conn = sqlite3.connect(self._db_path)
        try:
            claims = conn.execute(
                "SELECT id, created_by_kind FROM wiki_claims WHERE vault_id = ? AND claim_text = ?",
                (ALPHA, self.CLAIM),
            ).fetchall()
            self.assertEqual(len(claims), 1, claims)
            self.assertEqual(claims[0][1], "llm_curator")
            memory_sources = conn.execute(
                "SELECT source_kind, memory_id, source_label, quote FROM wiki_claim_sources "
                "WHERE claim_id = ? AND memory_id IS NOT NULL",
                (claims[0][0],),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            memory_sources, [("memory", mem_id, f"memory:{mem_id}", self.CONTENT)]
        )

        resp = self.client.put(
            f"/api/memories/{mem_id}", json={"scope": "personal"}, headers=_h(ALICE)
        )
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self._row(mem_id)["scope"], "vault")

    def test_curator_writes_nothing_after_a_concurrent_rescope(self):
        """A re-scope to personal landing while the curator runs refuses the
        promote before any curator claim is written."""
        import json

        payload = json.dumps({"claims": [{
            "claim_text": self.CLAIM,
            "claim_type": "fact",
            "subject": "nimbus rollout",
            "source_quote": self.CLAIM,
            "chunk_id": "text_0",
            "confidence": 0.9,
        }]})
        resp = self._create(ALICE, self.CONTENT, "vault", ALPHA)
        self.assertEqual(resp.status_code, 200, resp.text)
        mem_id = int(resp.json()["id"])
        db_path = self._db_path

        class _RescopingCuratorClient:
            def __init__(self, *a, **k):
                pass

            async def propose(self, *_a, **_k):
                c = sqlite3.connect(db_path)
                try:
                    c.execute("UPDATE memories SET scope = 'personal' WHERE id = ?", (mem_id,))
                    c.commit()
                finally:
                    c.close()
                return payload

        conn = sqlite3.connect(self._db_path)
        try:
            from app.services.wiki_store import WikiStore

            page = WikiStore(conn).create_page(
                vault_id=ALPHA, title="Rollouts", page_type="entity", markdown="Rollouts"
            )
        finally:
            conn.close()
        with patch("app.services.wiki_compiler.CuratorClient", _RescopingCuratorClient):
            resp = self.client.post(
                "/api/wiki/promote-memory",
                json={"memory_id": mem_id, "vault_id": ALPHA, "target_page_id": page.id},
                headers=_h(ALICE),
            )
        self.assertEqual(resp.status_code, 404, resp.text)
        conn = sqlite3.connect(self._db_path)
        try:
            curator_claims = conn.execute(
                "SELECT COUNT(*) FROM wiki_claims WHERE vault_id = ? AND claim_text = ?",
                (ALPHA, self.CLAIM),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(curator_claims, 0)
