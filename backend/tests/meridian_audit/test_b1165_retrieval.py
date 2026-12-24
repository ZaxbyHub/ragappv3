"""Regression checks for issue #1404 knowledge evidence handling."""

import sqlite3
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes import search as search_routes
from app.api.routes.chat import _upsert_assistant_turn
from app.models.database import init_db, migrate_add_chat_turn_columns
from app.services.kms_retrieval import KMSEvidence
from app.services.prompt_builder import PromptBuilderService
from app.services.rag_engine import _published_kms_in_context


@dataclass
class Chunk:
    text: str = "document evidence"
    file_id: str = "123"
    score: float = 0.5
    metadata: dict = field(default_factory=lambda: {"source_file": "source.pdf"})
    parent_window_text: object = None


def evidence(status: str, label: str):
    return SimpleNamespace(
        label_placeholder=label,
        status=status,
        title=f"{status} article",
        source_type="document",
        excerpt="article evidence",
        summary="",
    )


def ranked_kms_evidence(status: str, label: str, entry_id: int) -> KMSEvidence:
    """Build a typed KMS retrieval result with an explicit rank score."""
    return KMSEvidence(
        label_placeholder=label,
        entry_id=entry_id,
        slug=f"{status}-article",
        title=f"{status} article",
        summary="",
        excerpt=f"{status} article evidence",
        tags=[],
        status=status,
        source_type="manual",
        file_id=None,
        score=0.5,
        score_type="kms_fts",
    )


def _case_b1165_ac01_published_evidence_precedes_document_in_prompt():
    article = ranked_kms_evidence("published", "K1", entry_id=101)
    draft = ranked_kms_evidence("draft", "K2", entry_id=102)
    raw_retrieval = Chunk(text="raw retrieval evidence", score=0.5)
    builder = PromptBuilderService()
    messages = builder.build_messages(
        "What happened?",
        [],
        [raw_retrieval],
        [],
        kms_evidence=[draft, article],
    )
    content = messages[-1]["content"]
    assert content.index("Knowledge Base Evidence") < content.index("published article")
    assert content.index("published article") < content.index("raw retrieval evidence")
    assert content.index("Unreviewed Draft Evidence") > content.index("published article")
    assert content.index("draft article evidence") > content.index("Unreviewed Draft Evidence")


def _case_b1165_ac02_drafts_have_unreviewed_prompt_section():
    builder = PromptBuilderService()
    messages = builder.build_messages(
        "What happened?", [], [Chunk()], [],
        kms_evidence=[evidence("draft", "K1"), evidence("published", "K2")],
    )
    content = messages[-1]["content"]
    assert content.index("Knowledge Base Evidence") < content.index("published article")
    assert content.index("published article") < content.index("Unreviewed Draft Evidence")
    assert content.index("Unreviewed Draft Evidence") < content.index("draft article")


def _case_b1165_ac04_context_indicator_uses_server_observed_state():
    db = sqlite3.connect(":memory:")
    db.execute(
        """CREATE TABLE chat_messages (
            id INTEGER PRIMARY KEY, session_id INTEGER, role TEXT, content TEXT,
            sources TEXT, memories TEXT, wiki_refs TEXT, kms_refs TEXT,
            created_at TEXT, seq INTEGER, turn_id TEXT, status TEXT, mode TEXT,
            citation_confidence TEXT, unverifiable_claims TEXT, currency_warnings TEXT,
            citation_enforcement TEXT, runner_id INTEGER, published_kms_in_context INTEGER
        )"""
    )
    payload = {
        "session_id": 1, "turn_id": "turn-1", "status": "complete",
        "content": "answer", "published_kms_in_context": True,
    }
    try:
        _upsert_assistant_turn(db, payload)
        assert db.execute(
            "SELECT published_kms_in_context FROM chat_messages"
        ).fetchone() == (1,)
        payload["published_kms_in_context"] = False
        _upsert_assistant_turn(db, payload)
        assert db.execute(
            "SELECT published_kms_in_context FROM chat_messages"
        ).fetchone() == (0,)
    finally:
        db.close()


def test_chat_migration_keeps_legacy_rows_unknown_and_is_idempotent(tmp_path):
    db_path = str(tmp_path / "legacy-chat.db")
    init_db(db_path)
    with sqlite3.connect(db_path) as db:
        db.execute("INSERT INTO chat_sessions (vault_id, user_id, title) VALUES (1, NULL, 'old')")
        session_id = db.execute("SELECT MAX(id) FROM chat_sessions").fetchone()[0]
        db.execute(
            "INSERT INTO chat_messages (session_id, role, content) VALUES (?, 'assistant', 'old answer')",
            (session_id,),
        )
    migrate_add_chat_turn_columns(db_path)
    migrate_add_chat_turn_columns(db_path)
    with sqlite3.connect(db_path) as db:
        assert db.execute(
            "SELECT published_kms_in_context FROM chat_messages WHERE session_id = ?",
            (session_id,),
        ).fetchone() == (None,)


