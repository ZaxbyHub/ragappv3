"""Issue #1343 AC3: the live eval runner attributes a retrieval regression
to the evidence-ledger stage where a candidate run first diverges from a
stored baseline run.

The engine is a real ``RAGEngine`` (embedding, vector store, reranker and
visibility lookups are fakes), so every ledger stage is recorded by the real
``_execute_retrieval`` / ``exclude_superseded`` / ``filter_relevant`` code
through the ledger ``LiveEvalAdapter.run_live`` binds per query.
"""

import json
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import httpx
import pytest

from app.config import settings
from app.services.eval_adapter import BenchmarkItem, LiveEvalAdapter
from app.services.evidence_trace import EvidenceLedger, first_divergence
from app.services.rag_engine import RAGEngine

QUERY = "approval limit"
# The reranker scores every chunk; file 2's chunk is the regression target.
CHUNKS = [
    {"id": "1_c0", "text": "one", "file_id": "1", "metadata": {}, "_distance": 0.1},
    {"id": "2_c0", "text": "two", "file_id": "2", "metadata": {}, "_distance": 0.1},
    {"id": "3_c0", "text": "three", "file_id": "3", "metadata": {}, "_distance": 0.1},
]
EVAL_STAGES = [
    "search",
    "rerank",
    "token_pack",
    "top_k_cap",
    "supersession",
    "visibility",
    "threshold",
    "group_dedup",
]


@pytest.fixture(autouse=True)
def _patch_ssrf():
    with patch("app.services.embeddings.assert_url_safe"), patch(
        "app.services.llm_client.assert_url_safe"
    ):
        yield


class _FakeEmbeddingService:
    async def embed_single(self, text: str) -> List[float]:
        return [0.1, 0.2]

    async def embed_passage(self, text: str) -> List[float]:
        return [0.1, 0.2]


class _FakeLLMClient:
    async def chat_completion(self, messages, **kwargs) -> str:
        return "answer"


class _NoopMemoryStore:
    def detect_memory_intent(self, text):
        return None

    def search_memories(self, query, limit=5, vault_id=None, include_global=False):
        return []


class _VectorStore:
    async def search(self, embedding, limit: int = 10, **kwargs):
        return [dict(chunk) for chunk in CHUNKS[:limit]]

    async def get_chunks_by_uid(self, chunk_uids):
        return []

    def get_fts_exceptions(self) -> int:
        return 0


class _KeepAllReranker:
    async def rerank(self, query=None, chunks=None, top_n=None):
        return [{**chunk, "_rerank_score": 0.9} for chunk in (chunks or [])], True


def _engine(
    *, indexed: Optional[set] = None, superseded: Optional[set] = None
) -> RAGEngine:
    engine = RAGEngine(
        embedding_service=_FakeEmbeddingService(),
        vector_store=_VectorStore(),
        memory_store=_NoopMemoryStore(),
        llm_client=_FakeLLMClient(),
    )
    engine.retrieval_window = 0
    engine.reranking_enabled = True
    engine.reranking_service = _KeepAllReranker()
    engine._get_indexed_file_ids = lambda vault_id=None: (
        set(indexed) if indexed is not None else {"1", "2", "3"}
    )
    engine._get_superseded_file_ids = lambda vault_id=None: set(superseded or ())
    return engine


@pytest.fixture
def eval_env(monkeypatch, tmp_path):
    from app.api.deps import get_current_active_user, get_rag_engine
    from app.main import app

    holder: Dict[str, Any] = {}
    monkeypatch.setattr(settings, "eval_enabled", True)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "query_transformation_enabled", False)
    monkeypatch.setitem(app.dependency_overrides, get_rag_engine, lambda: holder["engine"])
    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_active_user,
        lambda: {"id": 1, "username": "eval-admin", "role": "admin", "is_active": True},
    )
    with patch("app.services.eval_adapter._get_release_id", return_value="test-eval"):
        yield app, holder, tmp_path / "eval-runs"


async def _post(app, body: Dict[str, Any]) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        return await client.post("/api/eval/live", json=body)


def _benchmark() -> List[Dict[str, Any]]:
    return [
        {"id": "lost", "query": QUERY, "relevant_ids": ["2"]},
        {"id": "kept", "query": QUERY, "relevant_ids": ["1"]},
    ]


# ---------------------------------------------------------------------------
# (a) ledger serialization round-trip and first_divergence
# ---------------------------------------------------------------------------


def _sample_ledger() -> EvidenceLedger:
    ledger = EvidenceLedger()
    ledger.record("search", [("1_a", "1"), ("2_a", "2"), ("", "9"), ("", "9")])
    ledger.record("rerank", [("2_a", "2"), ("1_a", "1")])
    ledger.record("supersession", [])
    ledger.scope_file_ids = {"1", "2", "4"}
    ledger.indexed_file_ids = {"1", "2", "4"}
    ledger.labels = {"S1": "2_a"}
    ledger.revisions = {"2_a": {"file_hash": "abc", "chunk_hash8": None}}
    child = ledger.child("sub_0")
    child.record("search", [("1_a", "1")])
    child.gate = "search_error"
    return ledger


