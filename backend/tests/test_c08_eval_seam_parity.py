"""Issue #713 (finding T1-32-K-02): the retrieval-eval surface must keep the
same ranked results the live chat path keeps at the ``filter_relevant`` seam.

``_retrieve_eval_outcome`` discards ``_execute_retrieval``'s
``rerank_success`` and hardcodes ``filter_relevant(..., reranked=False)``,
re-applying the raw distance threshold to results the live path keeps after
a successful rerank — so eval and ``query_retrieve_only`` measure a pipeline
the live chat path does not run.

The check below asserts the DESIRED seam parity: RED at the base commit
(465f76d2), GREEN once the eval path threads the real rerank status through
``filter_relevant`` like its sibling ``_retrieve_document_sources_for_kinds``.
"""

from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config import settings
from app.services.eval_adapter import BenchmarkItem, LiveEvalAdapter, RetrievalOutcome
from app.services.rag_engine import RAGEngine


@pytest.fixture(autouse=True)
def _patch_ssrf():
    """Prevent SSRF guard from blocking service construction in tests."""
    with patch("app.services.embeddings.assert_url_safe"), patch(
        "app.services.llm_client.assert_url_safe"
    ):
        yield


def _no_indexed_file_ids(vault_id=None):
    """Visibility filter stub — a developer's backend/data/app.db must not
    filter the fixture's file ids (known poisoning trap)."""
    return None


class _FakeEmbeddingService:
    def __init__(self, embedding: List[float]):
        self._embedding = embedding

    async def embed_single(self, text: str) -> List[float]:
        return self._embedding

    async def embed_passage(self, text: str) -> List[float]:
        return self._embedding


class _FakeLLMClient:
    def __init__(self, response: str):
        self._response = response

    async def chat_completion(self, messages, **kwargs) -> str:
        return self._response


class _NoopMemoryStore:
    def detect_memory_intent(self, text):
        return None

    def search_memories(self, query, limit=5, vault_id=None, include_global=False):
        return []


class _PassThroughVectorStore:
    """Vector-store double returning the fixture chunks from every search."""

    def __init__(self, results: List[Dict[str, Any]]):
        self._results = results

    async def search(
        self,
        embedding,
        limit: int = 10,
        filter_expr=None,
        vault_id=None,
        query_text=None,
        hybrid=False,
        **kwargs,
    ):
        return self._results[:limit]

    async def get_chunks_by_uid(self, chunk_uids):
        # Match the real VectorStore interface — no adjacent chunks in fake.
        return []

    def get_fts_exceptions(self) -> int:
        return 0


class _StubReranker:
    """Reranker double: keeps every chunk, in order, with a rerank score and
    success=True — the live-path signal that reranking ran."""

    async def rerank(self, query=None, chunks=None, top_n=None):
        ranked = [{**chunk, "_rerank_score": 0.9} for chunk in (chunks or [])]
        return ranked, True


async def test_eval_keeps_reranked_results():
    """AC4 (issue #713, T1-32-K-02): ``retrieve_eval_results`` must return the
    same ranked file ids the live path keeps at the ``filter_relevant`` seam,
    so reranked results are not re-filtered by the raw distance threshold.
    RED at the base commit (eval drops '1' and '2' at distance 0.9), GREEN
    after the fix."""
    chunks = [
        # Only '3' is under the 0.75 default max_distance_threshold; the
        # live path keeps all three because the reranker succeeded.
        {"text": "chunk one", "file_id": "1", "metadata": {}, "_distance": 0.9},
        {"text": "chunk two", "file_id": "2", "metadata": {}, "_distance": 0.9},
        {"text": "chunk three", "file_id": "3", "metadata": {}, "_distance": 0.1},
    ]
    engine = RAGEngine(
        embedding_service=_FakeEmbeddingService([0.1, 0.2]),
        vector_store=_PassThroughVectorStore(chunks),
        memory_store=_NoopMemoryStore(),
        llm_client=_FakeLLMClient("answer"),
    )
    engine.reranking_enabled = True
    engine.reranking_service = _StubReranker()
    engine._get_indexed_file_ids = _no_indexed_file_ids

    with patch.object(settings, "query_transformation_enabled", False):
        outcome = await engine.retrieve_eval_results("test query")

    assert outcome.retrieved_ids == ["1", "2", "3"], (
        "eval must keep the reranked results the live path keeps at the "
        f"filter_relevant seam, got {outcome.retrieved_ids!r}"
    )


