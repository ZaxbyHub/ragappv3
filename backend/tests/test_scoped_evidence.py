"""Frozen chat retrieval checks for document and metadata scope (#1475).

The fixture contains generated Wiki claims/pages and document-made KMS entries
from two synthetic documents. Assertions inspect the normal RAGEngine query
path, including its vector search and the prompt handed to the chat model.
"""

import re
import sqlite3
import sys
import types
from datetime import datetime, timezone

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
from app.services.rag_engine import RAGEngine
from app.services.wiki_retrieval import WikiRetrievalService

VAULT_ID = 147500
SELECTED_FILE_ID = 147501
OTHER_FILE_ID = 147502
SELECTED_PAGE_ID = 147510
OTHER_PAGE_ID = 147511
SELECTED_CLAIM_ID = 147520
OTHER_CLAIM_ID = 147521
SELECTED_MARKER = "COPPER_IN_SCOPE_SYNTHETIC"
OTHER_MARKER = "MAROON_OUT_OF_SCOPE_SYNTHETIC"
RAW_MARKER = "RAW_SELECTED_DOCUMENT_SYNTHETIC"
QUESTION = "Who runs SYNTHOPS?"


class _RecordingVectorStore:
    """A tiny vector store double that honors the filter expression it receives."""

    def __init__(self):
        self.filter_exprs = []
        self._rows = [
            {
                "id": f"{SELECTED_FILE_ID}_0",
                "file_id": str(SELECTED_FILE_ID),
                "text": f"Selected synthetic raw document {RAW_MARKER}.",
                "_distance": 0.1,
                "vault_id": VAULT_ID,
                "metadata": {"source_file": "selected-synthetic.md"},
            },
            {
                "id": f"{OTHER_FILE_ID}_0",
                "file_id": str(OTHER_FILE_ID),
                "text": f"Other synthetic raw document {OTHER_MARKER}.",
                "_distance": 0.1,
                "vault_id": VAULT_ID,
                "metadata": {"source_file": "other-synthetic.md"},
            },
        ]

    async def search(
        self,
        embedding,
        limit=10,
        vault_id=None,
        query_text="",
        hybrid=True,
        hybrid_alpha=0.5,
        filter_expr=None,
        **kwargs,
    ):
        self.filter_exprs.append(filter_expr)
        rows = list(self._rows)
        if filter_expr:
            clauses = re.findall(r"file_id\s+IN\s*\(([^)]*)\)", filter_expr)
            if clauses:
                allowed_sets = [set(re.findall(r"'(\d+)'", clause)) for clause in clauses]
                allowed = set.intersection(*allowed_sets) if allowed_sets else set()
                rows = [row for row in rows if row["file_id"] in allowed]
        return rows[:limit]

    def get_fts_exceptions(self):
        return 0


class _Embedding:
    async def embed_single(self, text):
        return [0.1, 0.2, 0.3]

    async def embed_passage(self, text):
        return [0.1, 0.2, 0.3]


class _Memory:
    def detect_memory_intent(self, text):
        return None


class _CapturingLLM:
    base_url = "synthetic"
    model = "synthetic"

    def __init__(self):
        self.calls = []
        self.last_metrics = {}

    async def chat_completion(self, messages, **kwargs):
        self.calls.append(messages)
        return "Synthetic answer."

    async def chat_completion_stream(self, messages, **kwargs):
        self.calls.append(messages)
        yield "Synthetic answer."