def test_ledger_from_dict_round_trips_to_dict():
    payload = _sample_ledger().to_dict()
    rebuilt = EvidenceLedger.from_dict(json.loads(json.dumps(payload)))

    assert rebuilt.to_dict() == payload
    assert list(rebuilt.stages) == ["search", "rerank", "supersession"]
    assert rebuilt.stages["search"][2:] == [("", "9"), ("", "9")]
    assert rebuilt.indexed_file_ids == {"1", "2", "4"}
    assert rebuilt.children["sub_0"].gate == "search_error"
    # Membership indexes are rebuilt, so the rebuilt ledger answers queries.
    assert rebuilt.first_omission(file_id="1") == "supersession"
    assert rebuilt.first_omission(file_id="4") == "search_cutoff"
    assert rebuilt.first_omission(file_id="3") == "scope"


def test_first_divergence_names_the_first_differing_stage():
    reference = EvidenceLedger()
    reference.record("search", [("1_a", "1"), ("2_a", "2")])
    reference.record("rerank", [("1_a", "1"), ("2_a", "2")])
    reference.record("visibility", [("1_a", "1"), ("2_a", "2")])
    other = EvidenceLedger()
    other.record("search", [("1_a", "1"), ("2_a", "2")])
    other.record("rerank", [("1_a", "1"), ("2_a", "2")])
    other.record("visibility", [("1_a", "1")])

    assert first_divergence(reference, other, file_id="2") == "visibility"
    assert first_divergence(reference, other, chunk_id="2_a") == "visibility"
    assert first_divergence(reference, other, file_id="1") is None
    # A stage recorded on one side only is not applicable.
    other.record("token_pack", [])
    assert first_divergence(reference, other, file_id="1") is None
    other.gate = "maintenance"
    assert first_divergence(reference, other, file_id="1") == "maintenance"


def test_first_divergence_attributes_merge_stage_to_child_stage():
    reference = EvidenceLedger()
    reference.record("search", [("2_a", "2")])
    reference.record("subquery_fuse", [("2_a", "2")])
    other = EvidenceLedger()
    other.record("search", [("2_a", "2")])
    child = other.child("sub_0")
    child.record("search", [("2_a", "2")])
    child.record("rerank", [])
    other.record("subquery_fuse", [])

    assert first_divergence(reference, other, file_id="2") == "rerank"
    assert first_divergence(other, reference, file_id="2") == "rerank"


# ---------------------------------------------------------------------------
# (b) run_live persists one ledger per query
# ---------------------------------------------------------------------------


async def test_run_live_persists_a_ledger_per_query(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "query_transformation_enabled", False)
    engine = _engine(indexed={"1", "3"})
    benchmark = [
        BenchmarkItem(id="q1", query=QUERY, relevant_ids=["1"]),
        BenchmarkItem(id="q2", query="other", relevant_ids=["2"]),
    ]

    with patch("app.services.eval_adapter._get_release_id", return_value="test-eval"):
        result = await LiveEvalAdapter(top_k=5).run_live(benchmark, engine)

    for query in result.query_metrics:
        evidence = query.evidence
        assert list(evidence["stages"]) == EVAL_STAGES
        assert [e["file_id"] for e in evidence["stages"]["rerank"]] == ["1", "2", "3"]
        assert [e["file_id"] for e in evidence["stages"]["visibility"]] == ["1", "3"]
        assert evidence["indexed_file_ids"] == ["1", "3"]
        assert evidence["omissions"]["2_c0"] == "visibility"
        assert query.retrieved_ids == ["1", "3"]
    # Each query gets its own ledger (not one shared, accumulating ledger).
    assert len(result.query_metrics[1].evidence["stages"]["search"]) == 3

    report = json.loads(
        (tmp_path / "eval-runs" / f"runs-{result.run_id}.json").read_text("utf-8")
    )
    jsonl = json.loads((tmp_path / "eval-runs" / "runs.jsonl").read_text("utf-8"))
    for stored in (report, jsonl):
        assert [q["evidence"] for q in stored["query_metrics"]] == [
            q.evidence for q in result.query_metrics
        ]
        assert [q["retrieved_ids"] for q in stored["query_metrics"]] == [["1", "3"]] * 2


async def test_run_live_marks_an_outage_with_the_search_error_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    engine = _engine()

    async def _fail(query):
        raise RuntimeError("embedding service down")

    engine._build_query_embeddings = _fail
    with patch("app.services.eval_adapter._get_release_id", return_value="test-eval"):
        result = await LiveEvalAdapter(top_k=5).run_live(
            [BenchmarkItem(id="q1", query=QUERY, relevant_ids=["1"])], engine
        )

    assert result.query_metrics[0].status == "unavailable"
    assert result.query_metrics[0].evidence["gate"] == "search_error"