async def test_eval_rank_slots_keep_fileless_positions_and_collection_cap(monkeypatch, tmp_path):
    """The live retrieval cap bounds raw slots, including fileless chunks."""
    import json

    from app.api.deps import get_current_active_user, get_rag_engine
    from app.main import app

    chunks = [
        {"id": "a-first", "text": "first A", "file_id": "A", "metadata": {}, "_distance": 0.1},
        {"id": "no-file", "text": "fileless", "metadata": {}, "_distance": 0.1},
        {"id": "b", "text": "B", "file_id": "B", "metadata": {}, "_distance": 0.1},
        {"id": "c", "text": "C", "file_id": "C", "metadata": {}, "_distance": 0.1},
    ]

    class _RecordingVectorStore(_PassThroughVectorStore):
        def __init__(self, results):
            super().__init__(results)
            self.search_limits = []

        async def search(
            self,
            embedding,
            limit=10,
            filter_expr=None,
            vault_id=None,
            query_text=None,
            hybrid=False,
            **kwargs,
        ):
            self.search_limits.append(limit)
            return await super().search(
                embedding,
                limit=limit,
                filter_expr=filter_expr,
                vault_id=vault_id,
                query_text=query_text,
                hybrid=hybrid,
                **kwargs,
            )

    vector_store = _RecordingVectorStore(chunks)
    engine = RAGEngine(
        embedding_service=_FakeEmbeddingService([0.1, 0.2]),
        vector_store=vector_store,
        memory_store=_NoopMemoryStore(),
        llm_client=_FakeLLMClient("answer"),
    )
    engine.retrieval_top_k = 3
    engine.retrieval_window = 0
    engine.reranking_enabled = False
    engine._get_indexed_file_ids = _no_indexed_file_ids

    monkeypatch.setattr(settings, "eval_enabled", True)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setitem(app.dependency_overrides, get_rag_engine, lambda: engine)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_active_user,
        lambda: {"id": 1, "username": "eval-admin", "role": "admin", "is_active": True},
    )

    with patch.object(settings, "query_transformation_enabled", False):
        outcome = await engine.retrieve_eval_results("rank files", top_k=200)
        legacy_ids = await engine.query_retrieve_only("rank files", top_k=200)

        with patch(
            "app.services.eval_adapter._get_release_id",
            return_value="test-eval",
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                response = await client.post(
                    "/api/eval/live",
                    json={
                        "benchmark": [
                            {
                                "id": "short-ranked-list",
                                "query": "rank files",
                                "relevant_ids": ["A", "B", "B"],
                            }
                        ],
                        "top_k": 200,
                    },
                )

    assert vector_store.search_limits == [3, 3, 3]
    assert outcome.file_rank_slots == ("A", None, "B")
    assert outcome.retrieved_ids == ["A", "B"]
    assert legacy_ids == ["A", "B"]

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["top_k"] == 200
    assert result["metric_version"] == "file-rank-v2"
    assert result["persisted"] is True
    query_metrics = result["query_metrics"][0]
    assert query_metrics["effective_top_k"] == 3
    assert query_metrics["recall_at_k"] == pytest.approx(1.0)
    assert query_metrics["ndcg_at_k"] == pytest.approx(0.919720789, abs=1e-6)
    report_path = tmp_path / "eval-runs" / f"runs-{result['run_id']}.json"
    stored = json.loads(report_path.read_text(encoding="utf-8"))
    assert stored["metric_version"] == result["metric_version"]
    assert stored["top_k"] == result["top_k"]
    assert stored["query_metrics"] == result["query_metrics"]


async def test_eval_depth_distinguishes_legacy_empty_and_unavailable():
    legacy = MagicMock(retrieved_ids=["A"], artifact_ids=[], status="ok")
    engine = MagicMock()
    engine.retrieve_eval_results = AsyncMock(
        side_effect=[legacy, RetrievalOutcome(), RetrievalOutcome(status="unavailable")]
    )
    adapter = LiveEvalAdapter(top_k=2)
    adapter._persist_run = AsyncMock()
    benchmark = [
        BenchmarkItem(id=status, query=status, relevant_ids=["A", "A", "B"])
        for status in ("legacy", "empty", "unavailable")
    ]

    with patch("app.services.eval_adapter._get_release_id", return_value="test-eval"):
        result = await adapter.run_live(benchmark, engine)

    assert [query.effective_top_k for query in result.query_metrics] == [1, 0, None]
    assert result.query_metrics[0].recall_at_k == pytest.approx(0.5)
    assert result.query_metrics[0].ndcg_at_k == pytest.approx(0.613147193)
