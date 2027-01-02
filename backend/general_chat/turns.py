"""Transaction-bound deduplication and event replay for completed chat turns."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from fastapi import HTTPException

from .segments import decode_segment_index
from .store import ChatLimitError, GeneralStore


def turn_fingerprint(fields: dict[str, Any]) -> str:
    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS gc_turns (
            thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            request_key TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            prompt INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            answer INTEGER REFERENCES messages(id) ON DELETE CASCADE,
            trace TEXT,
            status TEXT,
            scope_json TEXT,
            continued_by INTEGER REFERENCES messages(id) ON DELETE SET NULL,
            PRIMARY KEY(thread_id, request_key)
        )"""
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(gc_turns)")}
    for name, declaration in (
        ("status", "TEXT"),
        ("scope_json", "TEXT"),
        ("continued_by", "INTEGER REFERENCES messages(id) ON DELETE SET NULL"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE gc_turns ADD COLUMN {name} {declaration}")


def record_turn_message(
    conn: sqlite3.Connection, thread_id: str, role: str, turn_key: str,
    fingerprint: str, turn_trace: list[dict[str, Any]] | None = None,
    *, scope: dict[str, Any] | None = None, incomplete: bool = False,
    continuation_from: int | None = None,
) -> None:
    """Run immediately after INSERT INTO messages in the same transaction."""
    message_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    _ensure_schema(conn)
    if role == "user":
        if incomplete:
            raise ValueError("A user message cannot be incomplete")
        if continuation_from is not None and not turn_key:
            raise ValueError("A continuation requires a request key")
        scope_json = json.dumps(scope, sort_keys=True, separators=(",", ":")) if scope is not None else None
        if scope_json is not None and len(scope_json) > 65_536:
            raise ChatLimitError("The response scope is too large.")
        inserted = conn.execute(
            "INSERT OR IGNORE INTO gc_turns(thread_id, request_key, fingerprint, prompt, status, scope_json) "
            "VALUES(?,?,?,?, 'pending', ?)",
            (thread_id, turn_key, fingerprint, message_id, scope_json),
        )
        if inserted.rowcount != 1:
            raise ChatLimitError("This request has already been submitted.")
        if continuation_from is not None:
            updated = conn.execute(
                "UPDATE gc_turns SET continued_by = ? "
                "WHERE thread_id = ? AND answer = ? AND status = 'incomplete' AND continued_by IS NULL "
                "AND EXISTS (SELECT 1 FROM threads WHERE id = gc_turns.thread_id)",
                (message_id, thread_id, continuation_from),
            )
            if updated.rowcount != 1:
                raise ChatLimitError("The interrupted answer is no longer available to continue.")
        return
    if turn_trace is None:
        raise ValueError("A completed turn requires an event index")
    trace = json.dumps(turn_trace, ensure_ascii=False, separators=(",", ":"))
    if len(trace) > 2_000_000:
        raise ChatLimitError("Response exceeded the replay limit.")
    status = "incomplete" if incomplete else "complete"
    updated = conn.execute(
        "UPDATE gc_turns SET answer=?, trace=?, status=? "
        "WHERE thread_id=? AND request_key=? AND fingerprint=? AND answer IS NULL AND status='pending'",
        (message_id, trace, status, thread_id, turn_key, fingerprint),
    )
    if updated.rowcount != 1:
        raise ChatLimitError("The request is no longer active.")


def recover_interrupted_turns(store: GeneralStore) -> None:
    """Release orphaned prompts once at single-worker startup, before serving."""
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # A crashed process cannot finish these turns. Retain their original
        # prompt and scope. Retry still checks ownership, fingerprint, evidence
        # and latest-message identity inside its own transaction.
        conn.execute(
            "UPDATE gc_turns SET status='failed' "
            "WHERE status='pending' AND answer IS NULL AND scope_json IS NOT NULL"
        )


def mark_turn_failed(store: GeneralStore, owner: str, thread_id: str, key: str, fingerprint: str) -> bool:
    """Make an accepted prompt retryable after its answer failed or was cancelled."""
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_schema(conn)
        updated = conn.execute(
            "UPDATE gc_turns SET status='failed' "
            "WHERE thread_id=? AND request_key=? AND fingerprint=? AND status='pending' AND answer IS NULL "
            "AND EXISTS (SELECT 1 FROM threads WHERE id=gc_turns.thread_id AND owner=?)",
            (thread_id, key, fingerprint, owner),
        )
        return updated.rowcount == 1


def claim_failed_retry(
    store: GeneralStore, owner: str, thread_id: str, key: str, fingerprint: str,
    scope: dict[str, Any],
) -> dict[str, Any] | None:
    """Atomically claim a same-payload retry without inserting its prompt again."""
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT r.fingerprint, r.prompt, r.answer, r.status, r.scope_json "
            "FROM gc_turns AS r JOIN threads AS t ON t.id=r.thread_id "
            "WHERE t.owner=? AND t.id=? AND r.request_key=?",
            (owner, thread_id, key),
        ).fetchone()
        if row is None:
            return None
        if row["fingerprint"] != fingerprint:
            raise HTTPException(409, "This request key already belongs to a different message.")
        if row["status"] != "failed" or row["answer"] is not None:
            raise HTTPException(409, "This request is not available for retry.")
        latest = conn.execute(
            "SELECT max(id) FROM messages WHERE thread_id=?", (thread_id,)
        ).fetchone()[0]
        if latest != row["prompt"]:
            raise HTTPException(409, "This failed request is stale. Retry the latest message.")
        try:
            saved_scope = json.loads(row["scope_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(409, "This failed request cannot be retried with its original scope.") from exc
        if saved_scope != scope:
            raise HTTPException(409, "The evidence or settings changed. Start a new turn.")
        updated = conn.execute(
            "UPDATE gc_turns SET status='pending' "
            "WHERE thread_id=? AND request_key=? AND fingerprint=? AND status='failed' AND answer IS NULL",
            (thread_id, key, fingerprint),
        )
        if updated.rowcount != 1:
            raise HTTPException(409, "This request is already being retried.")
        return {"prompt": int(row["prompt"]), "scope": saved_scope}


def failed_retry_scope(
    store: GeneralStore, owner: str, thread_id: str, key: str, fingerprint: str,
) -> dict[str, Any] | None:
    """Read a failed continuation's bounded scope before reconstructing its evidence."""
    with store._connection() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT r.fingerprint, r.prompt, r.answer, r.status, r.scope_json "
            "FROM gc_turns AS r JOIN threads AS t ON t.id=r.thread_id "
            "WHERE t.owner=? AND t.id=? AND r.request_key=?",
            (owner, thread_id, key),
        ).fetchone()
    if row is None:
        return None
    if row["fingerprint"] != fingerprint:
        raise HTTPException(409, "This request key already belongs to a different message.")
    if row["status"] != "failed" or row["answer"] is not None:
        return None
    with store._connection() as conn:
        latest = conn.execute(
            "SELECT max(id) FROM messages WHERE thread_id=?", (thread_id,)
        ).fetchone()[0]
    if latest != row["prompt"]:
        raise HTTPException(409, "This failed request is stale. Retry the latest message.")
    try:
        return json.loads(row["scope_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(409, "This failed request cannot be retried with its original scope.") from exc


def continuation_context(
    store: GeneralStore, owner: str, thread_id: str, answer_id: int,
) -> dict[str, Any]:
    """Return the scope for the latest incomplete answer owned by this caller."""
    with store._connection() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT r.request_key, r.scope_json, r.continued_by, "
            "(SELECT max(m.id) FROM messages AS m WHERE m.thread_id=t.id) AS latest "
            "FROM gc_turns AS r JOIN threads AS t ON t.id=r.thread_id "
            "JOIN messages AS a ON a.id=r.answer AND a.thread_id=t.id "
            "WHERE t.owner=? AND t.id=? AND r.answer=? AND r.status='incomplete' AND a.incomplete=1",
            (owner, thread_id, answer_id),
        ).fetchone()
    if row is None or row["latest"] != answer_id or row["continued_by"] is not None:
        raise HTTPException(409, "That interrupted answer is no longer available to continue.")
    try:
        scope = json.loads(row["scope_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(409, "That interrupted answer has no saved continuation scope.") from exc
    return {"request_key": row["request_key"], "scope": scope}


def validate_continuation(conn: sqlite3.Connection, owner: str, thread_id: str, answer_id: int) -> bool:
    """Recheck ownership, freshness and one-shot use inside the prompt transaction."""
    _ensure_schema(conn)
    row = conn.execute(
        "SELECT r.scope_json, r.continued_by, "
        "(SELECT max(m.id) FROM messages AS m WHERE m.thread_id=t.id) AS latest "
        "FROM gc_turns AS r JOIN threads AS t ON t.id=r.thread_id "
        "JOIN messages AS a ON a.id=r.answer AND a.thread_id=t.id "
        "WHERE t.owner=? AND t.id=? AND r.answer=? AND r.status='incomplete' AND a.incomplete=1",
        (owner, thread_id, answer_id),
    ).fetchone()
    return bool(
        row is not None and row["latest"] == answer_id and row["continued_by"] is None
        and row["scope_json"] is not None
    )


def prior_turn(
    store: GeneralStore, owner: str, thread_id: str, key: str, fingerprint: str, after: int,
) -> list[dict[str, Any]] | None:
    """Resume a committed turn without another model, retrieval or project write."""
    with store._connection() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT r.fingerprint,r.answer,r.trace,r.status,m.content,m.sources_json,m.queries_json,m.segments_json,m.incomplete "
            "FROM gc_turns AS r JOIN threads AS t ON t.id=r.thread_id "
            "LEFT JOIN messages AS m ON m.id=r.answer AND m.thread_id=t.id "
            "WHERE t.owner=? AND t.id=? AND r.request_key=?", (owner, thread_id, key),
        ).fetchone()
    if row is None:
        if after:
            raise HTTPException(409, "There is no completed response to resume.")
        return None
    if row["fingerprint"] != fingerprint:
        raise HTTPException(409, "This request key already belongs to a different message.")
    if row["status"] == "failed":
        if after:
            raise HTTPException(409, "There is no completed response to resume.")
        return None
    if row["status"] == "pending":
        raise HTTPException(409, "This response is still being generated.")
    if row["answer"] is None or row["content"] is None:
        # No partial response is ever saved as a completed answer. An explicit
        # retry can branch from the original prompt, even after a restart.
        raise HTTPException(409, "The response was interrupted. Retry from the original message.")
    trace, sources, queries = (json.loads(row[k]) for k in ("trace", "sources_json", "queries_json"))
    segments = decode_segment_index(row["segments_json"], row["content"], sources)
    incomplete = row["status"] == "incomplete" or bool(row["incomplete"])
    if after > len(trace) + (0 if incomplete else 1):
        raise HTTPException(409, "The response position is invalid.")
    start = 0
    events = []
    for seq, entry in enumerate(trace, 1):
        match entry["type"]:
            case "delta":
                end = entry["end"]
                frame = {"type": "delta", "text": row["content"][start:end]}
                start = end
            case "source":
                frame = {"type": "source", **sources[entry["index"]]}
            case "query":
                frame = {"type": "query", "text": queries[entry["index"]]}
            case _:
                frame = entry
        if seq > after:
            events.append({**frame, "turn_id": key, "seq": seq})
    if not incomplete and after <= len(trace):
        done = {"type": "done", "turn_id": key, "seq": len(trace) + 1}
        if segments is not None:
            done["segments"] = segments
        events.append(done)
    return events


class TurnTrace:
    """Keep literal chunks and source text in the message only, with a small replay index."""

    def __init__(self, key: str | None) -> None:
        self.key = key
        self.entries: list[dict[str, Any]] = []
        self.offset = self.sources = self.queries = 0

    def add(self, event: dict[str, Any]) -> dict[str, Any]:
        if not self.key:
            return event
        seq = 1 + len(self.entries)
        kind = event["type"]
        if kind == "delta":
            self.offset += len(event["text"])
            self.entries.append({"type": kind, "end": self.offset})
        elif kind == "source":
            self.entries.append({"type": kind, "index": self.sources})
            self.sources += 1
        elif kind == "query":
            self.entries.append({"type": kind, "index": self.queries})
            self.queries += 1
        elif kind not in ("done", "error"):
            self.entries.append(event)
        return {**event, "turn_id": self.key, "seq": seq}
