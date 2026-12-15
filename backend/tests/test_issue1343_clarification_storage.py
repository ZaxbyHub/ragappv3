"""Clarification marker persistence and echo (issue #1343 AC4, plan PC-27).

The marker an ambiguous-pronoun turn emits must survive every storage site
(add-message, batch save, durable turn upsert incl. the streaming route's
own finalize, history read, fork) so the
follow-up turn can resume after a history reload, and the request models
must bound what a client echoes back.
"""

import sqlite3
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.routes import chat as chat_routes
from app.models.database import init_db, run_migrations
from app.services.query_transformer import clarification_question_hash

QUESTION = "What is her approval limit?"
MARKER = {
    "candidates": ["Avery Chen", "Rowan"],
    "pending_question": QUESTION,
    "pending_question_hash": clarification_question_hash(QUESTION),
}


def _request():
    request = MagicMock(spec=Request)
    request.client.host = "127.0.0.1"
    return request


async def _allow(*args):
    return True


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "clarification.db"
    init_db(str(path))
    run_migrations(str(path))
    connection = sqlite3.connect(str(path), check_same_thread=False)
    connection.execute("PRAGMA busy_timeout = 5000")
    try:
        yield connection
    finally:
        connection.close()


def _session(conn):
    session_id = conn.execute(
        "INSERT INTO chat_sessions (vault_id, user_id, title) VALUES (1, 1, 't')"
    ).lastrowid
    conn.commit()
    return session_id


def _stored_marker(conn, message_id):
    raw = conn.execute(
        "SELECT clarification FROM chat_messages WHERE id = ?", (message_id,)
    ).fetchone()[0]
    return chat_routes._safe_json_loads(raw)