# ---------------------------------------------------------------------------
# (c) POST /eval/live attributes a controlled regression to its stage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "candidate_engine, stage",
    [
        (lambda: _engine(superseded={"2"}), "supersession"),
        (lambda: _engine(indexed={"1", "3"}), "visibility"),
    ],
    ids=["supersession", "visibility"],
)
async def test_live_eval_attributes_regression_to_stage(eval_env, candidate_engine, stage):
    app, holder, runs_dir = eval_env
    holder["engine"] = _engine()
    baseline = await _post(app, {"benchmark": _benchmark()})
    assert baseline.status_code == 200, baseline.text
    baseline_id = baseline.json()["run_id"]
    stored = json.loads((runs_dir / f"runs-{baseline_id}.json").read_text("utf-8"))
    base_lost = stored["query_metrics"][0]
    assert base_lost["retrieved_ids"] == ["1", "2", "3"]
    assert "2" in [e["file_id"] for e in base_lost["evidence"]["stages"]["rerank"]]
    assert "divergence" not in base_lost

    holder["engine"] = candidate_engine()
    response = await _post(
        app, {"benchmark": _benchmark(), "baseline_run_id": baseline_id}
    )

    assert response.status_code == 200, response.text
    metrics = {q["query_id"]: q for q in response.json()["query_metrics"]}
    assert metrics["lost"]["divergence"] == [{"file_id": "2", "stage": stage}]
    assert metrics["lost"]["recall_at_k"] == 0.0
    # File 1 is still retrieved: no regression to attribute.
    assert metrics["kept"]["divergence"] == []


# ---------------------------------------------------------------------------
# (d) baseline_run_id validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "run_id",
    ["../runs", "..%2Fx", "/etc/passwd", "ABCDEF12", "abc", "deadbeef0", "", "dead/eef"],
)
async def test_live_eval_rejects_malformed_baseline_id(eval_env, run_id):
    app, holder, runs_dir = eval_env
    holder["engine"] = _engine()

    response = await _post(app, {"benchmark": _benchmark(), "baseline_run_id": run_id})

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid baseline_run_id"
    # Rejected before any retrieval ran: nothing was persisted.
    assert not runs_dir.exists() or not any(runs_dir.iterdir())


async def test_live_eval_unknown_baseline_id_is_404(eval_env):
    app, holder, runs_dir = eval_env
    holder["engine"] = _engine()

    response = await _post(app, {"benchmark": _benchmark(), "baseline_run_id": "deadbeef"})

    assert response.status_code == 404
    assert response.json()["detail"] == "Baseline run not found"
    assert not any(runs_dir.iterdir())


async def test_live_eval_rejects_baseline_from_another_vault(eval_env):
    app, holder, runs_dir = eval_env
    holder["engine"] = _engine()
    baseline = await _post(app, {"benchmark": _benchmark(), "vault_id": 1})
    assert baseline.status_code == 200, baseline.text
    baseline_id = baseline.json()["run_id"]
    stored = json.loads((runs_dir / f"runs-{baseline_id}.json").read_text("utf-8"))
    assert stored["vault_id"] == 1
    before = sorted(p.name for p in runs_dir.iterdir())

    for other in ({"vault_id": 2}, {}):
        response = await _post(
            app, {"benchmark": _benchmark(), "baseline_run_id": baseline_id, **other}
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Baseline run used a different vault_id"
    # Rejected before any retrieval ran: nothing new was persisted.
    assert sorted(p.name for p in runs_dir.iterdir()) == before

    same = await _post(
        app, {"benchmark": _benchmark(), "baseline_run_id": baseline_id, "vault_id": 1}
    )
    assert same.status_code == 200, same.text
    assert {q["query_id"]: q["divergence"] for q in same.json()["query_metrics"]} == {
        "lost": [],
        "kept": [],
    }


# ---------------------------------------------------------------------------
# (e) a baseline recorded before ledgers existed
# ---------------------------------------------------------------------------


async def test_live_eval_old_baseline_without_ledgers_gives_null_divergence(eval_env):
    app, holder, runs_dir = eval_env
    holder["engine"] = _engine(superseded={"2"})
    runs_dir.mkdir(parents=True, exist_ok=True)
    old = {
        "run_id": "0a1b2c3d",
        "environment": {
            key: "x" for key in ("code_hash", "model_hash", "config_hash", "corpus_hash")
        },
        "metrics": {"mrr_mean": 1.0},
        "metric_version": "file-rank-v2",
        "query_metrics": [
            {"query_id": "lost", "recall_at_k": 1.0, "mrr": 1.0, "ndcg_at_k": 1.0,
             "artifact_ids": [], "status": "ok", "effective_top_k": 3},
        ],
    }
    (runs_dir / "runs-0a1b2c3d.json").write_text(json.dumps(old), "utf-8")

    response = await _post(
        app, {"benchmark": _benchmark(), "baseline_run_id": "0a1b2c3d"}
    )

    assert response.status_code == 200, response.text
    metrics = {q["query_id"]: q for q in response.json()["query_metrics"]}
    assert metrics["lost"]["divergence"] is None
    # "kept" is not in the old baseline at all.
    assert metrics["kept"]["divergence"] is None
    # The candidate itself still carries its ledger.
    assert metrics["lost"]["evidence"]["omissions"]["2_c0"] == "supersession"