def test_chat_migration_accepts_concurrent_add_of_context_column(tmp_path, monkeypatch):
    db_path = str(tmp_path / "concurrent-chat.db")
    init_db(db_path)
    with sqlite3.connect(db_path) as db:
        session_id = db.execute(
            "INSERT INTO chat_sessions (vault_id, user_id, title) VALUES (1, NULL, 'old')"
        ).lastrowid
        db.execute(
            "INSERT INTO chat_messages (session_id, role, content) VALUES (?, 'assistant', 'old answer')",
            (session_id,),
        )

    original_connect = sqlite3.connect
    first = original_connect(db_path)
    second = original_connect(db_path)
    raced = False

    class RacingConnection:
        def execute(self, sql, *args):
            nonlocal raced
            if sql == "ALTER TABLE chat_messages ADD COLUMN published_kms_in_context INTEGER":
                second.execute(sql)
                second.commit()
                raced = True
            return first.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(first, name)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", lambda *args, **kwargs: RacingConnection())
            migrate_add_chat_turn_columns(db_path)
    finally:
        first.close()
        second.close()

    assert raced
    with original_connect(db_path) as db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(chat_messages)")]
        assert columns.count("published_kms_in_context") == 1
        assert db.execute(
            "SELECT published_kms_in_context FROM chat_messages WHERE session_id = ?",
            (session_id,),
        ).fetchone() == (None,)


@pytest.mark.parametrize(
    "error",
    ["database is locked", "duplicate column name: published_kms_in_context"],
)
def test_chat_migration_propagates_other_column_errors(tmp_path, monkeypatch, error):
    db_path = str(tmp_path / "column-error.db")
    init_db(db_path)
    original_connect = sqlite3.connect
    connection = original_connect(db_path)

    class FailingConnection:
        def execute(self, sql, *args):
            if sql == "ALTER TABLE chat_messages ADD COLUMN published_kms_in_context INTEGER":
                raise sqlite3.OperationalError(error)
            return connection.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(connection, name)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", lambda *args, **kwargs: FailingConnection())
            with pytest.raises(sqlite3.OperationalError, match=error):
                migrate_add_chat_turn_columns(db_path)
    finally:
        connection.close()


def _case_b1165_ac04_indicator_requires_published_rendered_label():
    published = evidence("published", "K1")
    draft = evidence("draft", "K2")
    assert _published_kms_in_context([published, draft], {"K1", "K2"})
    assert not _published_kms_in_context([published, draft], {"K2"})
    assert not _published_kms_in_context([published, draft], set())
    assert _published_kms_in_context([published, draft], None) is None
    assert not _published_kms_in_context([draft], {"K2"})


@pytest.mark.asyncio
async def _case_b1165_ac03_unified_search_preserves_grouped_views(
    monkeypatch,
):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("CREATE TABLE wiki_page_files (page_id INTEGER, vault_id INTEGER, file_id INTEGER)")
    db.executemany(
        "INSERT INTO wiki_page_files VALUES (?, ?, ?)",
        [(10, 1, 7), (11, 1, 7), (11, 1, 8), (12, 2, 7)],
    )

    async def search_documents(**kwargs):
        return SimpleNamespace(results=[
            SimpleNamespace(
                id=7, vault_id=1, file_name="same name", excerpt="document",
                excerpt_segments=None, score=0.5,
            ),
            SimpleNamespace(
                id=8, vault_id=1, file_name="same name", excerpt="other document",
                excerpt_segments=None, score=0.4,
            ),
        ])

    def wiki_search(self, vault_id, query, limit, *, current_only):
        assert current_only is True
        return {"pages": [
            SimpleNamespace(
                id=10, vault_id=1, title="wiki page", slug="wiki",
                summary="wiki evidence", markdown="wiki evidence",
            ),
            SimpleNamespace(
                id=11, vault_id=1, title="multi-file wiki", slug="multi",
                summary="independent content", markdown="independent content",
            ),
        ]}

    def kms_list(self, vault_id, **kwargs):
        return [
            SimpleNamespace(
                id=20, vault_id=1, title="curated article", summary="article",
                body="article", file_id=7, source_type="document",
            ),
            SimpleNamespace(
                id=21, vault_id=1, title="unrelated article", summary="other",
                body="other", file_id=None, source_type="manual",
            ),
        ]

    async def allow(*args):
        return True

    monkeypatch.setattr(search_routes, "search_documents", search_documents)
    monkeypatch.setattr(search_routes.WikiStore, "search", wiki_search)
    monkeypatch.setattr(search_routes.KMSStore, "list_entries", kms_list)
    try:
        response = await search_routes.unified_search(
            q="test", vault_id=1, types="document,wiki,kms", limit=2,
            db=db, user={"id": 1, "role": "user"}, evaluate=allow,
        )
        async def deny(*args):
            return False

        with pytest.raises(HTTPException) as denied:
            await search_routes.unified_search(
                q="test", vault_id=2, types="document,wiki,kms", limit=2,
                db=db, user={"id": 1, "role": "user"}, evaluate=deny,
            )
        assert denied.value.status_code == 403
    finally:
        db.close()

    grouped = next(result for result in response.results if result.type == "document" and result.id == 7)
    assert {(r.type, r.id, r.snippet, r.url_hint) for r in grouped.representations} == {
        ("wiki", 10, "wiki evidence", "/wiki?page=10"),
        ("kms", 20, "article", "/kms/20"),
    }
    assert {(r.type, r.id) for r in response.results} == {
        ("document", 7), ("document", 8), ("wiki", 11), ("kms", 21),
    }
