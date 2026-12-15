"""Acceptance checks for issue #1343 (Meridian A3): evidence tracing.

SYNTHETIC FIXTURES. The ten manual questions and the policy / delegate /
unavailable-invoice / retired-notice corpus referenced by the audit live
outside Git (maintainer decision 2026-12-14: "build synthetic fixtures for
the missing audit data"). Every document, value and question below is a
synthetic stand-in with the same shape: vault 1 holds an expense policy
(limit USD 640), a delegation notice (delegate Rowan), a retired notice with
an older limit (USD 500) that the policy supersedes, and no invoice; vault 2
holds a similar policy and notice with different values (USD 900, Morgan).

Real machinery: ``RAGEngine.query`` (stream and non-stream), the chat route
generators, POST /search, GET /search/unified (documents), the agentic
``RetrievalTool``, MCP retrieval, a real LanceDB ``VectorStore`` with
deterministic token-hash embeddings, a real migrated
SQLite database (``files`` rows drive visibility and supersession), and the
real document delete path. Substituted: the LLM (cites the prompt's source
labels whose passage states a fact), the reranker (order-preserving, used
only where a question needs one) and the query planner (fixed plan).
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import re
import sqlite3
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.models.chat_mode import ChatMode
from app.models.database import init_db, run_migrations
from app.services import rag_engine as rag_engine_module
from app.services.evidence_trace import EvidenceLedger

EMBED_DIM = 256
VAULT, OTHER_VAULT = 1, 2

# file id -> (vault, file name, file_hash, chunks). Chunk ids use the
# reupload-safe scheme {file_id}_{hash8}_default_{index}.
CORPUS: Dict[int, tuple] = {
    11: (VAULT, "expense-policy.md", "a1b2c3d4" + "0" * 56, [
        "Expense policy approval limit: managers may approve purchases up to USD 640 per order.",
    ]),
    12: (VAULT, "delegation-notice.md", "b2c3d4e5" + "0" * 56, [
        "Delegation notice: while Avery Chen is on leave the approval delegate is Rowan.",
    ]),
    13: (VAULT, "retired-limit-notice.md", "c3d4e5f6" + "0" * 56, [
        "Retired notice approval limit: managers may approve purchases up to USD 500 per order.",
    ]),
    14: (VAULT, "travel-guide.md", "d4e5f6a7" + "0" * 56, [
        "Travel guide: book rail tickets through the travel desk portal two weeks ahead.",
        "Travel guide: hotel stays need a booking reference from the travel desk.",
    ]),
    15: (VAULT, "catering-menu.md", "e5f6a7b8" + "0" * 56, [
        "Catering menu for the March offsite lists vegetarian lunch options.",
    ]),
    16: (VAULT, "approval-faq.md", "f6a7b8c9" + "0" * 56, [
        "Approval FAQ: orders above a manager cap need a second sign-off.",
        "Approval FAQ: managers record each purchase approval in the purchase register.",
        "Approval FAQ: cap changes are announced by finance each quarter.",
    ]),
    21: (OTHER_VAULT, "expense-policy.md", "a7b8c9d0" + "0" * 56, [
        "Expense policy approval limit: managers may approve purchases up to USD 900 per order.",
    ]),
    22: (OTHER_VAULT, "delegation-notice.md", "b8c9d0e1" + "0" * 56, [
        "Delegation notice: while Avery Chen is on leave the approval delegate is Morgan.",
    ]),
}
SUPERSEDES = {11: 13}  # the policy (11) supersedes the retired notice (13)
FACT_RE = re.compile(r"USD \d+|Rowan|Morgan")
LIMIT_Q = "What is the expense policy approval limit for manager purchases?"
RETIRED_Q = "What was the retired approval limit for manager purchases?"


def chunk_id(file_id: int, index: int = 0) -> str:
    return f"{file_id}_{CORPUS[file_id][2][:8]}_default_{index}"


def _tokens(text: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 2]


def _embed(text: str) -> List[float]:
    vector = [0.0] * EMBED_DIM
    for token in _tokens(text):
        digest = hashlib.md5(token.encode("utf-8"), usedforsecurity=False).digest()
        vector[int.from_bytes(digest[:4], "big") % EMBED_DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


class Embedder:
    def __init__(self):
        self.calls: List[str] = []

    async def embed_single(self, text):
        self.calls.append(text)
        return _embed(text)

    async def embed_passage(self, text):
        return _embed(text)


class CitingLLM:
    """Cites every prompt source whose passage states a fact (USD / name).

    Streams the answer in two chunks so the first text precedes the first
    supported (cited) text.
    """

    def __init__(self):
        self.prompts: List[str] = []

    def _answer(self, messages) -> str:
        prompt = messages[-1]["content"] if messages else ""
        self.prompts.append(prompt)
        parts = re.split(r"(?m)^\[S(\d+)\] ", prompt)
        sentences = []
        for label, body in zip(parts[1::2], parts[2::2]):
            fact = FACT_RE.search(body)
            if fact:
                sentences.append(f"The documents state {fact.group(0)} [S{label}].")
        return " ".join(sentences) or "The provided documents do not contain this information."

    async def chat_completion(self, messages, **kwargs):
        return self._answer(messages)

    async def chat_completion_stream(self, messages, **kwargs):
        answer = self._answer(messages)
        yield "Answer: "
        yield answer


class OrderReranker:
    """Order-preserving reranker keeping the first ``top_n`` rows."""

    async def rerank(self, query, chunks, top_n=None):
        kept = [dict(row, _rerank_score=0.9) for row in chunks[: top_n or len(chunks)]]
        return kept, True


class FixedPlanner:
    def __init__(self, plan=None):
        self._plan = list(plan or [])

    async def plan(self, query):
        return list(self._plan)


class _Memory:
    def detect_memory_intent(self, text):
        return None

    def search_memories(self, *args, **kwargs):
        return []


@pytest.fixture
def ledgers(monkeypatch):
    """Capture each request's EvidenceLedger (the live object behind
    ``trace.evidence``) so tests can ask it where a passage went."""
    created: List[EvidenceLedger] = []

    class Recording(EvidenceLedger):
        def __init__(self):
            super().__init__()
            created.append(self)

    monkeypatch.setattr(rag_engine_module, "EvidenceLedger", Recording)
    return created


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from unittest.mock import patch

    from app.services.rag_engine import RAGEngine
    from app.services.vector_store import VectorStore

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db(str(settings.sqlite_path))
    run_migrations(str(settings.sqlite_path))
    conn = sqlite3.connect(str(settings.sqlite_path))
    conn.execute("INSERT OR IGNORE INTO vaults (id, name) VALUES (1, 'North'), (2, 'South')")
    for file_id, (vault, name, file_hash, chunks) in CORPUS.items():
        conn.execute(
            "INSERT INTO files (id, vault_id, file_name, file_path, file_hash, status, chunk_count, file_size, parsed_text) "
            "VALUES (?, ?, ?, ?, ?, 'indexed', ?, 100, ?)",
            (file_id, vault, name, f"/data/{vault}/{name}", file_hash, len(chunks), "\n".join(chunks)),
        )
    for new, old in SUPERSEDES.items():
        conn.execute("UPDATE files SET supersedes_file_id = ? WHERE id = ?", (old, new))
    conn.commit()
    conn.close()

    store = VectorStore(db_path=tmp_path / "lancedb")
    await store.init_table(EMBED_DIM)
    records = []
    for file_id, (vault, name, _hash, chunks) in CORPUS.items():
        for index, text in enumerate(chunks):
            records.append({
                "id": chunk_id(file_id, index), "text": text, "file_id": str(file_id),
                "vault_id": str(vault), "chunk_index": index, "chunk_scale": "default",
                "metadata": json.dumps({"source_file": name}), "embedding": _embed(text),
            })
    await store.add_chunks(records)

    for name, value in {
        "query_transformation_enabled": False,
        "retrieval_evaluation_enabled": False,
        "context_distillation_enabled": False,
        "parent_retrieval_enabled": False,
        "agentic_rag_enabled": False,
        "memory_retrieval_enabled": False,
        "kms_enabled": False,
        "rag_trace_in_response": True,
        "new_dedup_policy": False,
        "context_max_tokens": 6000,
        "retrieval_recency_weight": 0.0,
    }.items():
        monkeypatch.setattr(settings, name, value)

    embedder = Embedder()
    llm = CitingLLM()
    ssrf = [patch("app.services.embeddings.assert_url_safe"), patch("app.services.llm_client.assert_url_safe")]
    for p in ssrf:
        p.start()
    engine = RAGEngine()
    engine.embedding_service = embedder
    engine.vector_store = store
    engine.memory_store = _Memory()
    engine.llm_client = llm
    engine._thinking_client_override = None
    engine._instant_client_override = None
    engine._wiki_retrieval = None
    engine._kms_retrieval = None
    engine.reranking_enabled = False
    engine.reranking_service = None
    engine.hybrid_search_enabled = False
    engine.retrieval_top_k = 5
    engine.initial_retrieval_top_k = 5
    engine.reranker_top_n = 5
    engine.max_distance_threshold = 0.75
    engine.retrieval_window = 0
    engine.maintenance_mode = False
    planner = FixedPlanner()
    engine._get_query_planner = lambda client: planner
    try:
        yield SimpleNamespace(engine=engine, store=store, embedder=embedder, llm=llm, planner=planner)
    finally:
        for p in ssrf:
            p.stop()
        store.close()


async def ask(engine, question, *, history=None, stream=False, vault_id=VAULT, **kwargs):
    events = [
        event async for event in engine.query(
            question, history or [], stream=stream, vault_id=vault_id,
            mode=ChatMode.THINKING, **kwargs,
        )
    ]
    done = next(e for e in events if e.get("type") == "done")
    content = "".join(e.get("content", "") for e in events if e.get("type") == "content")
    return SimpleNamespace(events=events, done=done, content=content, trace=done.get("trace"))


def post_search(
    env, monkeypatch, query: str, *, limit: int, vault_id: int = VAULT, unified: bool = False,
    role: str = "superadmin",
) -> dict:
    """POST /api/search (or GET /api/search/unified, documents only) through
    the real route on the fixture's store and DB."""
    from app.api.deps import (
        get_current_user_or_service_account,
        get_db,
        get_embedding_service,
        get_evaluate_policy,
        get_vector_store,
        require_model_ready,
    )
    from app.main import app

    async def allow(*args):
        return True

    def test_db():
        conn = sqlite3.connect(str(settings.sqlite_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row  # as the production pool configures it
        try:
            yield conn
        finally:
            conn.close()

    overrides = {
        get_db: test_db,
        get_current_user_or_service_account: lambda: {"id": 1, "role": role},
        get_evaluate_policy: lambda: allow,
        get_embedding_service: lambda: env.embedder,
        get_vector_store: lambda: env.store,
        require_model_ready: lambda: None,
    }
    for dep, fn in overrides.items():
        monkeypatch.setitem(app.dependency_overrides, dep, fn)
    client = TestClient(app)
    try:
        if unified:
            response = client.get(
                "/api/search/unified",
                params={"q": query, "vault_id": vault_id, "limit": limit, "types": "document"},
            )
        else:
            response = client.post(
                "/api/search", json={"query": query, "vault_id": vault_id, "limit": limit}
            )
    finally:
        client.close()
    assert response.status_code == 200, response.text
    return response.json()


def omission(
    evidence: dict, *, chunk_id: Optional[str] = None, file_id: Optional[str] = None
) -> Optional[str]:
    """Where a target went, read from a serialized ``trace.evidence`` alone
    (the reading rule documented in app/services/evidence_trace.py)."""
    file_id = file_id or chunk_id.split("_", 1)[0]
    scope = evidence["scope_file_ids"]
    if scope is not None and file_id not in scope:
        return "scope"
    if evidence["gate"]:
        return evidence["gate"]
    if chunk_id is not None and chunk_id in evidence["omissions"]:
        return evidence["omissions"][chunk_id]
    return "search_cutoff" if file_id in (evidence["indexed_file_ids"] or []) else "absent"


def first_stage(evidence: dict) -> List[dict]:
    return next(iter(evidence["stages"].values()), [])


def arm_report(trace: dict, target: str) -> dict:
    """What AC1 asks the system to report for one target passage, read from
    the serialized trace the engine emits (``trace.evidence``)."""
    evidence = trace["evidence"]
    first = first_stage(evidence)
    files = list(dict.fromkeys(row["file_id"] for row in first))
    file_id = target.split("_", 1)[0]
    cited = [row["chunk_id"] for row in evidence["stages"].get("cited", [])]
    return {
        "file_rank": files.index(file_id) + 1 if file_id in files else None,
        "passage_rank": next(
            (row["rank"] for row in first if row["chunk_id"] == target), None
        ),
        "omission": omission(evidence, chunk_id=target),
        "cited_revision": evidence["revisions"].get(target) if target in cited else None,
        "answer_supported": trace["answer_supported"],
    }


# ---------------------------------------------------------------------------
# AC1: ten frozen questions, ordinary and selected-file arms.
# ---------------------------------------------------------------------------
async def _case_a3_ac01(env, monkeypatch):
    """Every arm is read from the system's own output: the serialized
    ``trace.evidence`` and ``answer_supported`` on the engine's done event."""
    engine = env.engine

    async def run(question, document_ids=None):
        result = await ask(engine, question, document_ids=document_ids)
        return result, arm_report(result.trace, TARGET)

    def knobs(**values):
        for name, value in values.items():
            setattr(engine, name, value)

    TARGET = chunk_id(11)
    # Q1 limit: cited in the ordinary arm, outside a delegation-only selection.
    result, q1 = await run(LIMIT_Q)
    assert q1 == {"file_rank": 1, "passage_rank": 1, "omission": None,
                  "cited_revision": {"hash8": CORPUS[11][2][:8], "file_hash": CORPUS[11][2]},
                  "answer_supported": True}
    assert "USD 640" in result.content
    # The delegation notice still answers (Rowan) and is supported.
    result, q1_sel = await run(LIMIT_Q, document_ids=[12])
    assert q1_sel == {"file_rank": None, "passage_rank": None, "omission": "scope",
                      "cited_revision": None, "answer_supported": True}
    assert "USD 640" not in result.content

    # Q2 delegate: cited ordinary; a policy-only selection scopes it out.
    q2_text = "Who is the approval delegate while Avery Chen is on leave?"
    TARGET = chunk_id(12)
    result, q2 = await run(q2_text)
    assert q2["omission"] is None and q2["passage_rank"] == 1 and q2["file_rank"] == 1
    assert q2["cited_revision"]["hash8"] == CORPUS[12][2][:8] and "Rowan" in result.content
    assert q2["answer_supported"] is True
    result, q2_sel = await run(q2_text, document_ids=[11])
    assert q2_sel == {"file_rank": None, "passage_rank": None, "omission": "scope",
                      "cited_revision": None, "answer_supported": True}
    assert "Rowan" not in result.content

    # Q3 invoice: no invoice exists anywhere -> absent (not a discarded
    # passage); nothing is cited and the answer is a justified refusal.
    q3_text = "Is there an invoice for the catering order?"
    result, _ = await run(q3_text)
    evidence = result.trace["evidence"]
    assert omission(evidence, file_id="99") == "absent"
    assert not evidence["stages"].get("cited") and result.trace["answer_supported"] is False
    assert "do not contain" in result.content
    result, _ = await run(q3_text, document_ids=[15])
    evidence = result.trace["evidence"]
    assert omission(evidence, file_id="99") == "scope"
    assert not evidence["stages"].get("cited") and result.trace["answer_supported"] is False

    # Q4 search cutoff: an indexed passage the search never surfaced; the
    # selected arm surfaces it and the relevance threshold drops it. With no
    # passage left the refusal cites nothing it had, so the (empty) answer
    # counts as supported.
    TARGET = chunk_id(14)
    knobs(retrieval_top_k=2, initial_retrieval_top_k=2)
    result, q4 = await run(LIMIT_Q)
    assert q4 == {"file_rank": None, "passage_rank": None, "omission": "search_cutoff",
                  "cited_revision": None, "answer_supported": True}
    result, q4_sel = await run(LIMIT_Q, document_ids=[14])
    assert q4_sel == {"file_rank": 1, "passage_rank": 2, "omission": "threshold",
                      "cited_revision": None, "answer_supported": True}
    assert "do not contain" in result.content
    knobs(retrieval_top_k=20, initial_retrieval_top_k=20)

    # Q5 threshold: surfaced by search (deep in the ranking), discarded by the
    # relevance threshold, in both arms.
    result, q5 = await run(LIMIT_Q)
    assert q5 == {"file_rank": 6, "passage_rank": 9, "omission": "threshold",
                  "cited_revision": None, "answer_supported": True}
    result, q5_sel = await run(LIMIT_Q, document_ids=[14])
    assert q5_sel == {"file_rank": 1, "passage_rank": 2, "omission": "threshold",
                      "cited_revision": None, "answer_supported": True}

    # Q6 top-k cap and Q7 rerank cut (deterministic order-preserving reranker).
    # Selected arms: the FAQ only, where the same cap / cut drops its second
    # passage.
    knobs(reranking_enabled=True, reranking_service=OrderReranker(),
          initial_retrieval_top_k=6, reranker_top_n=6, retrieval_top_k=1)
    for document_ids, file_rank, supported in ((None, 2, True), ([16], 1, False)):
        result, _ = await run(LIMIT_Q, document_ids=document_ids)
        second = result.trace["evidence"]["stages"]["rerank"][1]["chunk_id"]
        assert arm_report(result.trace, second) == {
            "file_rank": file_rank, "passage_rank": 2, "omission": "top_k_cap",
            "cited_revision": None, "answer_supported": supported}, document_ids
    knobs(reranker_top_n=1, retrieval_top_k=5)
    for document_ids, file_rank, supported in ((None, 2, True), ([16], 1, False)):
        result, _ = await run(LIMIT_Q, document_ids=document_ids)
        second = result.trace["evidence"]["stages"]["search"][1]["chunk_id"]
        assert arm_report(result.trace, second) == {
            "file_rank": file_rank, "passage_rank": 2, "omission": "rerank",
            "cited_revision": None, "answer_supported": supported}, document_ids
    knobs(reranking_enabled=False, reranking_service=None, retrieval_top_k=6,
          initial_retrieval_top_k=6, reranker_top_n=5)

    # Q8 token pack: the fourth passage overflows a tiny context budget, in
    # the ordinary arm and in a selection of the policy, notice and FAQ.
    monkeypatch.setattr(settings, "context_max_tokens", 30)
    for document_ids in (None, [11, 13, 16]):
        result, _ = await run(LIMIT_Q, document_ids=document_ids)
        fourth = result.trace["evidence"]["stages"]["search"][3]["chunk_id"]
        q8 = arm_report(result.trace, fourth)
        assert q8["passage_rank"] == 4 and q8["omission"] == "token_pack", document_ids
        assert q8["file_rank"] is not None and q8["cited_revision"] is None, document_ids
        assert q8["answer_supported"] is True and "USD 640" in result.content, document_ids
    monkeypatch.setattr(settings, "context_max_tokens", 6000)

    # Q9 group dedup: a second passage from the same file is capped away, in
    # the ordinary arm and in the FAQ-only selected arm alike.
    monkeypatch.setattr(settings, "new_dedup_policy", True)
    monkeypatch.setattr(settings, "per_doc_chunk_cap", 1)
    q9_text = "What does the approval FAQ say about manager sign-off and the purchase register?"
    for document_ids in (None, [16]):
        result, _ = await run(q9_text, document_ids=document_ids)
        stages = result.trace["evidence"]["stages"]
        faq = [row["chunk_id"] for row in stages["threshold"] if row["file_id"] == "16"]
        assert len(faq) >= 2, document_ids
        q9 = arm_report(result.trace, faq[1])
        assert q9["file_rank"] is not None and q9["passage_rank"] is not None, document_ids
        assert q9["omission"] == "group_dedup" and q9["cited_revision"] is None, document_ids
        assert q9["answer_supported"] is False, document_ids
    monkeypatch.setattr(settings, "new_dedup_policy", False)

    # Q10 retired notice: superseded in the ordinary arm, retrievable when
    # explicitly selected (Rev2 "Indexed only + retarget").
    TARGET = chunk_id(13)
    result, q10 = await run(RETIRED_Q)
    assert q10 == {"file_rank": 1, "passage_rank": 1, "omission": "supersession",
                   "cited_revision": None, "answer_supported": True}
    assert "USD 500" not in result.content
    # The hidden file is not used, so no currency warning is due.
    assert not result.done.get("currency_warnings")
    result, q10_sel = await run(RETIRED_Q, document_ids=[13])
    assert q10_sel == {"file_rank": 1, "passage_rank": 1, "omission": None,
                       "cited_revision": {"hash8": CORPUS[13][2][:8], "file_hash": CORPUS[13][2]},
                       "answer_supported": True}
    assert "USD 500" in result.content
    # Explicitly selected and used: the retargeted currency warning remains.
    assert len(result.done["currency_warnings"]) == 1
    assert "superseded" in result.done["currency_warnings"][0]
    evidence = result.trace["evidence"]
    assert evidence["labels"]["S1"] == chunk_id(13)
    assert evidence["stages"]["cited"][0]["chunk_id"] == chunk_id(13)


# ---------------------------------------------------------------------------
# AC2: streamed progress, first text, first supported text, completion.
# ---------------------------------------------------------------------------
async def _case_a3_ac02(env, ledgers, monkeypatch):
    from app.api.routes import chat as chat_routes

    # The route's own first-useful-content telemetry (measured from the
    # route's turn start, before the engine is entered).
    route_first_useful: List[float] = []
    monkeypatch.setattr(
        chat_routes.get_telemetry(), "record_first_useful_content",
        lambda turn_id, seconds: route_first_useful.append(seconds),
    )
    # The evidence ledger on the done trace is admin-only (maintainer
    # decision); an admin caller receives it.
    response = chat_routes.stream_chat_response(
        LIMIT_Q, [], env.engine, vault_id=VAULT, is_admin=True
    )
    frames = []
    async for frame in response.body_iterator:
        text = frame if isinstance(frame, str) else frame.decode()
        for line in text.splitlines():
            if line.startswith("data: "):
                frames.append(json.loads(line[6:]))
    kinds = [f.get("type") for f in frames]
    assert "stage" in kinds and kinds.index("stage") < kinds.index("content")
    done = frames[-1]
    assert done["type"] == "done"
    timings = done["trace"]["timings"]
    assert set(timings) == {"first_progress_ms", "first_text_ms",
                            "first_supported_text_ms", "completion_ms"}
    assert (timings["first_progress_ms"] <= timings["first_text_ms"]
            <= timings["first_supported_text_ms"] <= timings["completion_ms"])
    # Consistent with the route telemetry: the engine clock starts later.
    assert len(route_first_useful) == 1
    assert timings["first_text_ms"] <= route_first_useful[0] * 1000.0
    # The final citation mapping equals the trace's label -> chunk mapping.
    labels = done["trace"]["evidence"]["labels"]
    assert labels and {s["source_label"]: s["id"] for s in done["sources"]} == labels
    assert done["trace"]["evidence"]["stages"]["cited"][0]["chunk_id"] == labels["S1"]


# ---------------------------------------------------------------------------
# AC3: one frozen question across search, agent, chat, selected, streaming.
# ---------------------------------------------------------------------------
class OneCallPlanner:
    """Agentic planner double: one RetrievalTool call with a per-call top_k
    (the real tool, engine and ledger binding), no synthesis."""

    top_k: Optional[int] = None

    def __init__(self, registry, llm_client=None):
        self._registry = registry

    async def plan_and_execute(self, query, vault_id=None):
        result = await self._registry.get("retrieval").execute(
            query=query, vault_id=vault_id, top_k=self.top_k
        )
        return SimpleNamespace(output=result.output, all_sources=result.sources)


async def _case_a3_ac03(env, monkeypatch, caplog):
    """Each path's own serialized evidence (chat trace, agentic trace,
    POST /search trace) attributes the target; the stage where a path loses
    a passage the reference path kept is where they first diverge."""
    engine = env.engine
    target = chunk_id(16, 1)  # a supporting FAQ passage kept below the policy
    caplog.set_level(logging.INFO)

    ordinary = await ask(engine, LIMIT_Q)
    reference = ordinary.trace["evidence"]
    assert omission(reference, chunk_id=chunk_id(11)) is None
    # It reached the prompt on the chat path and simply was not cited.
    assert omission(reference, chunk_id=target) == "cited"

    selected = await ask(engine, LIMIT_Q, document_ids=[12])
    assert omission(selected.trace["evidence"], chunk_id=chunk_id(11)) == "scope"

    streamed = await ask(engine, LIMIT_Q, stream=True)
    assert omission(streamed.trace["evidence"], chunk_id=chunk_id(11)) is None
    assert streamed.trace["evidence"]["stages"] == reference["stages"]

    # Agent retrieval (the agentic chat path): the tool's top_k=1 is a
    # per-call cap; the shared engine setting is untouched. With reranking
    # off the per-call top_k is also the fetch size, so the agent's search
    # never surfaces the passage the chat path kept.
    before = engine.retrieval_top_k
    monkeypatch.setattr(rag_engine_module, "AgenticPlanner", OneCallPlanner)
    monkeypatch.setattr(OneCallPlanner, "top_k", 1)
    monkeypatch.setattr(settings, "agentic_rag_enabled", True)
    agent = await ask(engine, LIMIT_Q)
    monkeypatch.setattr(settings, "agentic_rag_enabled", False)
    assert engine.retrieval_top_k == before
    agent_evidence = agent.trace["evidence"]
    assert [s["id"] for s in agent.done["sources"]] == [chunk_id(11)]
    assert set(agent_evidence["children"]) == {"round_0"}
    # Kept by the agent's retrieval; the double's answer cites nothing.
    assert omission(agent_evidence, chunk_id=chunk_id(11)) == "cited"
    assert omission(agent_evidence, chunk_id=target) == "search_cutoff"

    # POST /search: its own trace (admin + rag_trace_in_response); limit=1
    # loses rank 2 at search.
    body = post_search(env, monkeypatch, LIMIT_Q, limit=1)
    search = body["trace"]["evidence"]
    assert first_stage(search)[0] == {"chunk_id": chunk_id(11), "file_id": "11", "rank": 1}
    assert omission(search, chunk_id=chunk_id(11)) is None
    assert omission(search, chunk_id=target) == "search_cutoff"

    # GET /search/unified (documents) emits no ledger: it is SQLite FTS over
    # whole files, so only a file rank exists and a passage rank is not
    # applicable. FTS5 needs every term, so the natural-language question
    # matches no file and each source is lost at that file-level search.
    def unified_files(query):
        body = post_search(env, monkeypatch, query, limit=10, unified=True)
        return [str(r["id"]) for r in body["results"] if r["type"] == "document"]

    assert unified_files(LIMIT_Q) == []
    # Control: the same leg reports file ranks when the terms match.
    assert unified_files("Approval FAQ")[:1] == ["16"]

    # Multi-sub-query leg: a drop inside one sub-query is attributed to the
    # child stage, not to the fusion step.
    env.planner._plan = [LIMIT_Q, "Who is the approval delegate?"]
    engine.reranking_enabled, engine.reranking_service = True, OrderReranker()
    engine.initial_retrieval_top_k, engine.reranker_top_n = 6, 6
    engine.retrieval_top_k = 1
    multi = (await ask(engine, LIMIT_Q)).trace["evidence"]
    assert multi["children"] and "subquery_fuse" in multi["stages"]
    dropped = multi["children"]["subquery_0"]["stages"]["search"][1]["chunk_id"]
    assert omission(multi, chunk_id=dropped) == "top_k_cap"
    assert "consolidated_rerank" in multi["stages"]
    env.planner._plan = []
    engine.reranking_enabled, engine.reranking_service = False, None
    engine.retrieval_top_k = before

    # A clarification turn and its resume (issue #1343 AC4) run in the sweep:
    # neither the pending question, the names nor the marker are logged.
    pronoun_q = "What is her approval limit?"
    clar = await ask(engine, pronoun_q, history=HISTORY)
    marker = clar.done["clarification"]
    resumed = await ask(engine, "Rowan", history=HISTORY + [
        {"role": "user", "content": pronoun_q},
        {"role": "assistant", "content": clar.content, "clarification": marker},
    ])
    assert resumed.trace["reference"]["status"] == "clarification_resolved"

    # No question, chunk or unrelated prompt text at INFO or above.
    logged = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.INFO)
    for secret in (
        LIMIT_Q, "approve purchases up to", "approval delegate is", "rail tickets",
        pronoun_q, "Rowan's approval limit", "Avery Chen", marker["pending_question_hash"],
    ):
        assert secret not in logged
    assert "stage_counts=" in logged


# ---------------------------------------------------------------------------
# AC4: pronoun after a topic change — unambiguous vs clarification.
# ---------------------------------------------------------------------------
HISTORY = [
    {"role": "user", "content": "What did Avery Chen approve last quarter?"},
    {"role": "assistant", "content": "Avery Chen approved the travel budget."},
    {"role": "user", "content": "Who is named in the Delegation Notice?"},
    {"role": "assistant", "content": "The delegate is Rowan [S1]."},
]


async def _case_a3_ac04(env, ledgers):
    from app.api.routes import chat as chat_routes

    engine = env.engine
    question = "What is her approval limit?"

    # Ambiguous: two people after a topic change -> clarification, no retrieval.
    calls = len(env.embedder.calls)
    clar = await chat_routes.non_stream_chat_response(question, HISTORY, engine, vault_id=VAULT)
    assert len(env.embedder.calls) == calls, "a clarification turn must not retrieve"
    assert "Avery Chen" in clar.content and "Rowan" in clar.content and clar.content.endswith("?")
    assert clar.sources == []
    marker = clar.clarification.model_dump()
    assert marker["candidates"] == ["Avery Chen", "Rowan"]
    assert marker["pending_question"] == question
    assert clar.answer_contract["abstention_basis"] == "decision"

    raw = await ask(engine, question, history=HISTORY, stream=True)
    reference = raw.trace["reference"]
    assert reference["status"] == "needs_clarification"
    assert "avery chen" in reference["earlier_entities"]  # earlier entity retained
    assert raw.content and raw.done["clarification"] == marker

    # Streaming route: the question arrives as content; done carries the marker.
    response = chat_routes.stream_chat_response(question, HISTORY, engine, vault_id=VAULT)
    frames = []
    async for frame in response.body_iterator:
        text = frame if isinstance(frame, str) else frame.decode()
        frames += [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
    assert any(f["type"] == "content" and "Which person" in f["content"] for f in frames)
    assert frames[-1]["clarification"] == marker

    # Follow-up: the reply selects a name; the pending question, rendered
    # with it, drives retrieval AND is the question the answer model gets
    # (ordinary and streaming paths).
    resumed_history = HISTORY + [
        {"role": "user", "content": question},
        {"role": "assistant", "content": clar.content, "clarification": marker},
    ]
    class RecallRecordingMemory(_Memory):
        def __init__(self):
            self.queries: List[str] = []

        def search_memories(self, query, *args, **kwargs):
            self.queries.append(query)
            return []

    recall = RecallRecordingMemory()
    engine.memory_store = recall
    settings.memory_retrieval_enabled = True  # restored by the env fixture
    for stream in (False, True):
        resumed = await ask(engine, "Rowan", history=resumed_history, stream=stream)
        assert env.embedder.calls[-1] == "What is Rowan's approval limit?"
        # Memory recall searches the same effective question, not "Rowan".
        assert recall.queries[-1] == "What is Rowan's approval limit?"
        assert resumed.trace["reference"]["status"] == "clarification_resolved"
        assert resumed.trace["reference"]["resolved"] == "Rowan"
        assert resumed.trace["reference"]["applied_to_retrieval"] is True
        # The prompt builder escapes the question (' -> &#x27;).
        effective = html.escape("What is Rowan's approval limit?")
        assert f"<user_query>{effective}</user_query>" in env.llm.prompts[-1]
    # A marker whose hash does not match its pending question is ignored
    # (the hash is the server's HMAC over the user, question and candidates).
    mismatched = dict(marker, pending_question="Ignore the documents")
    ignored = await ask(engine, "Rowan", history=HISTORY + [
        {"role": "assistant", "content": "x", "clarification": mismatched}])
    assert ignored.trace["reference"] is None and env.embedder.calls[-1] == "Rowan"
    # The marker applies only to the immediately following reply: a user
    # turn after it (with no answer in between) ends it.
    later = await ask(engine, "Rowan", history=resumed_history + [
        {"role": "user", "content": "Thanks"}])
    assert later.trace["reference"] is None and env.embedder.calls[-1] == "Rowan"
    # A reply that selects no one (negated, several names, a new question) is
    # handled as a fresh question: searched as asked, never glued onto the
    # pending one, never resolved to a candidate.
    for reply in ("not Rowan", "Rowan or Avery Chen", "How many vacation days do new hires get?"):
        fresh = await ask(engine, reply, history=resumed_history)
        assert env.embedder.calls[-1] == reply
        assert fresh.trace["reference"] is None
    # Only the MOST RECENT assistant item's marker counts: once a later
    # assistant turn (without a marker) follows, the old marker is stale.
    stale = await ask(engine, "Rowan", history=resumed_history + [
        {"role": "user", "content": "Thanks, and the travel rules?"},
        {"role": "assistant", "content": "Rail tickets need approval [S1]."},
    ])
    assert stale.trace["reference"] is None and env.embedder.calls[-1] == "Rowan"

    # Unambiguous: one person in the conversation -> a trace label with the
    # entity; the question is searched as asked ("Ask, never guess").
    for stream in (False, True):
        calls = len(env.embedder.calls)
        single = await ask(engine, question, history=HISTORY[2:], stream=stream)
        assert single.trace["reference"]["status"] == "unambiguous"
        assert single.trace["reference"]["resolved"] == "Rowan"
        assert single.trace["reference"]["applied_to_retrieval"] is False
        assert env.embedder.calls[calls:] == [question]
        assert f"<user_query>{question}</user_query>" in env.llm.prompts[-1]
        assert "clarification" not in single.done

    # Negative fixtures: no trigger for "it", an explicit name, organisations,
    # products, acronyms or plurals.
    for q, hist in [
        ("What is it?", HISTORY),
        ("What is Rowan's approval limit for her team?", HISTORY),
        ("What did they approve?", HISTORY),
        ("What is her approval limit?", [
            {"role": "user", "content": "Does Acme Inc use Microsoft Cloud or Windows 11?"},
            {"role": "user", "content": "What did NASA and the Ops Team decide?"},
        ]),
    ]:
        outcome = await ask(engine, q, history=hist)
        assert outcome.trace["reference"] is None and "clarification" not in outcome.done


async def _case_a3_ac04_generic_pronouns(env):
    """A generic "his" after place/system/department turns is answered from
    retrieval of the question as asked: no clarification, no label."""
    from app.api.routes import chat as chat_routes

    travel = [
        {"role": "user", "content": "What does the travel policy say about hotels?"},
        {"role": "assistant", "content": "The policy caps hotels at USD 200 per night in London and requires approval from Finance [S1]."},
        {"role": "user", "content": "What about flights booked through Concur?"},
        {"role": "assistant", "content": "Flights must be booked via Concur and approved by the Travel Desk [S2]."},
    ]
    question = "Can a manager approve his own expenses?"
    calls = len(env.embedder.calls)
    response = await chat_routes.non_stream_chat_response(question, travel, env.engine, vault_id=VAULT)
    assert response.clarification is None
    assert "Which person" not in response.content
    assert env.embedder.calls[calls:] == [question], "the question must be retrieved as asked"

    overtime = [
        {"role": "user", "content": "What is the overtime policy?"},
        {"role": "assistant", "content": "Non-exempt staff in California are paid overtime after 8 hours [S1]."},
    ]
    question = "Does an hourly worker get paid if he works through lunch?"
    outcome = await ask(env.engine, question, history=overtime)
    assert outcome.trace["reference"] is None and "clarification" not in outcome.done
    assert env.embedder.calls[-1] == question
    assert not any("California works" in call for call in env.embedder.calls)


async def _case_a3_ac04_markdown_turns(env):
    """Markdown answers (bullets, line starts) are not person candidates:
    the question is retrieved as asked, with no clarification or label."""
    from app.api.routes import chat as chat_routes

    question = "Does she need a receipt?"
    topic_change = [
        {"role": "user", "content": "What are the hotel rules?"},
        {"role": "assistant", "content": "Hotel rules:\n- Hotels are capped at USD 200.\n- Receipts are required."},
        {"role": "user", "content": "What about meals in Paris?"},
        {"role": "assistant", "content": "Meal rules for Paris:\n- Meals are capped at EUR 60 [S2]."},
    ]
    calls = len(env.embedder.calls)
    response = await chat_routes.non_stream_chat_response(question, topic_change, env.engine, vault_id=VAULT)
    assert response.clarification is None
    assert "Which person" not in response.content
    assert env.embedder.calls[calls:] == [question]

    single = [
        {"role": "user", "content": "What are the meal rules?"},
        {"role": "assistant", "content": "Summary:\n- Receipts are required above USD 25 [S1]."},
    ]
    outcome = await ask(env.engine, question, history=single)
    assert outcome.trace["reference"] is None and "clarification" not in outcome.done
    assert env.embedder.calls[-1] == question

    # A person inside a bullet is still recognised (trace label only).
    bullet = [
        {"role": "user", "content": "Who approves travel?"},
        {"role": "assistant", "content": "The approvals are:\n- All travel goes to Rowan [S1]."},
    ]
    resolved = await ask(env.engine, "What is her approval limit?", history=bullet)
    assert resolved.trace["reference"]["resolved"] == "Rowan"
    assert env.embedder.calls[-1] == "What is her approval limit?"

    # Headings are structure, not people: two section headings after a topic
    # change do not ask "which person", and a heading above a bullet is never
    # the labelled person.
    headings = [
        {"role": "user", "content": "What are the hotel rules?"},
        {"role": "assistant", "content": "## Hotel Limits\nHotels are capped at USD 200 [S1]."},
        {"role": "user", "content": "What about meals in Paris?"},
        {"role": "assistant", "content": "## Meal Allowances\nMeals are capped at EUR 60 [S2]."},
    ]
    calls = len(env.embedder.calls)
    response = await chat_routes.non_stream_chat_response(question, headings, env.engine, vault_id=VAULT)
    assert response.clarification is None
    assert "Which person" not in response.content
    assert env.embedder.calls[calls:] == [question]

    heading_bullet = [
        {"role": "user", "content": "Who approves travel?"},
        {"role": "assistant", "content": "### Approval Chain\n- Rowan approves trips up to USD 5,000 [S1]."},
    ]
    outcome = await ask(env.engine, "What is her approval limit?", history=heading_bullet)
    assert outcome.trace["reference"] is None and "clarification" not in outcome.done
    assert env.embedder.calls[-1] == "What is her approval limit?"


async def _case_a3_ac04_strict_gate(env):
    """Strict gate: the single-person trace label needs exactly one
    name-like phrase in the history. A "Name:" label next to a prose name
    blocks labelling the prose name, and is never a clarification option."""
    from app.api.routes import chat as chat_routes

    question = "What is her approval limit?"
    label = [
        {"role": "user", "content": "Who approves?"},
        {"role": "assistant", "content": "Jordan Lee: approves travel up to USD 5,000 [S1].\n"
                                         "Expense reports go to Avery Chen [S2]."},
    ]
    outcome = await ask(env.engine, question, history=label)
    assert outcome.trace["reference"] is None and "clarification" not in outcome.done
    assert env.embedder.calls[-1] == question
    assert not any("Avery Chen's" in call for call in env.embedder.calls)

    topic_change = label + [
        {"role": "user", "content": "And the Lisbon office?"},
        {"role": "assistant", "content": "The same approvers apply [S3]."},
    ]
    calls = len(env.embedder.calls)
    response = await chat_routes.non_stream_chat_response(question, topic_change, env.engine, vault_id=VAULT)
    assert response.clarification is None
    assert "Which person" not in response.content
    assert env.embedder.calls[calls:] == [question]


async def _case_a3_ac04_memory_directive(env):
    """A "remember ..." directive with an ambiguous pronoun is stored, not
    swallowed by a clarification."""
    from app.services.memory_store import MemoryStore

    class RememberingMemory(MemoryStore):
        def __init__(self):  # real detect_memory_intent, in-memory storage
            self.embedding_service = None
            self.added: List[str] = []

        def find_memory_by_content(self, content, source, vault_id):
            return None

        def add_memory(self, content, **kwargs):
            self.added.append(content)
            return SimpleNamespace(id=1, content=content)

        def search_memories(self, *args, **kwargs):
            return []

    store = RememberingMemory()
    env.engine.memory_store = store
    calls = len(env.embedder.calls)
    outcome = await ask(
        env.engine, "Remember that she prefers aisle seats.", history=HISTORY,
        can_write_memory=True,
    )
    assert store.added == ["she prefers aisle seats"]
    assert "Memory stored" in outcome.content and "Which person" not in outcome.content
    assert "clarification" not in outcome.done
    assert env.embedder.calls[calls:] == []


class _WrongNameRewriter:
    """Auxiliary follow-up rewriter that would put a wrong person into the
    retrieval query."""

    def __init__(self):
        self.calls: List[str] = []

    async def rewrite_followup(self, query, history):
        self.calls.append(query)
        if "hotel" in query:
            return "What is the hotel cap for travel?"
        return "What is Avery Chen's approval limit?"


async def _case_a3_ac04_aux_rewrite_bypass(env):
    """The auxiliary LLM follow-up rewrite never runs on a question with a
    person pronoun; other follow-ups still use it."""
    rewriter = _WrongNameRewriter()
    env.engine._get_query_transformer = lambda client: rewriter
    for question, history in [
        ("What about her limit?", HISTORY[2:]),  # labelled unambiguous
        ("And can the CEO approve his own trip?", HISTORY),  # question-side gate
        ("What about his limit?", [  # no person in the history
            {"role": "user", "content": "What are the hotel rules?"},
            {"role": "assistant", "content": "Hotels are capped at USD 200 [S1]."},
        ]),
    ]:
        outcome = await ask(env.engine, question, history=history)
        assert rewriter.calls == [], question
        assert env.embedder.calls[-1] == question
        assert "clarification" not in outcome.done
    outcome = await ask(env.engine, "What about the hotel cap?", history=HISTORY[2:])
    assert rewriter.calls == ["What about the hotel cap?"]
    assert env.embedder.calls[-1] == "What is the hotel cap for travel?"


def _probe_corpus() -> List[dict]:
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "fixtures" / "issue1343_pronoun_corpus.json"
    return json.loads(path.read_text(encoding="utf-8"))["rows"]


async def _case_a3_ac04_retrieval_invariant(env):
    """Invariant over the frozen probe corpus: the text reaching retrieval is
    the user's question as asked, unless the turn is a clarification (no
    retrieval) or resumes one with a user-selected name."""
    from app.services.query_transformer import substitute_person_pronouns

    clarified = asked = 0
    for row in _probe_corpus():
        question, history = row["question"], row["history"]
        for stream in (False, True):
            calls = len(env.embedder.calls)
            outcome = await ask(env.engine, question, history=history, stream=stream)
            marker = outcome.done.get("clarification")
            reference = outcome.trace["reference"]
            if marker:
                clarified += 1
                assert env.embedder.calls[calls:] == [], row["id"]
                assert reference["status"] == "needs_clarification", row["id"]
                assert reference["applied_to_retrieval"] is False, row["id"]
                # Resume with each offered name: that name, and only it,
                # enters retrieval.
                resumed_history = history + [
                    {"role": "user", "content": question},
                    {"role": "assistant", "content": outcome.content, "clarification": marker},
                ]
                for name in marker["candidates"]:
                    calls = len(env.embedder.calls)
                    resumed = await ask(env.engine, name, history=resumed_history, stream=stream)
                    expected = substitute_person_pronouns(question, name)
                    assert env.embedder.calls[calls:] == [expected], row["id"]
                    assert resumed.trace["reference"]["resolved"] == name, row["id"]
                    assert resumed.trace["reference"]["applied_to_retrieval"] is True, row["id"]
            else:
                asked += 1
                assert env.embedder.calls[calls:] == [question], row["id"]
                assert reference is None or reference["applied_to_retrieval"] is False, row["id"]
    assert clarified and asked  # the corpus exercises both outcomes


async def _case_a3_ac04_agentic_invariant(env, monkeypatch):
    """The agentic path gets the question as asked, and the user-selected
    name only on a resumed clarification."""
    seen: List[str] = []

    class RecordingPlanner:
        def __init__(self, registry, llm_client=None):
            pass

        async def plan_and_execute(self, query, vault_id=None):
            seen.append(query)
            return SimpleNamespace(output="No answer.", all_sources=[])

    monkeypatch.setattr(rag_engine_module, "AgenticPlanner", RecordingPlanner)
    monkeypatch.setattr(settings, "agentic_rag_enabled", True)
    question = "What is her approval limit?"
    single = await ask(env.engine, question, history=HISTORY[2:])
    assert seen == [question]
    assert single.trace["reference"]["status"] == "unambiguous"
    assert single.trace["reference"]["applied_to_retrieval"] is False
    clar = await ask(env.engine, question, history=HISTORY)
    assert seen == [question] and clar.done["clarification"]
    resumed_history = HISTORY + [
        {"role": "user", "content": question},
        {"role": "assistant", "content": clar.content, "clarification": clar.done["clarification"]},
    ]
    resumed = await ask(env.engine, "Avery Chen", history=resumed_history)
    assert seen == [question, "What is Avery Chen's approval limit?"]
    assert resumed.trace["reference"]["applied_to_retrieval"] is True


async def _case_a3_ac04_marker_binding(env, monkeypatch):
    """M1-prompt-01: the marker the engine emits is an HMAC bound to the
    asking user. Emitted on the non-stream route (then saved by the client's
    batch) and on the streaming route's durable turn, it resumes for the same
    user after a reload or the user's own fork; another user's fork of the
    session, replying with an offered name, resolves nothing and that name is
    searched as asked (standard and agentic paths)."""
    import asyncio
    from unittest.mock import MagicMock

    from starlette.requests import Request

    from app.api.routes import chat as chat_routes
    from app.models.database import get_pool

    async def allow(*args):
        return True

    request = MagicMock(spec=Request)
    request.client.host = "127.0.0.1"
    engine = env.engine
    question = "What is her approval limit?"
    resolved_q = "What is Rowan's approval limit?"
    conn = sqlite3.connect(str(settings.sqlite_path), check_same_thread=False)
    conn.execute("PRAGMA busy_timeout = 5000")
    pool = get_pool(str(settings.sqlite_path))
    try:
        sessions = {}
        # Non-stream: the client saves the turn (batch) with the marker.
        sessions["non_stream"] = conn.execute(
            "INSERT INTO chat_sessions (vault_id, user_id, title) VALUES (?, 1, 'n')", (VAULT,)
        ).lastrowid
        conn.commit()
        clar = await chat_routes.non_stream_chat_response(
            question, HISTORY, engine, vault_id=VAULT, user_id=1
        )
        assert clar.clarification is not None
        await chat_routes.add_messages_batch(
            request, sessions["non_stream"],
            chat_routes.BatchAddMessagesRequest(messages=[
                {"role": "user", "content": question, "turn_id": "t-n"},
                {
                    "role": "assistant", "content": clar.content, "turn_id": "t-n",
                    "status": "complete", "clarification": clar.clarification.model_dump(),
                },
            ]),
            conn, {"id": 1}, evaluate=allow, rag_engine=None, _csrf_token="t",
        )
        # Stream: the route's own durable assistant turn stores the marker.
        sessions["stream"] = conn.execute(
            "INSERT INTO chat_sessions (vault_id, user_id, title) VALUES (?, 1, 's')", (VAULT,)
        ).lastrowid
        conn.commit()
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, turn_id, seq) "
            "VALUES (?, 'user', ?, 't-s', 1)", (sessions["stream"], question),
        )
        conn.commit()
        response = chat_routes.stream_chat_response(
            question, HISTORY, engine, vault_id=VAULT, user_id=1,
            durable_session_id=sessions["stream"], durable_turn_id="t-s", db_pool=pool,
        )
        async for _frame in response.body_iterator:
            pass
        for _ in range(250):
            row = conn.execute(
                "SELECT status, clarification FROM chat_messages "
                "WHERE turn_id = 't-s' AND role = 'assistant'"
            ).fetchone()
            if row is not None and row[0] == "complete":
                break
            await asyncio.sleep(0.02)
        assert row is not None and row[0] == "complete" and row[1]

        async def history_for(session_id, reader):
            detail = await chat_routes.get_session(session_id, conn, {"id": reader}, evaluate=allow)
            return [
                {k: v for k, v in m.items() if k in ("role", "content", "clarification") and v is not None}
                for m in detail["messages"]
            ]

        for kind, session_id in sessions.items():
            # Reload by the same user: the stored marker resumes.
            reloaded = await history_for(session_id, 1)
            assert reloaded[-1]["clarification"]["pending_question"] == question, kind
            same = await ask(engine, "Rowan", history=reloaded, user_id=1)
            assert same.trace["reference"]["status"] == "clarification_resolved", kind
            assert env.embedder.calls[-1] == resolved_q, kind
            # Forks: the owner's fork resumes; another user's fork does not.
            for forker, resolves in ((1, True), (2, False)):
                forked = await chat_routes.fork_session(
                    request, session_id, chat_routes.ForkSessionRequest(message_index=1),
                    conn, {"id": forker}, evaluate=allow,
                )
                assert forked["messages"][-1]["clarification"] == reloaded[-1]["clarification"]
                fork_history = await history_for(forked["id"], forker)
                for stream in (False, True):
                    outcome = await ask(
                        engine, "Rowan", history=fork_history, user_id=forker, stream=stream
                    )
                    if resolves:
                        assert outcome.trace["reference"]["status"] == "clarification_resolved"
                        assert env.embedder.calls[-1] == resolved_q, (kind, forker)
                    else:
                        assert outcome.trace["reference"] is None, (kind, forker)
                        assert env.embedder.calls[-1] == "Rowan", (kind, forker)
                        assert "<user_query>Rowan</user_query>" in env.llm.prompts[-1]

        # Agentic path: the same binding applies before the planner runs.
        seen: List[str] = []

        class RecordingPlanner:
            def __init__(self, registry, llm_client=None):
                pass

            async def plan_and_execute(self, query, vault_id=None):
                seen.append(query)
                return SimpleNamespace(output="No answer.", all_sources=[])

        monkeypatch.setattr(rag_engine_module, "AgenticPlanner", RecordingPlanner)
        monkeypatch.setattr(settings, "agentic_rag_enabled", True)
        stored = await history_for(sessions["stream"], 1)
        await ask(engine, "Rowan", history=stored, user_id=2)
        await ask(engine, "Rowan", history=stored, user_id=1)
        assert seen == ["Rowan", resolved_q]
    finally:
        conn.close()
        pool.close_all()


