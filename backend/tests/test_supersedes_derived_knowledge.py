"""Frozen retrieval checks for superseded document derived knowledge (#1474).

The rows below are synthetic and use the normal Wiki and KMS retrieval entry
points. A successor only hides the old file's derived evidence after the
successor is fully indexed; clearing the link restores the same evidence.
"""

import sqlite3
import sys
import types

import pytest

# Optional-dependency stubs are required by the reduced CI requirements.
try:
    import lancedb  # noqa: F401
except ImportError:
    sys.modules["lancedb"] = types.ModuleType("lancedb")

try:
    import pyarrow  # noqa: F401
except ImportError:
    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

try:
    from unstructured.partition.auto import partition  # noqa: F401
except ImportError:
    _unstructured = types.ModuleType("unstructured")
    _unstructured.__path__ = []
    _unstructured.partition = types.ModuleType("unstructured.partition")
    _unstructured.partition.__path__ = []
    _unstructured.partition.auto = types.ModuleType("unstructured.partition.auto")
    _unstructured.partition.auto.partition = lambda *args, **kwargs: []
    _unstructured.chunking = types.ModuleType("unstructured.chunking")
    _unstructured.chunking.__path__ = []
    _unstructured.chunking.title = types.ModuleType("unstructured.chunking.title")
    _unstructured.chunking.title.chunk_by_title = lambda *args, **kwargs: []
    _unstructured.documents = types.ModuleType("unstructured.documents")
    _unstructured.documents.__path__ = []
    _unstructured.documents.elements = types.ModuleType("unstructured.documents.elements")
    _unstructured.documents.elements.Element = type("Element", (), {})
    sys.modules["unstructured"] = _unstructured
    sys.modules["unstructured.partition"] = _unstructured.partition
    sys.modules["unstructured.partition.auto"] = _unstructured.partition.auto
    sys.modules["unstructured.chunking"] = _unstructured.chunking
    sys.modules["unstructured.chunking.title"] = _unstructured.chunking.title
    sys.modules["unstructured.documents"] = _unstructured.documents
    sys.modules["unstructured.documents.elements"] = _unstructured.documents.elements

from app.config import settings
from app.models.database import SQLiteConnectionPool, init_db, run_migrations
from app.services.kms_retrieval import KMSRetrievalService
from app.services.wiki_retrieval import WikiRetrievalService

VAULT_ID = 147400
OLD_FILE_ID = 147401
SUCCESSOR_FILE_ID = 147402
INDEPENDENT_FILE_ID = 147403
OLD_PAGE_ID = 147410
SUPPORTED_PAGE_ID = 147411
OLD_CLAIM_ID = 147420
SUPPORTED_CLAIM_ID = 147421
QUERY = "opal beacon alignment"