@pytest.fixture
def scoped_query(tmp_path, monkeypatch):
    db_path = str(tmp_path / "scoped-evidence.db")
    init_db(db_path)
    run_migrations(db_path)
    pool = SQLiteConnectionPool(db_path, max_size=6)
    compiled_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO vaults (id, name) VALUES (?, ?)", (VAULT_ID, "Synthetic"))
        conn.executemany(
            "INSERT INTO files "
            "(id, file_name, file_path, file_size, status, vault_id, email_sender) "
            "VALUES (?, ?, ?, 10, 'indexed', ?, ?)",
            [
                (
                    SELECTED_FILE_ID,
                    "selected-synthetic.md",
                    "/synthetic/selected.md",
                    VAULT_ID,
                    "selected@example.test",
                ),
                (
                    OTHER_FILE_ID,
                    "other-synthetic.md",
                    "/synthetic/other.md",
                    VAULT_ID,
                    "other@example.test",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO wiki_pages "
            "(id, vault_id, slug, title, page_type, markdown, summary, status, "
            "confidence, last_compiled_at) "
            "VALUES (?, ?, ?, ?, 'entity', ?, ?, 'verified', 0.95, ?)",
            [
                (
                    SELECTED_PAGE_ID,
                    VAULT_ID,
                    "selected-synthops",
                    "SYNTHOPS Copper Directory",
                    f"# SYNTHOPS Copper Directory\n"
                    f"SYNTHOPS runs the copper operations. {SELECTED_MARKER}",
                    f"SYNTHOPS runs the copper operations. {SELECTED_MARKER}",
                    compiled_at,
                ),
                (
                    OTHER_PAGE_ID,
                    VAULT_ID,
                    "other-synthops",
                    "SYNTHOPS Maroon Directory",
                    f"# SYNTHOPS Maroon Directory\nSYNTHOPS runs the maroon operations. {OTHER_MARKER}",
                    f"SYNTHOPS runs the maroon operations. {OTHER_MARKER}",
                    compiled_at,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO wiki_claims "
            "(id, vault_id, page_id, claim_text, claim_type, source_type, status, confidence) "
            "VALUES (?, ?, ?, ?, 'fact', 'document', 'active', 0.95)",
            [
                (
                    SELECTED_CLAIM_ID,
                    VAULT_ID,
                    SELECTED_PAGE_ID,
                    f"SYNTHOPS runs the copper operations. {SELECTED_MARKER}",
                ),
                (
                    OTHER_CLAIM_ID,
                    VAULT_ID,
                    OTHER_PAGE_ID,
                    f"SYNTHOPS runs the maroon operations. {OTHER_MARKER}",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO wiki_claim_sources "
            "(claim_id, source_kind, file_id, source_label, quote, confidence) "
            "VALUES (?, 'document', ?, ?, ?, 0.95)",
            [
                (
                    SELECTED_CLAIM_ID,
                    SELECTED_FILE_ID,
                    "selected-synthetic.md",
                    f"SYNTHOPS runs the copper operations. {SELECTED_MARKER}",
                ),
                (
                    OTHER_CLAIM_ID,
                    OTHER_FILE_ID,
                    "other-synthetic.md",
                    f"SYNTHOPS runs the maroon operations. {OTHER_MARKER}",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO kms_entries "
            "(vault_id, file_id, slug, title, body, summary, tags_json, source_type, status) "
            "VALUES (?, ?, ?, ?, ?, ?, '[]', 'document', 'published')",
            [
                (
                    VAULT_ID,
                    SELECTED_FILE_ID,
                    "selected-synthops-kms",
                    "SYNTHOPS Copper Brief",
                    f"SYNTHOPS runs the copper operations. {SELECTED_MARKER}",
                    f"{SELECTED_MARKER} synthetic KMS entry.",
                ),
                (
                    VAULT_ID,
                    OTHER_FILE_ID,
                    "other-synthops-kms",
                    "SYNTHOPS Maroon Brief",
                    f"SYNTHOPS runs the maroon operations. {OTHER_MARKER}",
                    f"{OTHER_MARKER} synthetic KMS entry.",
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    config = {
        "agentic_rag_enabled": False,
        "default_chat_mode": "thinking",
        "query_transformation_enabled": False,
        "memory_retrieval_enabled": False,
        "retrieval_evaluation_enabled": False,
        "context_distillation_enabled": False,
        "context_distillation_synthesis_enabled": False,
        "context_max_tokens": 0,
        "parent_retrieval_enabled": False,
        "retrieval_recency_weight": 0.0,
        "rrf_legacy_mode": False,
        "exact_match_promote": False,
        "reranking_enabled": False,
        "hybrid_search_enabled": False,
        "hybrid_alpha": 0.6,
        "retrieval_kms_overlap": False,
        "maintenance_mode": False,
        "max_distance_threshold": 1.0,
        "rag_relevance_threshold": 0.5,
        "retrieval_top_k": 10,
        "retrieval_window": 0,
        "initial_retrieval_top_k": 10,
        "reranker_top_n": 5,
        "thinking_max_tokens": 1024,
        "rag_trace_in_response": False,
        "kms_enabled": True,
    }
    for name, value in config.items():
        monkeypatch.setattr(settings, name, value, raising=False)

    monkeypatch.setattr("app.models.database.get_pool", lambda _path: pool)

    vector_store = _RecordingVectorStore()
    llm = _CapturingLLM()
    engine = RAGEngine(
        embedding_service=_Embedding(),
        vector_store=vector_store,
        memory_store=_Memory(),
        llm_client=llm,
        reranking_service=None,
        wiki_retrieval=WikiRetrievalService(pool, fts_page_search_max_candidates=0),
        kms_retrieval=KMSRetrievalService(pool),
        db_path=db_path,
    )
    engine._get_indexed_file_ids = lambda vault_id: {
        str(SELECTED_FILE_ID),
        str(OTHER_FILE_ID),
    }
    engine._get_scoped_partial_file_ids = lambda document_ids, vault_id: set()
    engine._get_superseded_file_ids = lambda vault_id: set()

    async def _ask(**scope):
        messages = []
        async for chunk in engine.query(
            QUESTION,
            [],
            stream=False,
            vault_id=VAULT_ID,
            **scope,
        ):
            messages.append(chunk)
        assert any(chunk.get("type") == "done" for chunk in messages)
        assert llm.calls, "the query should reach the chat model"
        return str(llm.calls[-1]), messages

    try:
        yield {
            "ask": _ask,
            "pool": pool,
            "vector_store": vector_store,
            "llm": llm,
        }
    finally:
        pool.close_all()


@pytest.mark.asyncio
async def test_scope_always_runs_document_retrieval(scoped_query):
    prompt, _messages = await scoped_query["ask"](
        document_ids=[SELECTED_FILE_ID]
    )

    assert len(scoped_query["vector_store"].filter_exprs) >= 1, (
        "a scoped entity question must still run raw document retrieval"
    )
    assert all(
        expr is not None and f"'{SELECTED_FILE_ID}'" in expr
        for expr in scoped_query["vector_store"].filter_exprs
    )
    assert SELECTED_MARKER in prompt
    assert RAW_MARKER in prompt, "the selected document content did not reach chat context"


@pytest.mark.asyncio
async def test_out_of_scope_wiki_and_kms_excluded(scoped_query):
    prompt, _messages = await scoped_query["ask"](
        document_ids=[SELECTED_FILE_ID]
    )

    assert SELECTED_MARKER in prompt, "selected-source evidence should remain available"
    assert OTHER_MARKER not in prompt, "out-of-scope evidence in prompt"


@pytest.mark.asyncio
async def test_metadata_filter_limits_derived_evidence(scoped_query):
    prompt, _messages = await scoped_query["ask"](
        metadata_filter={"author": "selected@example.test"}
    )

    assert scoped_query["vector_store"].filter_exprs, (
        "a metadata-filtered entity question must still run raw document retrieval"
    )
    assert SELECTED_MARKER in prompt, "matching-source evidence should remain available"
    assert OTHER_MARKER not in prompt, "non-matching derived evidence reached the prompt"


@pytest.mark.asyncio
async def test_metadata_filter_and_document_scope_intersection_is_empty(scoped_query):
    prompt, _messages = await scoped_query["ask"](
        document_ids=[SELECTED_FILE_ID],
        metadata_filter={"author": "other@example.test"},
    )

    assert scoped_query["vector_store"].filter_exprs, (
        "a metadata-filtered entity question must still run raw document retrieval"
    )
    assert all(
        expr is not None
        and f"'{SELECTED_FILE_ID}'" in expr
        and f"'{OTHER_FILE_ID}'" in expr
        for expr in scoped_query["vector_store"].filter_exprs
    )
    assert SELECTED_MARKER not in prompt
    assert OTHER_MARKER not in prompt


@pytest.mark.asyncio
async def test_unscoped_entity_gate_unchanged(scoped_query):
    prompt, _messages = await scoped_query["ask"]()

    assert not scoped_query["vector_store"].filter_exprs
    assert SELECTED_MARKER in prompt or OTHER_MARKER in prompt
