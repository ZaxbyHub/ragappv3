"""Issue #1343 review follow-ups (PR #1444): evidence-trace wiring, the
admin-only ledger, retrieval visibility on the agentic / MCP / search
surfaces, and stream timing marks.

Runs on the synthetic A3 fixture (``tests/meridian_audit/test_a3.py``): a
real LanceDB store, a migrated SQLite ``files`` table, the real engine,
chat route generators, POST /search, RetrievalTool and MCP retrieval. Only
the LLM, the reranker and the agentic planner are doubles.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

from app.api.routes import chat as chat_routes
from app.api.routes import search as search_routes
from app.config import settings
from app.services import rag_engine as rag_engine_module
from app.services.agentic_tools import RetrievalTool
from app.services.evidence_trace import EvidenceLedger
from tests.meridian_audit import test_a3
from tests.meridian_audit.test_a3 import (
    HISTORY,
    LIMIT_Q,
    RETIRED_Q,
    VAULT,
    OrderReranker,
    _Memory,
    ask,
    chunk_id,
    omission,
    post_search,
)

env = test_a3.env  # the A3 fixture (pytest finds it by this module-level name)

DELEGATE_Q = "Who is the approval delegate while Avery Chen is on leave?"


class ScriptedPlanner:
    """Agentic planner double: runs the real RetrievalTool once per scripted
    round (optionally changing engine knobs first), no synthesis."""

    rounds: List[Dict[str, Any]] = [{}]

    def __init__(self, registry, llm_client=None):
        self._registry = registry

    async def plan_and_execute(self, query, vault_id=None):
        tool = self._registry.get("retrieval")
        sources: List[dict] = []
        for step in self.rounds:
            setup: Optional[Callable[[], None]] = step.get("setup")
            if setup is not None:
                setup()
            result = await tool.execute(
                query=step.get("query", query), vault_id=vault_id, top_k=step.get("top_k")
            )
            sources.extend(result.sources)
        return SimpleNamespace(output="Agent answer.", all_sources=sources)


def _agentic(monkeypatch, rounds=None):
    monkeypatch.setattr(rag_engine_module, "AgenticPlanner", ScriptedPlanner)
    monkeypatch.setattr(ScriptedPlanner, "rounds", rounds or [{}])
    monkeypatch.setattr(settings, "agentic_rag_enabled", True)


def _set_status(file_id: int, status: str) -> None:
    conn = sqlite3.connect(str(settings.sqlite_path))
    try:
        conn.execute("UPDATE files SET status = ? WHERE id = ?", (status, file_id))
        conn.commit()
    finally:
        conn.close()


def _file_ids(rows) -> set:
    return {str(row["id"]).split("_", 1)[0] for row in rows}


async def _stream_done(engine, *, is_admin: bool, document_ids=None) -> dict:
    response = chat_routes.stream_chat_response(
        LIMIT_Q, [], engine, vault_id=VAULT, is_admin=is_admin, document_ids=document_ids
    )
    frames = []
    async for frame in response.body_iterator:
        text = frame if isinstance(frame, str) else frame.decode()
        frames += [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
    done = frames[-1]
    assert done["type"] == "done"
    return done


# ---------------------------------------------------------------------------
# Admin-only evidence (maintainer decision; M3-01)
# ---------------------------------------------------------------------------
async def test_trace_evidence_is_admin_only_on_chat_routes(env, monkeypatch):
    for agentic in (False, True):
        if agentic:
            _agentic(monkeypatch)
        admin = await _stream_done(env.engine, is_admin=True)
        member = await _stream_done(env.engine, is_admin=False)
        # Both keep the opted-in trace; only the admin gets the ledger.
        assert chunk_id(11) in json.dumps(admin["trace"]["evidence"]), agentic
        assert "evidence" not in member["trace"], agentic
        assert set(admin["trace"]) - set(member["trace"]) == {"evidence"}, agentic
        assert member["trace"]["final_sources"] == admin["trace"]["final_sources"], agentic
        assert member["trace"]["timings"], agentic
        # The non-stream ChatResponse carries no trace for either role.
        for is_admin in (True, False):
            response = await chat_routes.non_stream_chat_response(
                LIMIT_Q, [], env.engine, vault_id=VAULT, is_admin=is_admin
            )
            assert "trace" not in response.model_dump(), (agentic, is_admin)


async def test_post_search_trace_is_admin_and_flag_only(env, monkeypatch):
    admin = post_search(env, monkeypatch, RETIRED_Q, limit=10)
    evidence = admin["trace"]["evidence"]
    assert list(evidence["stages"]) == ["search", "supersession", "visibility"]
    # The superseded notice is surfaced, then hidden at supersession.
    assert omission(evidence, chunk_id=chunk_id(13)) == "supersession"
    assert omission(evidence, chunk_id=chunk_id(11)) is None
    # Indexed snapshot of the requested vault only: never the other vault.
    assert evidence["indexed_file_ids"] == ["11", "12", "13", "14", "15", "16"]
    assert omission(evidence, file_id="21") == "absent"
    assert omission(evidence, file_id="99") == "absent"
    results = [row["id"] for row in admin["results"]]
    assert chunk_id(13) not in results and chunk_id(11) in results

    for role in ("member", "viewer"):
        body = post_search(env, monkeypatch, RETIRED_Q, limit=10, role=role)
        assert body["trace"] is None, role
        assert [row["id"] for row in body["results"]] == results, role
    monkeypatch.setattr(settings, "rag_trace_in_response", False)
    assert post_search(env, monkeypatch, RETIRED_Q, limit=10)["trace"] is None


async def test_serialized_evidence_reports_search_cutoff_and_absent(env):
    """The per-target lookup works on the payload alone: a passage of an
    indexed file the search never surfaced is ``search_cutoff``; an id that
    names no indexed file of the vault is ``absent``; a surfaced survivor
    is listed with ``null``."""
    env.engine.retrieval_top_k = env.engine.initial_retrieval_top_k = 2
    result = await ask(env.engine, LIMIT_Q)
    evidence = result.trace["evidence"]
    assert evidence["omissions"][chunk_id(11)] is None
    assert chunk_id(14) not in evidence["omissions"]
    assert omission(evidence, chunk_id=chunk_id(14)) == "search_cutoff"
    assert omission(evidence, chunk_id="99_deadbeef_default_0") == "absent"
    # The other vault's files are not in this vault's snapshot.
    assert omission(evidence, chunk_id=chunk_id(21)) == "absent"


# ---------------------------------------------------------------------------
# Agentic RetrievalTool: one child ledger per round (L1-08)
# ---------------------------------------------------------------------------
async def test_agentic_rounds_record_child_ledgers(env, monkeypatch):
    engine = env.engine

    def rerank_to_one():
        engine.reranking_enabled, engine.reranking_service = True, OrderReranker()
        engine.reranker_top_n = 1

    _agentic(monkeypatch, rounds=[{}, {"setup": rerank_to_one}])
    result = await ask(engine, LIMIT_Q)
    evidence = result.trace["evidence"]
    kept = chunk_id(16, 1)  # kept by round 0, cut by round 1's reranker
    assert set(evidence["children"]) == {"round_0", "round_1"}
    assert evidence["children"]["round_0"]["omissions"][kept] is None
    assert evidence["children"]["round_1"]["omissions"][kept] == "rerank"
    assert "rerank" not in evidence["stages"]
    assert list(evidence["stages"]) == ["search", "agent_rounds", "cited"]
    # Round 1 never rewrites what round 0 kept.
    assert kept in [row["id"] for row in result.done["sources"]]
    assert omission(evidence, chunk_id=kept) == "cited"


async def test_agentic_round_attributes_a_target_lost_in_every_round(env, monkeypatch):
    engine = env.engine
    _agentic(monkeypatch)
    result = await ask(engine, LIMIT_Q)
    evidence = result.trace["evidence"]
    dropped = chunk_id(16, 2)  # surfaced, then under the relevance threshold
    assert dropped in [row["chunk_id"] for row in evidence["stages"]["search"]]
    assert omission(evidence, chunk_id=dropped) == "threshold"
    assert evidence["indexed_file_ids"] == ["11", "12", "13", "14", "15", "16"]


async def test_agentic_trace_logged_once_with_agentic_timings(env, monkeypatch):
    calls: List[str] = []
    original = rag_engine_module.RAGTrace.log

    def counting(self):
        calls.append(self.answer_source_mode)
        return original(self)

    monkeypatch.setattr(rag_engine_module.RAGTrace, "log", counting)
    _agentic(monkeypatch)
    result = await ask(env.engine, LIMIT_Q)
    assert calls == ["agentic"]
    # The agentic path emits no progress stage and marks no supported text.
    assert set(result.trace["timings"]) == {"first_text_ms", "completion_ms"}


# ---------------------------------------------------------------------------
# Agentic explicit selection (L1-01, L5-02)
# ---------------------------------------------------------------------------
async def test_agentic_selected_partial_file_is_retrievable(env, monkeypatch):
    _set_status(12, "partial")
    _agentic(monkeypatch)
    selected = await ask(env.engine, DELEGATE_Q, document_ids=[12])
    assert [row["id"] for row in selected.done["sources"]] == [chunk_id(12)]
    assert "12" in selected.trace["evidence"]["children"]["round_0"]["indexed_file_ids"]
    # Unscoped, the partial file stays hidden (Issue #13 semantics).
    unscoped = await ask(env.engine, DELEGATE_Q)
    assert chunk_id(12) not in [row["id"] for row in unscoped.done["sources"]]
    assert omission(unscoped.trace["evidence"], chunk_id=chunk_id(12)) == "visibility"


async def test_agentic_selected_superseded_file_is_kept(env, monkeypatch):
    _agentic(monkeypatch)
    selected = await ask(env.engine, RETIRED_Q, document_ids=[13])
    assert chunk_id(13) in [row["id"] for row in selected.done["sources"]]
    unscoped = await ask(env.engine, RETIRED_Q)
    assert chunk_id(13) not in [row["id"] for row in unscoped.done["sources"]]
    assert omission(unscoped.trace["evidence"], chunk_id=chunk_id(13)) == "supersession"


# ---------------------------------------------------------------------------
# Fail-open visibility lookups (L5-03)
# ---------------------------------------------------------------------------
def _raise(*_args, **_kwargs):
    raise RuntimeError("lookup down")


async def test_post_search_visibility_lookup_failure_is_all_or_nothing(env, monkeypatch, caplog):
    _set_status(15, "pending")
    baseline = _file_ids(post_search(env, monkeypatch, LIMIT_Q, limit=20)["results"])
    assert "13" not in baseline and "15" not in baseline and "11" in baseline
    for broken in ("indexed_file_ids_for", "superseded_file_ids_for"):
        with monkeypatch.context() as patch:
            patch.setattr(search_routes, broken, _raise)
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                body = post_search(env, monkeypatch, LIMIT_Q, limit=20)
        # One failed half disables BOTH filters: the superseded and the
        # pending file come back, and the admin trace has no filter stages.
        assert {"11", "13", "15"} <= _file_ids(body["results"]), broken
        assert list(body["trace"]["evidence"]["stages"]) == ["search"], broken
        assert "Search visibility lookup failed" in caplog.text, broken


async def _per_half(env, monkeypatch, run):
    engine = env.engine
    engine.max_distance_threshold = 2.0  # isolate the visibility stages
    engine.retrieval_top_k = engine.initial_retrieval_top_k = 20  # MCP uses these
    _set_status(15, "pending")
    assert {"13", "15"}.isdisjoint(await run())
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_get_indexed_file_ids", _raise)
        seen = await run()
        assert "15" in seen and "13" not in seen  # superseded still hidden
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_get_superseded_file_ids", _raise)
        seen = await run()
        assert "13" in seen and "15" not in seen  # pending still hidden


async def test_agentic_visibility_lookup_failure_fails_open_per_half(env, monkeypatch):
    async def run():
        result = await RetrievalTool(engine=env.engine).execute(LIMIT_Q, vault_id=VAULT, top_k=20)
        assert result.success
        return _file_ids(result.sources)

    await _per_half(env, monkeypatch, run)


async def test_mcp_visibility_lookup_failure_fails_open_per_half(env, monkeypatch):
    from app.services.mcp_server import _run_retrieval

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(rag_engine=env.engine)))

    async def run():
        result = await _run_retrieval(request, env.store, LIMIT_Q, VAULT)
        assert result.success
        return _file_ids(result.sources)

    await _per_half(env, monkeypatch, run)


# ---------------------------------------------------------------------------
# Supersession warning log (M3-04)
# ---------------------------------------------------------------------------
async def test_supersession_warning_logs_ids_not_file_names(env, caplog):
    with caplog.at_level(logging.WARNING, logger="app.services.rag_engine"):
        result = await ask(env.engine, RETIRED_Q, document_ids=[13])
    assert result.done["currency_warnings"]
    records = [r.getMessage() for r in caplog.records if "Supersession warning" in r.getMessage()]
    assert len(records) == 1
    assert "['13']" in records[0] and "['11']" in records[0]
    for name in ("expense-policy.md", "retired-limit-notice.md"):
        assert name not in caplog.text


# ---------------------------------------------------------------------------
# Ledger cost (L6-03)
# ---------------------------------------------------------------------------
def test_ledger_serialization_is_linear():
    """Per-stage id sets: serializing a 20 000-row, nine-stage ledger is
    fast. The earlier per-lookup scans made this quadratic (tens of
    seconds); 10 s is a generous bound that still catches that."""
    ledger = EvidenceLedger()
    rows = [(f"{i}_00000000_default_0", str(i)) for i in range(20_000)]
    for stage in ("search", "fuse", "rerank", "token_pack", "top_k_cap",
                  "supersession", "visibility", "threshold", "cited"):
        ledger.record(stage, rows)
        rows = rows[: len(rows) * 7 // 10]
    started = time.perf_counter()
    payload = ledger.to_dict()
    elapsed = time.perf_counter() - started
    assert len(payload["omissions"]) == 20_000
    assert payload["omissions"][rows[0][0]] is None
    assert elapsed < 10.0, f"to_dict took {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# Stream timing marks (L5-06)
# ---------------------------------------------------------------------------
class SlowLabelLLM:
    """Streams an unlabelled chunk, an un-offered label, then an offered
    label split across two chunks, 50 ms apart."""

    CHUNKS = ["Answer: ", "see [S9] first; ", "the limit is USD 640 [S", "1]."]

    async def chat_completion(self, messages, **kwargs):
        return "".join(self.CHUNKS)

    async def chat_completion_stream(self, messages, **kwargs):
        for index, chunk in enumerate(self.CHUNKS):
            if index:
                await asyncio.sleep(0.05)
            yield chunk


async def test_first_supported_text_waits_for_an_offered_label(env):
    env.engine.llm_client = SlowLabelLLM()
    result = await ask(env.engine, LIMIT_Q, stream=True)
    labels = result.trace["evidence"]["labels"]
    assert "S1" in labels and "S9" not in labels
    timings = result.trace["timings"]
    assert (timings["first_progress_ms"] < timings["first_text_ms"]
            < timings["first_supported_text_ms"] < timings["completion_ms"])
    # Marked at the fourth chunk (three 50 ms gaps after the first text):
    # not at the un-offered [S9] (one gap) nor the bare "[S" (two gaps).
    assert timings["first_supported_text_ms"] - timings["first_text_ms"] >= 145.0


# ---------------------------------------------------------------------------
# Resumed clarification: memory embedding and vision use the resolved
# question (L5-08)
# ---------------------------------------------------------------------------
async def test_resumed_clarification_drives_memory_embedding_and_vision(env, monkeypatch):
    engine = env.engine
    question = "What is her approval limit?"
    clar = await ask(engine, question, history=HISTORY)
    marker = clar.done["clarification"]
    assert marker and marker["candidates"] == ["Avery Chen", "Rowan"]
    resumed_history = HISTORY + [
        {"role": "user", "content": question},
        {"role": "assistant", "content": clar.content, "clarification": marker},
    ]

    class EmbeddingMemory(_Memory):
        embedding_service = object()

        def __init__(self):
            self.embedded: List[str] = []
            self.searched: List[str] = []

        async def embed_query(self, text):
            self.embedded.append(text)
            return None

        def search_memories(self, query, *args, **kwargs):
            self.searched.append(query)
            return []

    class RecordingVision:
        def __init__(self):
            self.queries: List[str] = []

        async def run(self, *, query, **kwargs):
            self.queries.append(query)
            raise RuntimeError("vision double: fall back to the stored proxy")

    # One retrieved passage presents as an image artifact so the query-time
    # vision step runs.
    original_filter = engine.document_retrieval.filter_relevant

    async def with_artifact(*args, **kwargs):
        rows = await original_filter(*args, **kwargs)
        for row in rows[:1]:
            row.artifact_id, row.modality = "artifact-1", "image"
        return rows

    memory, vision = EmbeddingMemory(), RecordingVision()
    engine.memory_store = memory
    monkeypatch.setattr(settings, "memory_retrieval_enabled", True)
    monkeypatch.setattr(engine.document_retrieval, "filter_relevant", with_artifact)
    resolved = "What is Rowan's approval limit?"
    for stream in (False, True):
        result = await ask(
            engine, "Rowan", history=resumed_history, stream=stream,
            vision_context=SimpleNamespace(service=vision, user={"id": 1}, evaluate=None),
        )
        assert result.trace["reference"]["status"] == "clarification_resolved"
        assert memory.embedded[-1] == resolved, stream
        assert memory.searched[-1] == resolved, stream
        assert vision.queries[-1] == resolved, stream