@pytest.fixture
def derived_knowledge(tmp_path, monkeypatch):
    db_path = str(tmp_path / "derived-knowledge.db")
    init_db(db_path)
    run_migrations(db_path)
    pool = SQLiteConnectionPool(db_path, max_size=4)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO vaults (id, name) VALUES (?, ?)", (VAULT_ID, "Synthetic"))
        conn.executemany(
            "INSERT INTO files (id, file_name, file_path, file_size, status, vault_id) "
            "VALUES (?, ?, ?, 10, ?, ?)",
            [
                (OLD_FILE_ID, "old-synthetic.md", "/synthetic/old.md", "indexed", VAULT_ID),
                (
                    SUCCESSOR_FILE_ID,
                    "successor-synthetic.md",
                    "/synthetic/successor.md",
                    "indexed",
                    VAULT_ID,
                ),
                (
                    INDEPENDENT_FILE_ID,
                    "independent-synthetic.md",
                    "/synthetic/independent.md",
                    "indexed",
                    VAULT_ID,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO wiki_pages "
            "(id, vault_id, slug, title, page_type, markdown, summary, status) "
            "VALUES (?, ?, ?, ?, 'overview', ?, ?, 'verified')",
            [
                (
                    OLD_PAGE_ID,
                    VAULT_ID,
                    "old-opal-beacon",
                    "Opal Beacon Alignment",
                    "# Opal Beacon Alignment\nAmber sequence.",
                    "Opal beacon alignment uses the amber sequence.",
                ),
                (
                    SUPPORTED_PAGE_ID,
                    VAULT_ID,
                    "shared-opal-beacon",
                    "Opal Beacon Alignment Shared",
                    "# Opal Beacon Alignment\nCopper sequence.",
                    "Opal beacon alignment uses the copper sequence.",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO wiki_claims "
            "(id, vault_id, page_id, claim_text, claim_type, source_type, status, confidence) "
            "VALUES (?, ?, ?, ?, 'fact', 'document', 'active', 0.92)",
            [
                (
                    OLD_CLAIM_ID,
                    VAULT_ID,
                    OLD_PAGE_ID,
                    "Opal beacon alignment uses the amber sequence.",
                ),
                (
                    SUPPORTED_CLAIM_ID,
                    VAULT_ID,
                    SUPPORTED_PAGE_ID,
                    "Opal beacon alignment uses the copper sequence.",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO wiki_claim_sources "
            "(claim_id, source_kind, file_id, source_label, quote, confidence) "
            "VALUES (?, 'document', ?, ?, ?, 0.92)",
            [
                (
                    OLD_CLAIM_ID,
                    OLD_FILE_ID,
                    "old-synthetic.md",
                    "Opal beacon alignment uses the amber sequence.",
                ),
                (
                    SUPPORTED_CLAIM_ID,
                    OLD_FILE_ID,
                    "old-synthetic.md",
                    "Opal beacon alignment uses the copper sequence.",
                ),
                (
                    SUPPORTED_CLAIM_ID,
                    INDEPENDENT_FILE_ID,
                    "independent-synthetic.md",
                    "Opal beacon alignment uses the copper sequence.",
                ),
            ],
        )
        conn.execute(
            "INSERT INTO kms_entries "
            "(vault_id, file_id, slug, title, body, summary, tags_json, source_type, status) "
            "VALUES (?, ?, 'old-opal-kms', 'Opal Beacon Alignment KMS', ?, ?, "
            "'[]', 'document', 'published')",
            (
                VAULT_ID,
                OLD_FILE_ID,
                "Opal beacon alignment uses the amber sequence.",
                "Synthetic entry from the old document.",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(settings, "kms_enabled", True)
    state = {
        "pool": pool,
        "wiki": WikiRetrievalService(pool),
        "kms": KMSRetrievalService(pool),
    }
    try:
        yield state
    finally:
        pool.close_all()


def _set_successor(state, status, target):
    conn = state["pool"].get_connection()
    try:
        conn.execute(
            "UPDATE files SET status = ?, supersedes_file_id = ? WHERE id = ?",
            (status, target, SUCCESSOR_FILE_ID),
        )
        conn.commit()
    finally:
        state["pool"].release_connection(conn)


def _evidence(state):
    return (
        state["wiki"].retrieve(QUERY, VAULT_ID),
        state["kms"].retrieve(QUERY, VAULT_ID),
    )


def test_superseded_claim_not_retrieved(derived_knowledge):
    _set_successor(derived_knowledge, "indexed", OLD_FILE_ID)

    wiki, _kms = _evidence(derived_knowledge)

    assert not any(e.claim_id == OLD_CLAIM_ID for e in wiki), (
        "superseded claim returned"
    )
    assert not any(e.page_id == OLD_PAGE_ID for e in wiki), (
        "a page derived only from the superseded document was returned"
    )
    assert any(e.claim_id == SUPPORTED_CLAIM_ID for e in wiki), (
        "a claim with an independent active document source was hidden"
    )
    assert any(e.page_id == SUPPORTED_PAGE_ID for e in wiki), (
        "a page with independently supported knowledge was hidden"
    )


def test_superseded_kms_entry_not_retrieved(derived_knowledge):
    _set_successor(derived_knowledge, "indexed", OLD_FILE_ID)

    _wiki, kms = _evidence(derived_knowledge)

    assert not any(e.file_id == OLD_FILE_ID for e in kms), (
        "superseded KMS entry returned"
    )


def test_partial_successor_keeps_old_claim(derived_knowledge):
    _set_successor(derived_knowledge, "partial", OLD_FILE_ID)

    wiki, kms = _evidence(derived_knowledge)

    assert any(e.claim_id == OLD_CLAIM_ID for e in wiki)
    assert any(e.page_id == OLD_PAGE_ID for e in wiki)
    assert any(e.file_id == OLD_FILE_ID for e in kms)


def test_clear_link_restores_derived_knowledge(derived_knowledge):
    _set_successor(derived_knowledge, "indexed", OLD_FILE_ID)
    linked_wiki, linked_kms = _evidence(derived_knowledge)
    assert not any(e.claim_id == OLD_CLAIM_ID for e in linked_wiki), (
        "superseded claim returned"
    )
    assert not any(e.file_id == OLD_FILE_ID for e in linked_kms), (
        "the indexed successor must hide the old KMS entry while the link is set"
    )

    _set_successor(derived_knowledge, "indexed", None)
    restored_wiki, restored_kms = _evidence(derived_knowledge)

    assert any(e.claim_id == OLD_CLAIM_ID for e in restored_wiki)
    assert any(e.page_id == OLD_PAGE_ID for e in restored_wiki)
    assert any(e.file_id == OLD_FILE_ID for e in restored_kms)