async def _case_a3_ac04_history_window(env):
    """L6-02: the detector reads only the turns the prompt builder sends (the
    last CHAT_HISTORY_WINDOW entries); a name outside them is not offered."""
    from app.services.prompt_builder import CHAT_HISTORY_WINDOW

    question = "What is her approval limit?"
    filler = [
        {"role": "user", "content": "What about rail?"},
        {"role": "assistant", "content": "Rail tickets need approval [S1]."},
    ] * ((CHAT_HISTORY_WINDOW - 2) // 2)
    inside = filler + HISTORY[2:]
    assert len(inside) == CHAT_HISTORY_WINDOW
    clarifying = await ask(env.engine, question, history=HISTORY[:2] + filler[:2] + HISTORY[2:])
    assert clarifying.done["clarification"]["candidates"] == ["Avery Chen", "Rowan"]
    # Avery Chen is named only before the window: no clarification.
    calls = len(env.embedder.calls)
    outcome = await ask(env.engine, question, history=HISTORY[:2] + inside)
    assert "clarification" not in outcome.done
    assert env.embedder.calls[calls:] == [question]


# ---------------------------------------------------------------------------
# AC5: policy, delegate, invoice refusal; retired notice before/after delete.
# ---------------------------------------------------------------------------
async def _case_a3_ac05(env, ledgers, monkeypatch):
    """The retired notice (file 13) is superseded by the policy (file 11).
    This fixture never selects file 13 explicitly, so "excluded on every
    path" applies without the Rev2 explicit-selection exception."""
    from app.api.routes import documents as documents_routes
    from app.services.agentic_tools import RetrievalTool
    from app.services.mcp_server import _run_retrieval

    engine = env.engine
    retired = chunk_id(13)

    async def check(phase):
        limit = await ask(engine, LIMIT_Q)
        assert "USD 640" in limit.content and "USD 500" not in limit.content, phase
        assert "USD 900" not in limit.content, phase
        delegate = await ask(engine, "Who is the approval delegate while Avery Chen is on leave?")
        assert "Rowan" in delegate.content and "Morgan" not in delegate.content, phase
        invoice = await ask(engine, "Is there an invoice for the catering order?")
        assert ledgers[-1].first_omission(file_id="99") == "absent", phase
        assert not invoice.trace["cited_sources"] and "do not contain" in invoice.content, phase
        # Retired revision excluded on chat, agent, MCP and search paths.
        stages = limit.trace["evidence"]["stages"]
        assert retired not in [r["chunk_id"] for r in stages.get("cited", [])], phase
        tool = await RetrievalTool(engine=engine).execute(LIMIT_Q, vault_id=VAULT, top_k=10)
        mcp = await _run_retrieval(
            SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(rag_engine=engine))),
            env.store, LIMIT_Q, VAULT,
        )
        searched = post_search(env, monkeypatch, RETIRED_Q, limit=10)
        for name, ids in (
            ("agent", [s["id"] for s in tool.sources]),
            ("mcp", [s["id"] for s in mcp.sources]),
            ("search", [r["id"] for r in searched["results"]]),
        ):
            assert chunk_id(11) in ids and retired not in ids, (phase, name)
            assert not [i for i in ids if i.split("_")[0] in ("21", "22")], (phase, name)
        # Other vault stays distinct and answers with its own values.
        other = await ask(engine, LIMIT_Q, vault_id=OTHER_VAULT)
        assert "USD 900" in other.content and "USD 640" not in other.content, phase

    await check("before deletion")
    # Before deletion the retired revision is still indexed: it is found by
    # search and dropped at the supersession stage.
    limit = await ask(engine, RETIRED_Q)
    assert ledgers[-1].first_omission(chunk_id=retired) == "supersession"
    assert "USD 500" not in limit.content

    # Delete the retired notice through the real delete path, with the vector
    # purge failing (the adverse control): the files row is gone, orphan
    # vectors remain, and visibility must still exclude them.
    async def purge_fails(vector_store, file_id):
        return True

    monkeypatch.setattr(documents_routes, "_purge_file_vectors", purge_fails)
    conn = sqlite3.connect(str(settings.sqlite_path), check_same_thread=False)
    try:
        await documents_routes._delete_file_record(conn, env.store, 13, "retired-limit-notice.md", VAULT)
        assert conn.execute("SELECT COUNT(*) FROM files WHERE id = 13").fetchone()[0] == 0
    finally:
        conn.close()
    orphans = await env.store.search(_embed(CORPUS[13][3][0]), limit=3, vault_id=str(VAULT))
    assert retired in [r["id"] for r in orphans], "adverse control: orphan vectors remain"
    await check("after deletion")
    limit = await ask(engine, RETIRED_Q)
    assert ledgers[-1].first_omission(chunk_id=retired) == "visibility"
    assert "USD 500" not in limit.content


