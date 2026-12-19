"""Acceptance checks for issue #1348 (Meridian A8): bounded evidence previews
and continuation guidance for agents.

SYNTHETIC FIXTURES (maintainer decision 2026-12-14: "build synthetic fixtures
for the missing audit data"): a ledger-reconciliation corpus whose passages
mix multi-byte text (EUR sign, accented letters, emoji) so byte clipping is
exercised on real UTF-8.

Real machinery: POST /api/mcp/tools/call (the HTTP MCP adapter, ``retrieval``
tool) on the real FastAPI app, ``RAGEngine`` retrieval with a real LanceDB
``VectorStore`` and deterministic token-hash embeddings, a real migrated
SQLite database (``files`` rows drive visibility, supersession and the
answer-time ``file_hash``), the agentic ``RetrievalTool`` and GET
/api/search/chunks/{chunk_id}/context. Substituted: the embedding model
(deterministic) and the authenticated principal / vault policy (DI overrides).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

from app.config import settings
from app.models.database import init_db, run_migrations

EMBED_DIM = 256
VAULT, OTHER_VAULT = 1, 2
QUERY = "quarterly ledger reconciliation variance"
NO_MATCH_QUERY = "volcanic basalt geology"
CEILING = 16384

# Each matching passage repeats the query terms and carries a distinct number
# of "filler" tokens, so every distance differs and the ranking is stable.
_BODY = "Quarterly ledger reconciliation variance €42 — Prüfung für Q3 ✓ 📒. "


def _matching(rank: int, tag: str) -> str:
    return (_BODY * 8) + ("filler " * rank) + f"marker{tag}."


def _unrelated(tag: str) -> str:
    return f"Canteen rota lists soup options for the {tag} team on weekdays."


AUDIT_QUERY = "audit trail checksum"
# A maximal-length file name and section (multi-byte), so the envelope floor's
# slack is used up and the first row's preview must be clipped by the budget.
LONG_NAME = "Prüfbericht-" + "€" * 70 + ".md"
LONG_SECTION = "Abschnitt " + "é" * 100


# file id -> (vault, file name, file_hash, status, chunks)
CORPUS: Dict[int, tuple] = {
    31: (VAULT, "ledger-q1.md", "1a2b3c4d" + "0" * 56, "indexed",
         [_matching(1, "a"), _matching(2, "b")]),
    32: (VAULT, "ledger-q2.md", "2b3c4d5e" + "0" * 56, "indexed",
         [_matching(3, "c"), _matching(4, "d")]),
    33: (VAULT, "ledger-q3.md", "3c4d5e6f" + "0" * 56, "indexed",
         [_matching(5, "e"), _matching(6, "f"), _matching(7, "g")]),
    34: (VAULT, "ledger-pending.md", "4d5e6f70" + "0" * 56, "pending",
         [_matching(8, "h")]),
    35: (VAULT, "ledger-retired.md", "5e6f7081" + "0" * 56, "indexed",
         [_matching(9, "i")]),
    36: (VAULT, "canteen.md", "6f708192" + "0" * 56, "indexed",
         [_unrelated("north"), _unrelated("south")]),
    39: (VAULT, LONG_NAME, "8192a3b4" + "0" * 56, "indexed",
         ["Audit trail checksum — Prüfsumme ✓ 📒 " * 30]),
    41: (OTHER_VAULT, "ledger-other.md", "708192a3" + "0" * 56, "indexed",
         [_matching(1, "z")]),
}
SUPERSEDES = {33: 35}  # ledger-q3 supersedes the retired ledger
ELIGIBLE_FILES = (31, 32, 33)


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
    async def embed_single(self, text):
        return _embed(text)

    async def embed_passage(self, text):
        return _embed(text)


def _record(file_id: int, vault: int, name: str, index: int, text: str) -> Dict[str, Any]:
    metadata = {"source_file": name}
    if file_id == 39:
        metadata["section_title"] = LONG_SECTION
    return {
        "id": f"{file_id}_{CORPUS[file_id][2][:8]}_default_{index}" if file_id in CORPUS
        else f"{file_id}_{'9' * 8}_default_{index}",
        "text": text, "file_id": str(file_id), "vault_id": str(vault),
        "chunk_index": index, "chunk_scale": "default",
        "metadata": json.dumps(metadata), "embedding": _embed(text),
    }


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from unittest.mock import patch

    from app.api.deps import (
        get_current_user_or_service_account,
        get_db,
        get_embedding_service,
        get_evaluate_policy,
        get_vector_store,
        require_model_ready,
    )
    from app.limiter import limiter
    from app.main import app
    from app.services.rag_engine import RAGEngine
    from app.services.vector_store import VectorStore

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    init_db(str(settings.sqlite_path))
    run_migrations(str(settings.sqlite_path))
    conn = sqlite3.connect(str(settings.sqlite_path))
    conn.execute("INSERT OR IGNORE INTO vaults (id, name) VALUES (1, 'North'), (2, 'South')")
    for file_id, (vault, name, file_hash, status, chunks) in CORPUS.items():
        conn.execute(
            "INSERT INTO files (id, vault_id, file_name, file_path, file_hash, status, chunk_count, file_size, parsed_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 100, ?)",
            (file_id, vault, name, f"/data/{vault}/{name}", file_hash, status, len(chunks), "\n".join(chunks)),
        )
    for new, old in SUPERSEDES.items():
        conn.execute("UPDATE files SET supersedes_file_id = ? WHERE id = ?", (old, new))
    conn.commit()
    conn.close()

    store = VectorStore(db_path=tmp_path / "lancedb")
    await store.init_table(EMBED_DIM)
    await store.add_chunks([
        _record(file_id, vault, name, index, text)
        for file_id, (vault, name, _h, _s, chunks) in CORPUS.items()
        for index, text in enumerate(chunks)
    ])

    for name, value in {
        "query_transformation_enabled": False,
        "retrieval_evaluation_enabled": False,
        "context_distillation_enabled": False,
        "parent_retrieval_enabled": False,
        "new_dedup_policy": False,
        "context_max_tokens": 0,
        "retrieval_recency_weight": 0.0,
    }.items():
        monkeypatch.setattr(settings, name, value)

    ssrf = [patch("app.services.embeddings.assert_url_safe"), patch("app.services.llm_client.assert_url_safe")]
    for p in ssrf:
        p.start()
    embedder = Embedder()
    engine = RAGEngine()
    engine.embedding_service = embedder
    engine.vector_store = store
    engine.reranking_enabled = False
    engine.reranking_service = None
    engine.hybrid_search_enabled = False
    engine.retrieval_top_k = 20
    engine.initial_retrieval_top_k = 20
    engine.max_distance_threshold = 0.5
    engine.retrieval_window = 0
    engine.maintenance_mode = False

    # Vault policy: the principal may read every vault in ``readable``.
    readable = {VAULT, OTHER_VAULT}
    policy_calls: List[tuple] = []

    async def evaluate(principal, resource_type, resource_id, action):
        policy_calls.append((resource_type, resource_id, action))
        return resource_type == "vault" and resource_id in readable

    def test_db():
        db = sqlite3.connect(str(settings.sqlite_path), check_same_thread=False)
        db.row_factory = sqlite3.Row  # as the production pool configures it
        try:
            yield db
        finally:
            db.close()

    overrides = {
        get_db: test_db,
        get_current_user_or_service_account: lambda: {"id": 1, "role": "member"},
        get_evaluate_policy: lambda: evaluate,
        get_embedding_service: lambda: embedder,
        get_vector_store: lambda: store,
        require_model_ready: lambda: None,
    }
    for dep, fn in overrides.items():
        monkeypatch.setitem(app.dependency_overrides, dep, fn)
    monkeypatch.setattr(app.state, "rag_engine", engine, raising=False)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def call(arguments: Dict[str, Any], expect: int = 200) -> httpx.Response:
        limiter.reset()
        response = await client.post(
            "/api/mcp/tools/call", json={"name": "retrieval", "arguments": arguments}
        )
        assert response.status_code == expect, response.text
        return response

    try:
        yield SimpleNamespace(
            engine=engine, store=store, client=client, call=call,
            readable=readable, policy_calls=policy_calls, embedder=embedder,
        )
    finally:
        await client.aclose()
        for p in ssrf:
            p.stop()
        store.close()


def result(response: httpx.Response) -> Dict[str, Any]:
    body = json.loads(response.content.decode("utf-8"))  # strict UTF-8
    return body["result"]


def chunk_text(file_id: int, index: int = 0) -> str:
    return CORPUS[file_id][4][index]


def expected_eligible() -> List[str]:
    """Matching, visible, current passages in ranking order (rank 1 first)."""
    ranked = sorted(
        ((CORPUS[f][4][i], chunk_id(f, i)) for f in ELIGIBLE_FILES for i in range(len(CORPUS[f][4]))),
        key=lambda pair: pair[0].count("filler"),
    )
    return [cid for _text, cid in ranked]


def assert_accounting(meta: Dict[str, Any]) -> None:
    """PC-12 invariant, with rows delivered by earlier pages in ``offset``."""
    assert meta["considered"] == (
        meta["offset"] + meta["returned"] + meta["remaining"] + sum(meta["omitted"].values())
    ), meta


async def walk(env, max_bytes: int) -> List[Dict[str, Any]]:
    """Follow continuation cursors from the first page to the last."""
    pages = []
    arguments: Dict[str, Any] = {"query": QUERY, "vault_id": VAULT, "max_bytes": max_bytes}
    while True:
        response = await env.call(arguments)
        assert len(response.content) <= max_bytes
        page = result(response)
        pages.append(page)
        cursor = page["metadata"]["cursor"]
        if cursor is None:
            return pages
        assert len(pages) < 20, "continuation must terminate"
        arguments = dict(arguments, cursor=cursor)


async def ingest(
    env, file_id: int, vault: int, name: str, text: str, *, status: str = "indexed",
    raw_id: str | None = None,
) -> str:
    conn = sqlite3.connect(str(settings.sqlite_path))
    conn.execute(
        "INSERT INTO files (id, vault_id, file_name, file_path, file_hash, status, chunk_count, file_size, parsed_text) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, 100, ?)",
        (file_id, vault, name, f"/data/{vault}/{name}", f"{file_id:064d}", status, text),
    )
    conn.commit()
    conn.close()
    record = _record(file_id, vault, name, 0, text)
    if raw_id is not None:
        record["id"] = raw_id
    await env.store.add_chunks([record])
    return record["id"]


# A stored chunk id far beyond the floor's id assumption (128 rendered bytes):
# 250 control characters render as 1500 bytes. The app never generates such
# ids; this is the adverse control for the budget's "never exceeds" promise.
WEIRD_ID = "77_" + "\x01" * 250


class OrderReranker:
    """Order-preserving reranker (keeps every row, valid scores)."""

    async def rerank(self, query, chunks, top_n=None):
        return [dict(row, _rerank_score=0.9) for row in chunks[: top_n or len(chunks)]], True


# ---------------------------------------------------------------------------
# AC1: a result that would exceed the byte limit stays within the budget and
# reports considered rows, unique documents, omissions and the next action.
# ---------------------------------------------------------------------------
async def _case_a8_ac01(env, monkeypatch):
    eligible = expected_eligible()
    # Reference: the whole result at the ceiling. It fits, so it is complete.
    full = result(await env.call({"query": QUERY, "vault_id": VAULT}))
    meta = full["metadata"]
    assert full["success"] and meta["status"] == "complete", meta
    assert [s["id"] for s in full["sources"]] == eligible
    assert {s["score_type"] for s in full["sources"]} == {"distance"}
    assert all(s["vault_id"] == VAULT for s in full["sources"])
    # Considered = every row the search surfaced in vault 1: 7 eligible,
    # 1 pending (visibility), 1 superseded, 3 unrelated (threshold).
    assert meta["considered"] == 12 and meta["eligible"] == 7
    assert meta["unique_documents"] == 7  # files 31-36 and 39
    assert meta["omitted"] == {"threshold": 3, "visibility": 1, "supersession": 1}
    assert meta["returned"] == 7 and meta["remaining"] == 0 and meta["cursor"] is None
    assert meta["next_action"] == "open_match"
    assert_accounting(meta)
    # The query is not echoed into the agent-facing output (PC-9).
    assert QUERY not in full["output"]
    assert "[S1]" in full["output"] and "[S7]" in full["output"]

    # Adverse control: the same request under a budget it would exceed.
    requested = 2600
    assert len(json.dumps({"result": full}, ensure_ascii=False).encode()) > requested
    response = await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": requested})
    assert len(response.content) <= requested  # the rendered body on the wire
    page = result(response)
    meta = page["metadata"]
    assert meta["status"] == "clipped" and meta["next_action"] == "continue"
    assert 1 <= meta["returned"] < 7 and meta["remaining"] == 7 - meta["returned"]
    assert meta["considered"] == 12 and meta["unique_documents"] == 7
    assert meta["omitted"] == {"threshold": 3, "visibility": 1, "supersession": 1}
    assert meta["cursor"] and meta["max_bytes"] == requested
    assert_accounting(meta)
    assert [s["id"] for s in page["sources"]] == eligible[: meta["returned"]]

    # Previews are clipped by bytes on character boundaries: each preview is a
    # prefix of its passage, within the standard size, and no longer prefix
    # would also fit (the next character would cross the limit).
    from starlette.responses import JSONResponse

    from app.services.agentic_tools import (
        _char_rendered_size,
        clip_rendered,
        rendered_prefix_sizes,
        rendered_size,
    )
    from app.services.mcp_server import ENVELOPE_FLOOR_BYTES, PREVIEW_MAX_BYTES

    # The per-character sizes behind byte clipping are pinned against the
    # bytes Starlette's JSONResponse actually sends: quote and backslash
    # escape to 2 bytes, \b \f \n \r \t to 2, other C0 controls to \u00XX
    # (6), DEL and U+2028/2029 stay raw, and UTF-8 widths 1-4 otherwise.
    empty = len(JSONResponse({"s": ""}).body)
    pinned = {
        '"': 2, "\\": 2, "\n": 2, "\t": 2, "\b": 2, "\f": 2, "\r": 2,
        "\x00": 6, "\x01": 6, "\x1f": 6, "\x7f": 1, "a": 1, "/": 1,
        "é": 2, "€": 3, "\u2028": 3, "\u2029": 3, "\ufeff": 3, "📒": 4, "\U0010ffff": 4,
    }
    for char, size in pinned.items():
        wire = len(JSONResponse({"s": char}).body) - empty
        assert _char_rendered_size(char) == rendered_size(char) == wire == size, (repr(char), wire)
    mixed = 'a"b\\c\n\x01é€📒\u2028' * 3
    sizes = rendered_prefix_sizes(mixed)
    assert sizes[-1] == len(JSONResponse({"s": mixed}).body) - empty
    for budget in range(0, sizes[-1] + 1):
        prefix, _clipped = clip_rendered(mixed, budget)
        assert len(JSONResponse({"s": prefix}).body) - empty <= budget
        if len(prefix) < len(mixed):
            assert len(JSONResponse({"s": mixed[: len(prefix) + 1]}).body) - empty > budget

    for source in page["sources"]:
        text = chunk_text(int(source["file_id"]), int(source["id"].rsplit("_", 1)[1]))
        assert text.startswith(source["preview"]) and source["preview_clipped"]
        assert rendered_size(source["preview"]) <= PREVIEW_MAX_BYTES
        assert any(ord(ch) > 0x7F for ch in source["preview"]), "multi-byte text kept"

    # The smallest budget (the envelope floor) still returns one row: here a
    # row with a maximal file name and section, whose preview the budget
    # clips below the standard size (on a character boundary). Below the
    # floor and above the ceiling are rejected (400).
    floor = await env.call({"query": AUDIT_QUERY, "vault_id": VAULT, "max_bytes": ENVELOPE_FLOOR_BYTES})
    assert len(floor.content) <= ENVELOPE_FLOOR_BYTES
    floor_page = result(floor)
    assert floor_page["metadata"]["returned"] == 1 and floor_page["metadata"]["status"] == "clipped"
    row = floor_page["sources"][0]
    assert row["id"] == chunk_id(39) and row["preview_clipped"]
    assert chunk_text(39).startswith(row["preview"])
    assert rendered_size(row["preview"]) < PREVIEW_MAX_BYTES
    assert LONG_NAME.startswith(row["filename"]) and 0 < rendered_size(row["filename"]) <= 160
    assert LONG_SECTION.startswith(row["section"]) and 0 < rendered_size(row["section"]) <= 160
    roomy = result(await env.call({"query": AUDIT_QUERY, "vault_id": VAULT}))
    assert rendered_size(roomy["sources"][0]["preview"]) > rendered_size(row["preview"])
    await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": ENVELOPE_FLOOR_BYTES - 1}, expect=400)
    await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": CEILING + 1}, expect=400)
    await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": True}, expect=400)
    await env.call({"query": QUERY, "vault_id": VAULT, "top_k": 3}, expect=400)  # Leg2 unchanged

    # A lone surrogate is valid JSON but not UTF-8: query, open and cursor
    # strings carrying one are invalid arguments (400), never a 500 from
    # hashing or rendering them. Raw bodies keep the \ud800 escape intact.
    from app.limiter import limiter

    for arguments in (
        '{"query": "ledger \\ud800", "vault_id": 1}',
        '{"query": "ledger", "vault_id": 1, "open": "31_\\ud800"}',
        '{"query": "ledger", "vault_id": 1, "cursor": "abc\\ud800"}',
    ):
        limiter.reset()
        response = await env.client.post(
            "/api/mcp/tools/call",
            content='{"name": "retrieval", "arguments": %s}' % arguments,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 400, (arguments, response.status_code, response.text)
        assert response.json()["detail"].startswith("invalid arguments for tool retrieval: ")

    # The advertised schema agrees with the validator.
    listing = (await env.client.get("/api/mcp/tools")).json()["tools"]
    schema = next(t for t in listing if t["name"] == "retrieval")["input_schema"]
    assert schema["properties"]["max_bytes"]["minimum"] == ENVELOPE_FLOOR_BYTES
    assert schema["properties"]["max_bytes"]["maximum"] == CEILING
    assert schema["required"] == ["query", "vault_id"]

    # narrow_query: with a reranker the search fetches 20 candidates and the
    # engine's result cap (3) cuts the rest; those are omitted as rank_cap
    # and the guidance is to narrow the query.
    monkeypatch.setattr(env.engine, "reranking_enabled", True)
    monkeypatch.setattr(env.engine, "reranking_service", OrderReranker())
    monkeypatch.setattr(env.engine, "reranker_top_n", 20)
    monkeypatch.setattr(env.engine, "retrieval_top_k", 3)
    capped = result(await env.call({"query": QUERY, "vault_id": VAULT}))
    meta = capped["metadata"]
    assert [s["id"] for s in capped["sources"]] == eligible[:3]
    assert meta["status"] == "complete" and meta["remaining"] == 0
    assert meta["omitted"] == {"rank_cap": 9} and meta["considered"] == 12
    assert meta["next_action"] == "narrow_query"
    assert_accounting(meta)


# ---------------------------------------------------------------------------
# AC2: opening a match returns the bounded supporting span, stable source
# label and revision that agree with the corresponding search result.
# ---------------------------------------------------------------------------
async def _case_a8_ac02(env):
    from app.services.agentic_tools import RetrievalTool

    pages = await walk(env, 2600)
    assert len(pages) >= 2
    second = pages[1]
    match = second["sources"][0]
    # Labels are positional over the snapshot: page 2 continues the S numbering.
    assert match["source_label"] == f"S{pages[0]['metadata']['returned'] + 1}"

    opened = result(await env.call({
        "query": QUERY, "vault_id": VAULT, "open": match["id"],
        "cursor": second["metadata"]["page_cursor"],
    }))
    assert opened["success"] and opened["metadata"]["status"] == "complete"
    span_row = opened["sources"][0]
    assert span_row["id"] == match["id"]
    assert span_row["source_label"] == match["source_label"]
    assert span_row["revision"] == match["revision"]
    file_id = int(match["file_id"])
    assert span_row["revision"] == {
        "file_hash": CORPUS[file_id][2], "chunk_hash8": CORPUS[file_id][2][:8],
    }
    assert span_row["filename"] == match["filename"] == CORPUS[file_id][1]
    full_text = chunk_text(file_id, int(match["id"].rsplit("_", 1)[1]))
    assert span_row["span"] == full_text and not span_row["span_clipped"]
    assert full_text.startswith(match["preview"])
    assert f"[{match['source_label']}]" in opened["output"]

    # The span agrees with the search UI's context route for the same id.
    context = await env.client.get(f"/api/search/chunks/{match['id']}/context")
    assert context.status_code == 200
    assert context.json()["matched_text"] == span_row["span"]
    assert context.json()["filename"] == span_row["filename"]

    # The agentic RetrievalTool reports the same ranking and revisions.
    tool = await RetrievalTool(engine=env.engine).execute(QUERY, vault_id=VAULT, top_k=20)
    assert [s["id"] for s in tool.sources] == expected_eligible()
    by_id = {s["id"]: s for s in tool.sources}
    assert by_id[match["id"]]["file_hash"] == span_row["revision"]["file_hash"]
    assert by_id[match["id"]]["source_label"] == match["source_label"]

    # Bounded: a long passage opened under the smallest budget comes back as
    # a clipped prefix within the budget.
    from app.services.mcp_server import ENVELOPE_FLOOR_BYTES

    response = await env.call({
        "query": AUDIT_QUERY, "vault_id": VAULT, "open": chunk_id(39), "max_bytes": ENVELOPE_FLOOR_BYTES,
    })
    assert len(response.content) <= ENVELOPE_FLOOR_BYTES
    clipped = result(response)
    assert clipped["metadata"]["status"] == "clipped" and clipped["sources"][0]["span_clipped"]
    assert chunk_text(39).startswith(clipped["sources"][0]["span"])
    assert 0 < len(clipped["sources"][0]["span"]) < len(chunk_text(39))
    # Without a page cursor there is no snapshot, so no label is claimed.
    assert clipped["sources"][0]["source_label"] == ""

    # Adverse controls: missing, other-vault and denied chunks return the SAME
    # envelope (byte-identical bodies).
    missing = await env.call({"query": QUERY, "vault_id": VAULT, "open": "31_deadbeef_default_99"})
    other_vault = await env.call({"query": QUERY, "vault_id": VAULT, "open": chunk_id(41)})
    env.readable.discard(OTHER_VAULT)
    before = len(env.policy_calls)
    denied = await env.call({"query": QUERY, "vault_id": VAULT, "open": chunk_id(41)})
    assert ("vault", OTHER_VAULT, "read") in env.policy_calls[before:], "denial path exercised"
    env.readable.add(OTHER_VAULT)
    assert missing.content == other_vault.content == denied.content
    body = result(missing)
    assert body["success"] is False and body["sources"] == [] and body["error"] == "match not found"
    assert chunk_text(41) not in denied.text

    # A page cursor from a snapshot that no longer holds answers stale.
    page_cursor = pages[0]["metadata"]["page_cursor"]
    await ingest(env, 37, VAULT, "ledger-new.md", _matching(0, "new"))
    stale = result(await env.call({
        "query": QUERY, "vault_id": VAULT, "open": match["id"], "cursor": page_cursor,
    }))
    assert stale["metadata"]["status"] == "stale" and stale["metadata"]["next_action"] == "restart"
    assert stale["sources"] == []

    # A readable match that cannot fit the budget even with an empty span
    # (abnormal stored id) gets a fixed small envelope, never an oversized
    # body.
    await ingest(env, 77, VAULT, "weird.md", "quarterly ledger reconciliation variance " * 8, raw_id=WEIRD_ID)
    over = await env.call({
        "query": QUERY, "vault_id": VAULT, "open": WEIRD_ID, "max_bytes": ENVELOPE_FLOOR_BYTES,
    })
    assert len(over.content) <= ENVELOPE_FLOOR_BYTES
    body = result(over)
    assert body["success"] is False and body["sources"] == []
    assert body["error"] == "match exceeds max_bytes"
    # With room, the same match opens normally.
    roomy = result(await env.call({"query": QUERY, "vault_id": VAULT, "open": WEIRD_ID}))
    assert roomy["success"] and roomy["sources"][0]["id"] == WEIRD_ID


# ---------------------------------------------------------------------------
# AC3: empty, incomplete and clipped are distinguishable; following a
# continuation neither repeats nor skips eligible rows on one snapshot.
# ---------------------------------------------------------------------------
async def _case_a8_ac03(env, monkeypatch):
    eligible = expected_eligible()

    # Clipped walk at a small budget: every eligible row exactly once, in
    # order, labels contiguous from S1, each page within budget.
    pages = await walk(env, 2600)
    assert len(pages) >= 3
    walked = [s["id"] for page in pages for s in page["sources"]]
    assert walked == eligible and len(set(walked)) == len(walked)
    labels = [s["source_label"] for page in pages for s in page["sources"]]
    assert labels == [f"S{i}" for i in range(1, len(eligible) + 1)]
    for page in pages[:-1]:
        assert page["metadata"]["status"] == "clipped"
        assert page["metadata"]["next_action"] == "continue"
        assert_accounting(page["metadata"])
    assert pages[-1]["metadata"]["remaining"] == 0 and pages[-1]["metadata"]["cursor"] is None
    assert pages[-1]["metadata"]["next_action"] == "open_match"
    assert_accounting(pages[-1]["metadata"])

    # Complete vs empty (nothing passes the relevance threshold).
    complete = result(await env.call({"query": QUERY, "vault_id": VAULT}))
    assert complete["metadata"]["status"] == "complete"
    empty = result(await env.call({"query": NO_MATCH_QUERY, "vault_id": VAULT}))
    assert empty["success"] and empty["sources"] == []
    assert empty["metadata"]["status"] == "empty" and empty["metadata"]["next_action"] == "none"
    assert empty["metadata"]["considered"] > 0 and empty["metadata"]["omitted"].get("threshold")
    assert_accounting(empty["metadata"])

    # Incomplete: a swallowed search-phase failure yields no rows, reported as
    # incomplete (not empty).
    def broken_counter():
        raise RuntimeError("fts diagnostics unavailable")

    monkeypatch.setattr(env.store, "get_fts_exceptions", broken_counter)
    failed = result(await env.call({"query": QUERY, "vault_id": VAULT}))
    assert failed["success"] and failed["sources"] == []
    assert failed["metadata"]["status"] == "incomplete"
    assert failed["metadata"]["degraded"] == ["search_error"]
    # The gate discarded every searched row, so none counts as considered and
    # the accounting invariant holds on this page too.
    assert failed["metadata"]["considered"] == 0 and failed["metadata"]["unique_documents"] == 0
    assert_accounting(failed["metadata"])
    # Incomplete with rows: the lexical arm failed, rows still come back.
    monkeypatch.setattr(env.store, "get_fts_exceptions", lambda: 1)
    # Degraded AND clipped by the budget: incomplete outranks clipped, and
    # the continuation guidance still says continue.
    partial = result(await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": 2600}))
    assert partial["metadata"]["status"] == "incomplete" and partial["sources"]
    assert partial["metadata"]["remaining"] > 0 and partial["metadata"]["cursor"]
    assert partial["metadata"]["next_action"] == "continue"
    assert partial["metadata"]["degraded"] == ["lexical_search_failed"]
    monkeypatch.setattr(env.store, "get_fts_exceptions", lambda: 0)
    statuses = {
        "complete": complete["metadata"]["status"],
        "empty": empty["metadata"]["status"],
        "incomplete": failed["metadata"]["status"],
        "clipped": pages[0]["metadata"]["status"],
    }
    assert statuses == {key: key for key in statuses}

    # Not stale: a same-vault ingest that does not match, and a matching
    # ingest in another vault, leave the snapshot unchanged.
    first = result(await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": 2600}))
    await ingest(env, 38, VAULT, "canteen-east.md", _unrelated("east"))
    await ingest(env, 42, OTHER_VAULT, "ledger-other-2.md", _matching(0, "y"))
    cont = result(await env.call({
        "query": QUERY, "vault_id": VAULT, "max_bytes": 2600, "cursor": first["metadata"]["cursor"],
    }))
    assert cont["metadata"]["status"] != "stale"
    assert cont["sources"][0]["id"] == eligible[first["metadata"]["returned"]]

    # Stale: a same-vault ingest that enters the eligible list.
    new_id = await ingest(env, 37, VAULT, "ledger-new.md", _matching(0, "new"))
    stale = result(await env.call({
        "query": QUERY, "vault_id": VAULT, "max_bytes": 2600, "cursor": first["metadata"]["cursor"],
    }))
    assert stale["success"] and stale["sources"] == []
    assert stale["metadata"]["status"] == "stale" and stale["metadata"]["next_action"] == "restart"
    restarted = result(await env.call({"query": QUERY, "vault_id": VAULT}))
    assert [s["id"] for s in restarted["sources"]] == [new_id] + eligible

    # Stale: a changed effective parameter (the result cap) between pages.
    first = result(await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": 2600}))
    monkeypatch.setattr(env.engine, "retrieval_top_k", 19)
    changed = result(await env.call({
        "query": QUERY, "vault_id": VAULT, "max_bytes": 2600, "cursor": first["metadata"]["cursor"],
    }))
    assert changed["metadata"]["status"] == "stale"

    # A cursor is bound to its query and vault, and must be well formed.
    await env.call({
        "query": NO_MATCH_QUERY, "vault_id": VAULT, "cursor": first["metadata"]["cursor"],
    }, expect=400)
    await env.call({"query": QUERY, "vault_id": VAULT, "cursor": "not-a-cursor"}, expect=400)

    # A cursor whose offset points past the end of its (unchanged) snapshot
    # can only be forged: 400, never a "complete" page with broken counts.
    from app.services.agentic_tools import decode_cursor, encode_cursor

    monkeypatch.setattr(env.engine, "retrieval_top_k", 20)
    first = result(await env.call({"query": QUERY, "vault_id": VAULT, "max_bytes": 2600}))
    binding, _offset, digest = decode_cursor(first["metadata"]["cursor"])
    eligible_now = first["metadata"]["eligible"]
    end = result(await env.call({
        "query": QUERY, "vault_id": VAULT, "cursor": encode_cursor(binding, eligible_now, digest),
    }))
    assert end["sources"] == [] and end["metadata"]["remaining"] == 0
    assert_accounting(end["metadata"])
    beyond = await env.call({
        "query": QUERY, "vault_id": VAULT, "cursor": encode_cursor(binding, eligible_now + 1, digest),
    }, expect=400)
    assert "cursor is malformed" in beyond.json()["detail"]

    # Budget skip: a top-ranked row whose stored id cannot fit even with an
    # empty preview is skipped once, counted as omitted.budget, and the walk
    # still returns every other eligible row exactly once (the cursor
    # advances past the skipped row).
    await ingest(env, 77, VAULT, "weird.md", "quarterly ledger reconciliation variance " * 8, raw_id=WEIRD_ID)
    from app.services.mcp_server import ENVELOPE_FLOOR_BYTES

    pages = await walk(env, ENVELOPE_FLOOR_BYTES)
    walked = [s["id"] for page in pages for s in page["sources"]]
    assert walked == [new_id] + eligible and len(set(walked)) == len(walked)
    assert WEIRD_ID not in walked
    assert sum(page["metadata"]["omitted"].get("budget", 0) for page in pages) == 1
    assert pages[0]["metadata"]["omitted"].get("budget") == 1
    for page in pages:
        assert_accounting(page["metadata"])


# ---------------------------------------------------------------------------
# PR #1444 review: open applies the search page's visibility; an evaluator
# fault on open is the unavailable envelope; positional neighbours keep their
# score kind; the no-engine fallback walk keeps the accounting invariant.
# ---------------------------------------------------------------------------
async def _case_open_visibility(env, monkeypatch):
    missing = await env.call({"query": QUERY, "vault_id": VAULT, "open": "31_deadbeef_default_99"})
    pending = await env.call({"query": QUERY, "vault_id": VAULT, "open": chunk_id(34)})
    superseded = await env.call({"query": QUERY, "vault_id": VAULT, "open": chunk_id(35)})
    # Hidden files answer exactly like a missing chunk (byte-identical).
    assert pending.content == superseded.content == missing.content
    assert result(pending)["error"] == "match not found"
    assert chunk_text(34) not in pending.text and chunk_text(35) not in superseded.text
    # The same chunks are hidden from the search page.
    page = result(await env.call({"query": QUERY, "vault_id": VAULT}))
    assert chunk_id(34) not in {s["id"] for s in page["sources"]}
    assert chunk_id(35) not in {s["id"] for s in page["sources"]}
    # A visible chunk still opens.
    visible = result(await env.call({"query": QUERY, "vault_id": VAULT, "open": chunk_id(31)}))
    assert visible["success"] and visible["sources"][0]["span"] == chunk_text(31)

    # Fail-open like the search page: when both visibility lookups fail,
    # nothing is hidden.
    def broken(_vault_id):
        raise RuntimeError("files table unavailable")

    monkeypatch.setattr(env.engine, "_get_indexed_file_ids", broken)
    monkeypatch.setattr(env.engine, "_get_superseded_file_ids", broken)
    for file_id in (34, 35):
        opened = result(await env.call({"query": QUERY, "vault_id": VAULT, "open": chunk_id(file_id)}))
        assert opened["success"] and opened["sources"][0]["span"] == chunk_text(file_id)


async def _case_open_evaluator_fault(env, monkeypatch):
    from app.api.deps import get_evaluate_policy
    from app.main import app

    unavailable = {"output": "", "sources": [], "success": False,
                   "error": "retrieval unavailable", "metadata": {}}
    calls: List[tuple] = []

    async def faulting(principal, resource_type, resource_id, action):
        calls.append((resource_type, resource_id, action))
        # The adapter gate (first call) passes; the chunk's vault check faults.
        if len(calls) > 1:
            raise RuntimeError("policy backend down")
        return True

    monkeypatch.setitem(app.dependency_overrides, get_evaluate_policy, lambda: faulting)
    # Other-vault chunk and a same-vault chunk (a transient second fault).
    for target in (chunk_id(41), chunk_id(31)):
        calls.clear()
        response = await env.call({"query": QUERY, "vault_id": VAULT, "open": target})
        assert result(response) == unavailable
        assert len(calls) == 2, "the chunk's vault check ran and faulted"


async def _case_positional_score_type(env, monkeypatch):
    query = "zircon spectrometer calibration"
    file_hash = "9abc9abc" + "0" * 56
    conn = sqlite3.connect(str(settings.sqlite_path))
    conn.execute(
        "INSERT INTO files (id, vault_id, file_name, file_path, file_hash, status, chunk_count, file_size, parsed_text) "
        "VALUES (43, ?, 'zircon.md', '/data/1/zircon.md', ?, 'indexed', 2, 100, 'x')",
        (VAULT, file_hash),
    )
    conn.commit()
    conn.close()
    records = [
        _record(43, VAULT, "zircon.md", 0, "Zircon spectrometer calibration steps. " * 6),
        _record(43, VAULT, "zircon.md", 1, _unrelated("lab")),
    ]
    for index, record in enumerate(records):
        record["id"] = f"43_{file_hash[:8]}_default_{index}"  # current id format
    await env.store.add_chunks(records)
    monkeypatch.setattr(env.engine, "retrieval_window", 1)
    # The fixture swaps the engine's store after construction; production
    # wires one store into both, which the neighbour fetch reads.
    monkeypatch.setattr(env.engine.document_retrieval, "vector_store", env.store)
    page = result(await env.call({"query": query, "vault_id": VAULT}))
    kinds = {s["id"]: (s["score_type"], s["score"]) for s in page["sources"]}
    # The matching passage keeps its distance; its window neighbour (included
    # by position, score a 1.0 placeholder) reports the positional kind.
    assert kinds["43_9abc9abc_default_0"][0] == "distance"
    assert kinds["43_9abc9abc_default_1"] == ("positional", 1.0), kinds


async def _case_fallback_walk(env, monkeypatch):
    from app.main import app

    # Not monkeypatch: it records Starlette State attributes as unset, so its
    # undo would delete the attribute twice. The env fixture removes it.
    app.state.rag_engine = None
    try:
        await _fallback_walk(env, monkeypatch)
    finally:
        app.state.rag_engine = env.engine


async def _fallback_walk(env, monkeypatch):
    monkeypatch.setattr(settings, "retrieval_top_k", 20)
    full = result(await env.call({"query": QUERY, "vault_id": VAULT}))
    assert full["success"] and full["metadata"]["status"] == "complete"
    # No visibility or threshold stage on the fallback: every vault-1 row.
    total = sum(len(chunks) for vault, *_rest, chunks in CORPUS.values() if vault == VAULT)
    assert full["metadata"]["considered"] == full["metadata"]["eligible"] == total
    pages = await walk(env, 2600)
    assert len(pages) >= 2
    walked = [s["id"] for page in pages for s in page["sources"]]
    assert walked == [s["id"] for s in full["sources"]] and len(set(walked)) == total
    labels = [s["source_label"] for page in pages for s in page["sources"]]
    assert labels == [f"S{i}" for i in range(1, total + 1)]
    for page in pages:
        assert page["metadata"]["omitted"] == {}
        assert_accounting(page["metadata"])
    assert pages[-1]["metadata"]["cursor"] is None and pages[-1]["metadata"]["remaining"] == 0


async def test_a8_ac01(env, monkeypatch):
    await _case_a8_ac01(env, monkeypatch)


async def test_a8_ac02(env):
    await _case_a8_ac02(env)


async def test_a8_ac03(env, monkeypatch):
    await _case_a8_ac03(env, monkeypatch)


async def test_a8_open_applies_visibility(env, monkeypatch):
    await _case_open_visibility(env, monkeypatch)


async def test_a8_open_evaluator_fault(env, monkeypatch):
    await _case_open_evaluator_fault(env, monkeypatch)


async def test_a8_positional_score_type(env, monkeypatch):
    await _case_positional_score_type(env, monkeypatch)


async def test_a8_fallback_walk(env, monkeypatch):
    await _case_fallback_walk(env, monkeypatch)