def test_migration_adds_clarification_column(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(chat_messages)")}
    assert "clarification" in columns


@pytest.mark.asyncio
async def test_add_message_persists_echoes_and_history_reads_marker(conn):
    session_id = _session(conn)
    user_row = await chat_routes.add_message(
        _request(), session_id,
        chat_routes.AddMessageRequest(role="user", content=QUESTION, clarification=MARKER),
        conn, {"id": 1}, evaluate=_allow, rag_engine=None, _csrf_token="t",
    )
    assistant_row = await chat_routes.add_message(
        _request(), session_id,
        chat_routes.AddMessageRequest(
            role="assistant", content="Which person do you mean?", clarification=MARKER
        ),
        conn, {"id": 1}, evaluate=_allow, rag_engine=None, _csrf_token="t",
    )
    # Only an assistant turn carries a pending clarification.
    assert user_row["clarification"] is None
    assert _stored_marker(conn, user_row["id"]) is None
    assert assistant_row["clarification"] == MARKER
    assert _stored_marker(conn, assistant_row["id"]) == MARKER

    detail = await chat_routes.get_session(session_id, conn, {"id": 1}, evaluate=_allow)
    by_role = {m["role"]: m for m in detail["messages"]}
    assert by_role["assistant"]["clarification"] == MARKER
    assert by_role["user"]["clarification"] is None


@pytest.mark.asyncio
async def test_batch_save_and_fork_carry_marker(conn):
    session_id = _session(conn)
    saved = await chat_routes.add_messages_batch(
        _request(), session_id,
        chat_routes.BatchAddMessagesRequest(messages=[
            {"role": "user", "content": QUESTION, "turn_id": "turn-1"},
            {
                "role": "assistant", "content": "Which person do you mean?",
                "turn_id": "turn-1", "status": "complete", "clarification": MARKER,
            },
        ]),
        conn, {"id": 1}, evaluate=_allow, rag_engine=None, _csrf_token="t",
    )
    assert [m["clarification"] for m in saved["messages"]] == [None, MARKER]

    forked = await chat_routes.fork_session(
        _request(), session_id, chat_routes.ForkSessionRequest(message_index=1),
        conn, {"id": 1}, evaluate=_allow,
    )
    assert forked["messages"][1]["clarification"] == MARKER
    copy_id = forked["messages"][1]["id"]
    assert _stored_marker(conn, copy_id) == MARKER


def test_durable_turn_upsert_writes_marker_and_tolerates_old_tables(conn):
    session_id = _session(conn)
    payload = {
        "session_id": session_id, "turn_id": "turn-9", "status": "complete",
        "content": "Which person do you mean?", "clarification": MARKER,
    }
    chat_routes._upsert_assistant_turn(conn, payload)
    conn.commit()
    row_id = conn.execute(
        "SELECT id FROM chat_messages WHERE turn_id = 'turn-9'"
    ).fetchone()[0]
    assert _stored_marker(conn, row_id) == MARKER

    # A follow-up finalize of the same turn without a marker clears it.
    chat_routes._upsert_assistant_turn(conn, dict(payload, clarification=None))
    assert _stored_marker(conn, row_id) is None

    # A table without the column (pre-migration shape) is written without it.
    legacy = sqlite3.connect(":memory:")
    legacy.execute(
        "CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, session_id INTEGER, "
        "role TEXT, content TEXT, sources TEXT, memories TEXT, wiki_refs TEXT, "
        "kms_refs TEXT, mode TEXT, status TEXT, turn_id TEXT, seq INTEGER, "
        "citation_confidence TEXT, unverifiable_claims TEXT, currency_warnings TEXT, "
        "citation_enforcement TEXT, runner_id INTEGER, created_at TEXT)"
    )
    chat_routes._upsert_assistant_turn(legacy, dict(payload, session_id=1))
    assert legacy.execute("SELECT content FROM chat_messages").fetchone()[0]


def test_request_models_bound_the_echoed_marker():
    message = chat_routes.ChatMessage(role="assistant", content="q", clarification=MARKER)
    assert message.model_dump(exclude_none=True)["clarification"] == MARKER
    with pytest.raises(ValidationError):
        chat_routes.ChatMessage(
            role="assistant", content="q",
            clarification=dict(MARKER, candidates=[f"Name{i}" for i in range(6)]),
        )
    with pytest.raises(ValidationError):
        chat_routes.ChatMessage(
            role="assistant", content="q",
            clarification=dict(MARKER, pending_question="x" * 2001),
        )
    with pytest.raises(ValidationError):
        chat_routes.AddMessageRequest(
            role="assistant", content="q",
            clarification=dict(MARKER, candidates=["x" * 101]),
        )


@pytest.mark.asyncio
async def test_streaming_route_persists_marker_on_the_durable_turn(tmp_path):
    """The streaming route forwards the engine's marker to the done frame AND
    to the server-side durable assistant row, so a reload sees it."""
    import asyncio
    import json

    from app.models.database import get_pool

    path = tmp_path / "stream.db"
    init_db(str(path))
    run_migrations(str(path))
    pool = get_pool(str(path))
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        session_id = _session(conn)

        async def query(*args, **kwargs):
            yield {"type": "content", "content": "Which person do you mean?"}
            yield {"type": "done", "sources": [], "memories_used": [], "clarification": MARKER}

        engine = MagicMock()
        engine.query = query
        engine.llm_client = None
        response = chat_routes.stream_chat_response(
            QUESTION, [], engine, vault_id=1,
            durable_session_id=session_id, durable_turn_id="turn-c1", db_pool=pool,
        )
        frames = []
        async for frame in response.body_iterator:
            text = frame if isinstance(frame, str) else frame.decode()
            frames += [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
        assert frames[-1]["type"] == "done" and frames[-1]["clarification"] == MARKER

        row = None
        for _ in range(250):
            row = conn.execute(
                "SELECT id, status FROM chat_messages WHERE turn_id = 'turn-c1' AND role = 'assistant'"
            ).fetchone()
            if row is not None and row[1] == "complete":
                break
            await asyncio.sleep(0.02)
        assert row is not None and row[1] == "complete"
        assert _stored_marker(conn, row[0]) == MARKER
    finally:
        conn.close()
        pool.close_all()