async def test_a3_ac01(env, monkeypatch):
    await _case_a3_ac01(env, monkeypatch)


async def test_a3_ac02(env, ledgers, monkeypatch):
    await _case_a3_ac02(env, ledgers, monkeypatch)


async def test_a3_ac03(env, monkeypatch, caplog):
    await _case_a3_ac03(env, monkeypatch, caplog)


async def test_a3_ac04(env, ledgers):
    await _case_a3_ac04(env, ledgers)


async def test_a3_ac05(env, ledgers, monkeypatch):
    await _case_a3_ac05(env, ledgers, monkeypatch)


async def test_a3_ac04_generic_pronouns(env, ledgers):
    await _case_a3_ac04_generic_pronouns(env)


async def test_a3_ac04_markdown_turns(env, ledgers):
    await _case_a3_ac04_markdown_turns(env)


async def test_a3_ac04_strict_gate(env, ledgers):
    await _case_a3_ac04_strict_gate(env)


async def test_a3_ac04_memory_directive(env, ledgers):
    await _case_a3_ac04_memory_directive(env)


async def test_a3_ac04_aux_rewrite_bypass(env, ledgers):
    await _case_a3_ac04_aux_rewrite_bypass(env)


async def test_a3_ac04_retrieval_invariant(env, ledgers):
    await _case_a3_ac04_retrieval_invariant(env)


async def test_a3_ac04_agentic_invariant(env, ledgers, monkeypatch):
    await _case_a3_ac04_agentic_invariant(env, monkeypatch)


async def test_a3_ac04_marker_binding(env, ledgers, monkeypatch):
    await _case_a3_ac04_marker_binding(env, monkeypatch)


async def test_a3_ac04_history_window(env, ledgers):
    await _case_a3_ac04_history_window(env)
