"""Regression coverage for document scope and superseded raw retrieval (#1524)."""

import re
import sqlite3
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models.database import SQLiteConnectionPool, init_db, run_migrations
from app.services import rag_engine as rag_engine_module
from app.services.kms_retrieval import KMSRetrievalService
from app.services.rag_engine import RAGEngine
from app.services.wiki_retrieval import WikiRetrievalService

VAULT_ID = 152400
SUPERSEDED_FILE_ID = 152401
SUCCESSOR_FILE_ID = 152402
SUPERSEDED_MARKER = "SUPERSEDED_RAW_1524"
SUCCESSOR_MARKER = "SUCCESSOR_RAW_1524"


class _RecordingVectorStore:
    def __init__(self):
        self.filter_exprs = []
        self.ignore_filter = False
        self._rows = [
            {
                "id": f"{SUPERSEDED_FILE_ID}_0",
                "file_id": str(SUPERSEDED_FILE_ID),
                "text": f"Superseded synthetic evidence {SUPERSEDED_MARKER}.",
                "_distance": 0.1,
                "vault_id": VAULT_ID,
                "metadata": {"source_file": "superseded-synthetic.md"},
            },
            {
                "id": f"{SUCCESSOR_FILE_ID}_0",
                "file_id": str(SUCCESSOR_FILE_ID),
                "text": f"Indexed successor synthetic evidence {SUCCESSOR_MARKER}.",
                "_distance": 0.1,
                "vault_id": VAULT_ID,
                "metadata": {"source_file": "successor-synthetic.md"},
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
        if filter_expr and not self.ignore_filter:
            clauses = re.findall(r"file_id\s+IN\s*\(([^)]*)\)", filter_expr)
            if clauses:
                allowed_sets = [
                    set(re.findall(r"['\"]?(\d+)['\"]?", clause)) for clause in clauses
                ]
                allowed = set.intersection(*allowed_sets)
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


class _RetrievalOnlyPlanner:
    """Exercise the registered RetrievalTool without an external planner LLM."""

    def __init__(self, tool_registry, llm_client=None):
        self._registry = tool_registry

    async def plan_and_execute(self, query, vault_id=None):
        result = await self._registry.get("retrieval").execute(
            query=query,
            vault_id=vault_id,
        )
        return SimpleNamespace(output=result.output, all_sources=result.sources)


@pytest.fixture
def supersession_query(tmp_path, monkeypatch):
    db_path = str(tmp_path / "pr1524-supersession.db")
    init_db(db_path)
    run_migrations(db_path)
    pool = SQLiteConnectionPool(db_path, max_size=6)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO vaults (id, name) VALUES (?, ?)", (VAULT_ID, "Synthetic"))
        conn.executemany(
            "INSERT INTO files "
            "(id, file_name, file_path, file_size, status, vault_id, email_sender, "
            "supersedes_file_id) VALUES (?, ?, ?, 10, 'indexed', ?, ?, ?)",
            [
                (
                    SUPERSEDED_FILE_ID,
                    "superseded-synthetic.md",
                    "/synthetic/superseded.md",
                    VAULT_ID,
                    "shared@example.test",
                    None,
                ),
                (
                    SUCCESSOR_FILE_ID,
                    "successor-synthetic.md",
                    "/synthetic/successor.md",
                    VAULT_ID,
                    "shared@example.test",
                    SUPERSEDED_FILE_ID,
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
        "kms_enabled": False,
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

    async def ask(*, metadata_filter=None, **scope):
        chunks = []
        async for chunk in engine.query(
            "Who owns SYNTHOPS?",
            [],
            stream=False,
            vault_id=VAULT_ID,
            metadata_filter=(
                metadata_filter
                if metadata_filter is not None
                else {"author": "shared@example.test"}
            ),
            **scope,
        ):
            chunks.append(chunk)
        assert any(chunk.get("type") == "done" for chunk in chunks)
        return chunks

    try:
        yield {"ask": ask, "engine": engine, "llm": llm, "vector_store": vector_store}
    finally:
        pool.close_all()


def _source_file_ids(chunks):
    done = next(chunk for chunk in chunks if chunk.get("type") == "done")
    assert done.get("answer_source_mode") == "agentic", "agentic retrieval did not run"
    return {str(source["file_id"]) for source in done.get("sources", [])}


@pytest.mark.asyncio
@pytest.mark.parametrize("agentic", [False, True], ids=["standard", "agentic"])
async def test_metadata_only_scope_hides_superseded_raw_chunks(
    supersession_query,
    monkeypatch,
    agentic,
):
    monkeypatch.setattr(settings, "agentic_rag_enabled", agentic, raising=False)
    if agentic:
        monkeypatch.setattr(rag_engine_module, "AgenticPlanner", _RetrievalOnlyPlanner)

    chunks = await supersession_query["ask"]()
    if agentic:
        file_ids = _source_file_ids(chunks)
        assert str(SUPERSEDED_FILE_ID) not in file_ids, (
            "superseded synthetic evidence reached metadata-only retrieval"
        )
        assert str(SUCCESSOR_FILE_ID) in file_ids
    else:
        prompt = str(supersession_query["llm"].calls[-1])
        assert SUPERSEDED_MARKER not in prompt, (
            "superseded synthetic evidence reached metadata-only retrieval"
        )
        assert SUCCESSOR_MARKER in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("agentic", [False, True], ids=["standard", "agentic"])
async def test_explicit_document_selection_keeps_superseded_raw_chunks(
    supersession_query,
    monkeypatch,
    agentic,
):
    monkeypatch.setattr(settings, "agentic_rag_enabled", agentic, raising=False)
    if agentic:
        monkeypatch.setattr(rag_engine_module, "AgenticPlanner", _RetrievalOnlyPlanner)

    chunks = await supersession_query["ask"](document_ids=[SUPERSEDED_FILE_ID])
    if agentic:
        assert _source_file_ids(chunks) == {str(SUPERSEDED_FILE_ID)}
    else:
        prompt = str(supersession_query["llm"].calls[-1])
        assert SUPERSEDED_MARKER in prompt
        assert SUCCESSOR_MARKER not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("agentic", [False, True], ids=["standard", "agentic"])
async def test_empty_metadata_intersection_blocks_superseded_cache_candidate(
    supersession_query,
    monkeypatch,
    agentic,
):
    monkeypatch.setattr(settings, "agentic_rag_enabled", agentic, raising=False)
    if agentic:
        monkeypatch.setattr(rag_engine_module, "AgenticPlanner", _RetrievalOnlyPlanner)
    supersession_query["vector_store"].ignore_filter = True

    chunks = await supersession_query["ask"](
        metadata_filter={"author": "absent@example.test"},
        document_ids=[SUPERSEDED_FILE_ID],
    )
    if agentic:
        assert str(SUPERSEDED_FILE_ID) not in _source_file_ids(chunks), (
            "metadata-mismatched superseded cache candidate escaped the effective scope"
        )
    else:
        prompt = str(supersession_query["llm"].calls[-1])
        assert SUPERSEDED_MARKER not in prompt, (
            "metadata-mismatched superseded cache candidate escaped the effective scope"
        )
