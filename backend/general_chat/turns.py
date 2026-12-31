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
            PRIMARY KEY(thread_id, request_key)
        )"""
    )


def record_turn_message(
    conn: sqlite3.Connection, thread_id: str, role: str, turn_key: str,
    fingerprint: str, turn_trace: list[dict[str, Any]] | None = None,
) -> None:
    """Run immediately after INSERT INTO messages in the same transaction."""
    message_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    _ensure_schema(conn)
    if role == "user":
        inserted = conn.execute(
            "INSERT OR IGNORE INTO gc_turns(thread_id, request_key, fingerprint, prompt) VALUES(?,?,?,?)",
            (thread_id, turn_key, fingerprint, message_id),
        )
        if inserted.rowcount != 1:
            raise ChatLimitError("This request has already been submitted.")
        return
    if turn_trace is None:
        raise ValueError("A completed turn requires an event index")
    trace = json.dumps(turn_trace, ensure_ascii=False, separators=(",", ":"))
    if len(trace) > 2_000_000:
        raise ChatLimitError("Response exceeded the replay limit.")
    updated = conn.execute(
        "UPDATE gc_turns SET answer=?, trace=? "
        "WHERE thread_id=? AND request_key=? AND fingerprint=? AND answer IS NULL",
        (message_id, trace, thread_id, turn_key, fingerprint),
    )
    if updated.rowcount != 1:
        raise ChatLimitError("The request is no longer active.")


def prior_turn(
    store: GeneralStore, owner: str, thread_id: str, key: str, fingerprint: str, after: int,
) -> list[dict[str, Any]] | None:
    """Resume a committed turn without another model, retrieval or project write."""
    with store._connection() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT r.fingerprint,r.answer,r.trace,m.content,m.sources_json,m.queries_json,m.segments_json "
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
    if row["answer"] is None or row["content"] is None:
        # No partial response is ever saved as a completed answer. An explicit
        # retry can branch from the original prompt, even after a restart.
        raise HTTPException(409, "The response was interrupted. Retry from the original message.")
    trace, sources, queries = (json.loads(row[k]) for k in ("trace", "sources_json", "queries_json"))
    segments = decode_segment_index(row["segments_json"], row["content"], sources)
    if after > len(trace) + 1:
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
    if after <= len(trace):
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
