"""Private SQLite storage for isolated General Chat threads and files."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from .segments import (
    MAX_SEGMENT_BYTES,
    build_message_segments,
    decode_segment_index,
    prepare_sources,
    valid_segment_index,
)

THREAD_TTL_SECONDS = 24 * 60 * 60
MAX_THREADS_PER_OWNER = 50
MAX_MESSAGES_PER_THREAD = 100


class ChatLimitError(ValueError):
    """A user must delete a thread or start a new one to continue."""


def _research_feedback(status: object, warnings: object) -> dict[str, Any]:
    """Keep only the bounded user-facing fields, never raw provider events."""
    result: dict[str, Any] = {}
    if isinstance(status, dict) and status.get("type") == "research_status":
        code, text = status.get("code"), status.get("text")
        if isinstance(code, str) and code and isinstance(text, str) and text:
            event: dict[str, Any] = {
                "type": "research_status", "code": code[:40], "text": text[:500],
                "retryable": status.get("retryable") is True,
            }
            for field in ("changed", "dropped"):
                count = status.get(field)
                if type(count) is int and 0 <= count <= 100_000:
                    event[field] = count
            for field in ("since", "until"):
                date = status.get(field)
                if isinstance(date, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                    event[field] = date
            result["research_status"] = event
    if isinstance(warnings, list):
        notes = [item[:2_000] for item in warnings[:8] if isinstance(item, str) and item.strip()]
        if notes:
            result["warnings"] = list(dict.fromkeys(notes))
    return result


# Older clients read saved warnings but do not know the incomplete flag.
# Keep this notice separate from answer bytes, including unfinished code.
_INCOMPLETE_NOTICE = "This answer is incomplete because it reached a response limit."


def _restore_feedback(raw: object, *, incomplete: bool = False) -> dict[str, Any]:
    if not isinstance(raw, str) or len(raw) > 110_000:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    warnings = data.get("warnings")
    if incomplete and isinstance(warnings, list) and warnings[:1] == [_INCOMPLETE_NOTICE]:
        # New readers render the flag directly. Remove only the compatibility
        # notice before applying the limit so no original warning is lost.
        warnings = warnings[1:]
    return _research_feedback(data.get("research_status"), warnings)


class GeneralStore:
    """Store thread state under a dedicated General Chat data directory."""

    def __init__(self, data_dir: Path, *, deletion_ledger_path: Path | None = None) -> None:
        self.root = Path(data_dir) / "general-chat"
        self.db_path = self.root / "threads.sqlite3"
        self.deletion_ledger_path = Path(deletion_ledger_path) if deletion_ledger_path else Path(data_dir) / "general-chat-deletions.sqlite3"
        self._temporary_session: str | None = None

    # Keep a connection alive for each shared in-memory database. Temporary
    # content never enters the durable database or the filesystem.
    _temporary_lock = threading.RLock()
    _temporary_sessions: dict[str, tuple[float, sqlite3.Connection]] = {}
    _revoked_sessions: set[str] = set()

    def temporary(self, session: str) -> GeneralStore:
        if not re.fullmatch(r"[0-9a-f]{64}", session):
            raise ValueError("invalid temporary session")
        store = GeneralStore(self.root.parent, deletion_ledger_path=self.deletion_ledger_path)
        store._temporary_session = session
        return store

    @classmethod
    def list_temporary_sessions(cls) -> list[str]:
        cls.purge_temporary_sessions()
        with cls._temporary_lock:
            return list(cls._temporary_sessions)

    @classmethod
    def expire_session(cls, session: str) -> None:
        with cls._temporary_lock:
            cls._revoked_sessions.add(session)
            entry = cls._temporary_sessions.pop(session, None)
            if entry is not None:
                entry[1].close()

    @classmethod
    def purge_temporary_sessions(cls) -> int:
        with cls._temporary_lock:
            expired = [s for s, (created, _) in cls._temporary_sessions.items()
                       if time.monotonic() - created >= THREAD_TTL_SECONDS]
            for session in expired:
                cls.expire_session(session)
            return len(expired)

    def _connect(self) -> sqlite3.Connection:
        if self._temporary_session is None:
            self.root.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, timeout=30)
        else:
            session = self._temporary_session
            with self._temporary_lock:
                self.purge_temporary_sessions()
                if session in self._revoked_sessions:
                    raise ValueError("temporary session expired")
                uri = "file:general-" + hashlib.sha256(session.encode()).hexdigest() + "?mode=memory&cache=shared"
                if session not in self._temporary_sessions:
                    if len(self._temporary_sessions) >= 256:
                        raise ChatLimitError("temporary session limit reached")
                    keeper = sqlite3.connect(uri, uri=True, check_same_thread=False)
                    self._temporary_sessions[session] = (time.monotonic(), keeper)
                conn = sqlite3.connect(uri, timeout=30, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS threads (
                id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                title TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'auto',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_general_threads_owner_updated
                ON threads(owner, updated_at DESC);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                sources_json TEXT NOT NULL DEFAULT '[]',
                queries_json TEXT NOT NULL DEFAULT '[]',
                segments_json TEXT,
                research_feedback_json TEXT,
                incomplete INTEGER NOT NULL DEFAULT 0 CHECK (incomplete IN (0, 1))
            );
            CREATE INDEX IF NOT EXISTS ix_general_messages_thread_id
                ON messages(thread_id, id);
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                owner TEXT NOT NULL,
                name TEXT NOT NULL,
                extracted_text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_general_files_thread_id
                ON files(thread_id, id);
            """
        )
        # ALTER under an exclusive writer transaction so concurrent first
        # requests cannot race migrations on an existing installation.
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
        for name, declaration in (("saved", "INTEGER NOT NULL DEFAULT 0"),
                                  ("pinned", "INTEGER NOT NULL DEFAULT 0"),
                                  ("expires_at", "INTEGER"),
                                  ("project_id", "TEXT")):
            if name not in columns:
                conn.execute(f"ALTER TABLE threads ADD COLUMN {name} {declaration}")
        # The original installation used a rolling 24-hour window. Freeze
        # each remaining deadline before any new turn updates its timestamp.
        conn.execute(
            "UPDATE threads SET expires_at = updated_at + ? WHERE saved = 0 AND expires_at IS NULL",
            (THREAD_TTL_SECONDS,),
        )
        message_columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        if "segments_json" not in message_columns:
            conn.execute("ALTER TABLE messages ADD COLUMN segments_json TEXT")
        if "research_feedback_json" not in message_columns:
            conn.execute("ALTER TABLE messages ADD COLUMN research_feedback_json TEXT")
        if "incomplete" not in message_columns:
            conn.execute("ALTER TABLE messages ADD COLUMN incomplete INTEGER NOT NULL DEFAULT 0 CHECK (incomplete IN (0, 1))")
        # Upgrade the turn ledger under the same writer lock as messages.
        # Concurrent first requests must not race an ALTER during replay.
        from .turns import _ensure_schema

        _ensure_schema(conn)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
        for name, declaration in (("original", "BLOB"), ("media_type", "TEXT"), ("deletion_key", "TEXT")):
            if name not in columns:
                conn.execute(f"ALTER TABLE files ADD COLUMN {name} {declaration}")
        while True:
            legacy_files = conn.execute("SELECT id, owner, thread_id FROM files WHERE deletion_key IS NULL LIMIT 256").fetchall()
            if not legacy_files:
                break
            for file in legacy_files:
                key = self._deletion_digest(file["owner"], "legacy-file", f"{file['thread_id']}:{file['id']}")
                conn.execute("UPDATE files SET deletion_key = ? WHERE id = ?", (key, file["id"]))
        if self._temporary_session is None:
            try:
                self._ensure_ledger_binding(conn)
            except BaseException:
                conn.close()
                raise
        conn.commit()
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _expire_threads(self, conn: sqlite3.Connection, now: int) -> list[tuple[str, str]]:
        cutoff = now - THREAD_TTL_SECONDS
        expired = [
            (row["owner"], row["id"])
            for row in conn.execute(
                "SELECT owner, id FROM threads WHERE saved = 0 AND (expires_at <= ? OR updated_at < ?)",
                (now, cutoff),
            )
        ]
        if expired:
            conn.executemany("DELETE FROM threads WHERE owner = ? AND id = ?", expired)
        return expired

    @staticmethod
    def _thread_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = {
            "id": row["id"],
            "title": row["title"],
            "mode": row["mode"],
            "updated_at": int(row["updated_at"]),
        }
        if "saved" in row.keys():
            result.update(saved=bool(row["saved"]), pinned=bool(row["pinned"]), project_id=row["project_id"])
            if not result["saved"] and row["expires_at"] is not None:
                result["expires_at"] = int(row["expires_at"])
        return result

    def purge_expired(self) -> int:
        now = int(time.time())
        with self._connection() as conn:
            expired = self._expire_threads(conn, now)
        return len(expired)

    def adopt_legacy(self, owner: str, legacy_user_id: str, since: int) -> int:
        """Transfer only still-live, pre-upgrade legacy data after verified identity proof."""
        if not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{32}", owner):
            raise ValueError("invalid owner identity")
        now = int(time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS gc_installation (id INTEGER PRIMARY KEY CHECK (id = 1), installation TEXT NOT NULL)")
            installation = owner.split(".", 1)[0]
            conn.execute("INSERT OR IGNORE INTO gc_installation VALUES (1, ?)", (installation,))
            if conn.execute("SELECT installation FROM gc_installation WHERE id = 1").fetchone()[0] != installation:
                return 0
            if not legacy_user_id or owner == legacy_user_id:
                return 0
            self._expire_threads(conn, now)
            ids = [row[0] for row in conn.execute(
                "SELECT id FROM threads WHERE owner = ? AND saved = 0 AND created_at >= ? AND updated_at >= ?",
                (legacy_user_id, since, now - THREAD_TTL_SECONDS),
            )]
            if not ids:
                return 0
            # A backup can predate the identity transfer. Reconcile deletion
            # keys in the destination namespace before publishing any row.
            adopted = 0
            with closing(self._ledger()) as ledger:
                for thread_id in ids:
                    digest = self._deletion_digest(owner, "thread", thread_id)
                    if ledger.execute("SELECT 1 FROM deletions WHERE digest = ?", (digest,)).fetchone():
                        conn.execute("DELETE FROM threads WHERE owner = ? AND id = ?", (legacy_user_id, thread_id))
                        continue
                    for file in conn.execute(
                        "SELECT id, deletion_key FROM files WHERE owner = ? AND thread_id = ?",
                        (legacy_user_id, thread_id),
                    ).fetchall():
                        key = self._deletion_digest(owner, "file", file["deletion_key"])
                        if ledger.execute("SELECT 1 FROM deletions WHERE digest = ?", (key,)).fetchone():
                            conn.execute("DELETE FROM files WHERE id = ?", (file["id"],))
                    conn.execute("UPDATE files SET owner = ? WHERE owner = ? AND thread_id = ?",
                                 (owner, legacy_user_id, thread_id))
                    conn.execute("UPDATE threads SET owner = ? WHERE owner = ? AND id = ?",
                                 (owner, legacy_user_id, thread_id))
                    adopted += 1
            return adopted

    def list_threads(self, owner: str) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._connection() as conn:
            self._expire_threads(conn, now)
            rows = conn.execute(
                "SELECT id, title, mode, updated_at, saved, pinned, project_id, expires_at FROM threads "
                "WHERE owner = ? ORDER BY pinned DESC, updated_at DESC, id",
                (owner,),
            ).fetchall()
        return [self._thread_dict(row) for row in rows]

    def create_thread(self, owner: str, *, saved: bool = False, project_id: str | None = None) -> dict[str, Any]:
        now = int(time.time())
        thread_id = uuid.uuid4().hex
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_threads(conn, now)
            count = conn.execute(
                "SELECT count(*) FROM threads WHERE owner = ?", (owner,)
            ).fetchone()[0]
            if count >= MAX_THREADS_PER_OWNER:
                raise ChatLimitError("Thread limit reached. Delete an older chat to continue.")
            if project_id is not None:
                if not saved or self._temporary_session is not None:
                    raise ValueError("projects require a saved thread")
                from .project_store import ensure_schema

                ensure_schema(conn)
                if self._project_head(conn, owner, project_id) is None:
                    raise ValueError("project not found")
            conn.execute(
                "INSERT INTO threads(id, owner, title, mode, created_at, updated_at, saved, project_id) "
                "VALUES (?, ?, 'New chat', 'auto', ?, ?, ?, ?)",
                (thread_id, owner, now, now, int(saved), project_id),
            )
            row = conn.execute(
                "SELECT id, title, mode, updated_at FROM threads WHERE id = ?",
                (thread_id,),
            ).fetchone()
        assert row is not None
        return self._thread_dict(row)

    def set_mode(self, owner: str, thread_id: str, mode: str) -> bool:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_threads(conn, int(time.time()))
            return conn.execute(
                "UPDATE threads SET mode = ? WHERE owner = ? AND id = ?",
                (mode, owner, thread_id),
            ).rowcount == 1

    def get_thread(
        self, owner: str, thread_id: str, *, include_ids: bool = False,
        reconcile_key: str | None = None,
    ) -> dict[str, Any] | None:
        now = int(time.time())
        with self._connection() as conn:
            self._expire_threads(conn, now)
            thread = conn.execute(
                "SELECT id, owner, title, mode, updated_at, saved, pinned, project_id, expires_at FROM threads "
                "WHERE owner = ? AND id = ?",
                (owner, thread_id),
            ).fetchone()
            if thread is None:
                result = None
            else:
                messages = conn.execute(
                    "SELECT id, role, content, sources_json, queries_json, segments_json, research_feedback_json, incomplete "
                    "FROM messages "
                    "WHERE thread_id = ? ORDER BY id",
                    (thread_id,),
                ).fetchall()
                latest_message_id = messages[-1]["id"] if messages else None
                has_turn_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gc_turns'"
                ).fetchone() is not None
                if has_turn_table:
                    from .turns import _ensure_schema

                    _ensure_schema(conn)
                files = conn.execute(
                    "SELECT id, name, extracted_text FROM files "
                    "WHERE owner = ? AND thread_id = ? ORDER BY id",
                    (owner, thread_id),
                ).fetchall()
                result = self._thread_dict(thread)
                # Reconcile a lost acknowledgement against this owner's thread.
                # Never expose the key or guess from identical message text.
                if include_ids and has_turn_table and reconcile_key and len(reconcile_key) <= 100:
                    match = conn.execute(
                        "SELECT prompt, answer FROM gc_turns WHERE thread_id = ? AND request_key = ?",
                        (thread_id, reconcile_key),
                    ).fetchone()
                    if match is not None:
                        result["reconciled_turn"] = {"prompt": match["prompt"], "answer": match["answer"]}
                result["messages"] = []
                for row in messages:
                    message_sources = json.loads(row["sources_json"])
                    message = {
                        **({"id": row["id"]} if include_ids else {}),
                        "role": row["role"],
                        "content": row["content"],
                        "sources": message_sources,
                        "queries": json.loads(row["queries_json"]),
                    }
                    if row["role"] == "assistant":
                        message.update(_restore_feedback(
                            row["research_feedback_json"], incomplete=bool(row["incomplete"]),
                        ))
                    if row["incomplete"]:
                        message["incomplete"] = True
                        message["continue_available"] = False
                        if has_turn_table and row["id"] == latest_message_id:
                            turn = conn.execute(
                                "SELECT status, scope_json, continued_by FROM gc_turns "
                                "WHERE thread_id = ? AND answer = ?",
                                (thread_id, row["id"]),
                            ).fetchone()
                            if turn is not None and turn["status"] == "incomplete" and turn["continued_by"] is None:
                                try:
                                    scope = json.loads(turn["scope_json"])
                                except (TypeError, json.JSONDecodeError):
                                    scope = None
                                if isinstance(scope, dict) and isinstance(scope.get("has_selection"), bool):
                                    message["continue_available"] = all(
                                        scope.get(field) is not None for field in ("model", "mode", "evidence", "policy")
                                    )
                                    if message["continue_available"] and scope["has_selection"]:
                                        message["continue_requires_selection"] = True
                    segments = decode_segment_index(row["segments_json"], row["content"], message_sources)
                    if segments is not None:
                        message["segments"] = segments
                    result["messages"].append(message)
                result["files"] = [
                    {"id": row["id"], "name": row["name"]} for row in files
                ]
                result["_file_context"] = [
                    {"name": row["name"], "text": row["extracted_text"]}
                    for row in files
                ]
        return result

    def delete_thread(self, owner: str, thread_id: str) -> bool:
        with self._connection() as conn:
            self._expire_threads(conn, int(time.time()))
            row = conn.execute(
                "SELECT id FROM threads WHERE owner = ? AND id = ?",
                (owner, thread_id),
            ).fetchone()
            if row is not None:
                self._record_deletion(conn, owner, "thread", thread_id)
                conn.execute(
                    "DELETE FROM threads WHERE owner = ? AND id = ?",
                    (owner, thread_id),
                )
        if row is None:
            return False
        return True

    def append_message(
        self,
        owner: str,
        thread_id: str,
        role: str,
        content: str,
        *,
        sources: list[dict[str, Any]] | None = None,
        queries: list[str] | None = None,
        segments: dict[str, Any] | None = None,
        mode: str | None = None,
        turn_key: str | None = None,
        fingerprint: str = "",
        turn_trace: list[dict[str, Any]] | None = None,
        research_status: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
        incomplete: bool = False,
        turn_scope: dict[str, Any] | None = None,
        continuation_from: int | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> bool:
        if role not in {"user", "assistant"}:
            raise ValueError("invalid message role")
        if incomplete and role != "assistant":
            raise ValueError("only assistant messages can be incomplete")
        if continuation_from is not None and role != "user":
            raise ValueError("only a user turn can continue an answer")
        message_sources = list(sources or [])
        segment_json: str | None = None
        feedback_json: str | None = None
        if role == "assistant":
            feedback = _research_feedback(research_status, warnings)
            if incomplete:
                feedback["warnings"] = [_INCOMPLETE_NOTICE, *feedback.get("warnings", [])]
            if feedback:
                feedback_json = json.dumps(feedback, ensure_ascii=False, separators=(",", ":"))
            message_sources = prepare_sources(message_sources)
            if not valid_segment_index(segments, content, message_sources):
                message_sources, segments = build_message_segments(content, message_sources)
            segment_json = json.dumps(segments, ensure_ascii=False, separators=(",", ":"))
            if len(segment_json.encode("utf-8", errors="replace")) > MAX_SEGMENT_BYTES:
                message_sources, segments = build_message_segments(content, message_sources)
                segment_json = json.dumps(segments, ensure_ascii=False, separators=(",", ":"))
        now = int(time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_threads(conn, now)
            thread = conn.execute(
                "SELECT title FROM threads WHERE owner = ? AND id = ?",
                (owner, thread_id),
            ).fetchone()
            if thread is None:
                created = False
            else:
                if continuation_from is not None:
                    from .turns import validate_continuation

                    if not validate_continuation(conn, owner, thread_id, continuation_from):
                        raise ChatLimitError("The interrupted answer is no longer available to continue.")
                # Reserve room for the reply before accepting a new question.
                count = conn.execute(
                    "SELECT count(*) FROM messages WHERE thread_id = ?", (thread_id,)
                ).fetchone()[0]
                if count + (2 if role == "user" else 1) > MAX_MESSAGES_PER_THREAD:
                    raise ChatLimitError("Message limit reached. Start a new chat to continue.")
                conn.execute(
                    "INSERT INTO messages(thread_id, role, content, sources_json, queries_json, segments_json, "
                    "research_feedback_json, incomplete) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        thread_id,
                        role,
                        content,
                        json.dumps(message_sources, ensure_ascii=False),
                        json.dumps(queries or [], ensure_ascii=False),
                        segment_json,
                        feedback_json,
                        int(incomplete),
                    ),
                )
                if turn_key:
                    from .turns import record_turn_message

                    record_turn_message(
                        conn, thread_id, role, turn_key, fingerprint, turn_trace,
                        scope=turn_scope, incomplete=incomplete, continuation_from=continuation_from,
                    )
                elif continuation_from is not None:
                    raise ValueError("a continuation requires a request key")
                title = thread["title"]
                if role == "user" and title == "New chat":
                    title = content.strip().splitlines()[0][:80] or "New chat"
                if mode is None:
                    conn.execute(
                        "UPDATE threads SET title = ?, updated_at = ? WHERE owner = ? AND id = ?",
                        (title, now, owner, thread_id),
                    )
                else:
                    conn.execute(
                        "UPDATE threads SET title = ?, mode = ?, updated_at = ? "
                        "WHERE owner = ? AND id = ?",
                        (title, mode, now, owner, thread_id),
                    )
                created = True
                if before_commit is not None:
                    before_commit()
        return created

    def add_file(
        self,
        owner: str,
        thread_id: str,
        name: str,
        extracted_text: str,
        *,
        max_files: int,
        original: bytes | None = None,
        media_type: str | None = None,
    ) -> dict[str, Any] | None:
        now = int(time.time())
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_threads(conn, now)
            thread = conn.execute(
                "SELECT id FROM threads WHERE owner = ? AND id = ?",
                (owner, thread_id),
            ).fetchone()
            if thread is None:
                result = None
            else:
                count = conn.execute(
                    "SELECT COUNT(*) FROM files WHERE owner = ? AND thread_id = ?",
                    (owner, thread_id),
                ).fetchone()[0]
                if count >= max_files:
                    conn.rollback()
                    raise ValueError("file limit exceeded")
                if original is not None:
                    if len(original) > 5 * 1024 * 1024:
                        raise ChatLimitError("file byte limit reached")
                    used = conn.execute("SELECT COALESCE(sum(length(original)), 0) FROM files WHERE owner = ?", (owner,)).fetchone()[0]
                    if used + len(original) > 100 * 1024 * 1024:
                        raise ChatLimitError("attachment storage limit reached")
                cursor = conn.execute(
                    "INSERT INTO files(thread_id, owner, name, extracted_text, original, media_type, deletion_key) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (thread_id, owner, name, extracted_text, original, media_type, uuid.uuid4().hex),
                )
                conn.execute(
                    "UPDATE threads SET updated_at = ? WHERE owner = ? AND id = ?",
                    (now, owner, thread_id),
                )
                result = {"id": int(cursor.lastrowid), "name": name}
        return result

    def delete_file(self, owner: str, thread_id: str, file_id: int) -> bool:
        with self._connection() as conn:
            self._expire_threads(conn, int(time.time()))
            row = conn.execute(
                "SELECT id, deletion_key FROM files "
                "WHERE id = ? AND owner = ? AND thread_id = ?",
                (file_id, owner, thread_id),
            ).fetchone()
            if row is not None:
                self._record_deletion(conn, owner, "file", row["deletion_key"], thread_id)
                conn.execute(
                    "DELETE FROM files WHERE id = ? AND owner = ? AND thread_id = ?",
                    (file_id, owner, thread_id),
                )
        return row is not None

    @staticmethod
    def _deletion_digest(owner: str, kind: str, object_id: str) -> str:
        return hashlib.sha256(json.dumps([owner, kind, object_id], separators=(",", ":")).encode()).hexdigest()

    def _ledger(self) -> sqlite3.Connection:
        if not self.deletion_ledger_path.is_file():
            raise RuntimeError("General Chat deletion ledger is missing")
        conn = sqlite3.connect(self.deletion_ledger_path, timeout=30)
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    @classmethod
    def _project_deleted(cls, ledger: sqlite3.Connection, owner: str, project_id: str) -> bool:
        key = cls._deletion_digest(owner, "project", project_id)
        return ledger.execute("SELECT 1 FROM deletions WHERE digest = ?", (key,)).fetchone() is not None

    def _project_head(self, conn: sqlite3.Connection, owner: str, project_id: str) -> sqlite3.Row | None:
        """A durable deletion takes precedence over a stale controller row.

        Writers call this under BEGIN IMMEDIATE, in the same lock order as
        deletion. A controller commit can fail after the ledger has committed.
        Do not accept changes that would disappear on the next startup replay.
        """
        row = conn.execute(
            "SELECT head FROM gc_projects WHERE owner = ? AND id = ?", (owner, project_id)
        ).fetchone()
        if row is None:
            return None
        with closing(self._ledger()) as ledger:
            return None if self._project_deleted(ledger, owner, project_id) else row

    def _ensure_ledger_binding(self, conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS gc_ledger_binding (id INTEGER PRIMARY KEY CHECK (id = 1), token TEXT NOT NULL)")
        binding = conn.execute("SELECT token FROM gc_ledger_binding WHERE id = 1").fetchone()
        exists = self.deletion_ledger_path.is_file()
        if binding and not exists:
            raise RuntimeError("General Chat deletion ledger is missing")
        self.deletion_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger = sqlite3.connect(self.deletion_ledger_path, timeout=30)
        try:
            with ledger:
                ledger.execute("PRAGMA synchronous = FULL")
                if not exists:
                    ledger.execute("CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK (id = 1), token TEXT NOT NULL)")
                    ledger.execute("CREATE TABLE deletions (digest TEXT PRIMARY KEY, deleted_at INTEGER NOT NULL)")
                    ledger.execute("INSERT INTO metadata VALUES (1, ?)", (uuid.uuid4().hex,))
                row = ledger.execute("SELECT token FROM metadata WHERE id = 1").fetchone()
                if row is None or (binding and binding[0] != row[0]):
                    raise RuntimeError("General Chat deletion ledger binding mismatch")
                # Before deletion, only a one-way membership key is needed.
                ledger.execute("CREATE TABLE IF NOT EXISTS run_projects (digest TEXT PRIMARY KEY)")
                # Pending deletions also need routing keys when a backup
                # predates the entire project and has no owner or project ID.
                ledger.execute(
                    "CREATE TABLE IF NOT EXISTS run_purges (owner_digest TEXT NOT NULL, "
                    "project_id TEXT NOT NULL, PRIMARY KEY(owner_digest, project_id))"
                )
                if not binding:
                    conn.execute("INSERT INTO gc_ledger_binding VALUES (1, ?)", (row[0],))
        finally:
            ledger.close()

    def _record_deletion(self, conn: sqlite3.Connection, owner: str, kind: str, object_id: str,
                         thread_id: str | None = None) -> None:
        if self._temporary_session is not None:
            return
        # Ledger first: a crash can leave a conservative tombstone, never a
        # deleted object without a replay record. Back it up independently.
        ledger = self._ledger()
        try:
            with ledger:
                if ledger.execute("SELECT count(*) FROM deletions").fetchone()[0] >= 1_000_000:
                    raise ChatLimitError("deletion ledger limit reached")
                ledger.execute("INSERT OR IGNORE INTO deletions VALUES (?, ?)",
                               (self._deletion_digest(owner, kind, object_id), int(time.time())))
                if kind == "project":
                    from . import run_store

                    run_store.record_purge(conn, ledger, owner, object_id)
        finally:
            ledger.close()

    def replay_deletions(self) -> int:
        """Replay the separately retained ledger before serving a restored DB.

        The ledger must be mounted outside database backup/restore scope and
        retained at least as long as the oldest restorable backup. Backups made
        before ledger binding require independent evidence of all subsequent
        deletions; an absent ledger cannot prove that such a restore is safe.
        """
        with self._connection() as conn:
            ledger = self._ledger()
            try:
                conn.execute("BEGIN IMMEDIATE")
                from . import run_store
                from .project_store import ensure_schema

                ensure_schema(conn)
                deleted = 0
                for table, kind in (("files", "file"), ("threads", "thread"), ("gc_projects", "project")):
                    last_id: int | str = 0 if table == "files" else ""
                    extra = ", deletion_key" if table == "files" else ""
                    while True:
                        rows = conn.execute(f"SELECT owner, id{extra} FROM {table} WHERE id > ? ORDER BY id LIMIT 256", (last_id,)).fetchall()
                        if not rows:
                            break
                        last_id = rows[-1]["id"]
                        for row in rows:
                            key = row["deletion_key"] if table == "files" else row["id"]
                            digest = self._deletion_digest(row["owner"], kind, str(key))
                            if ledger.execute("SELECT 1 FROM deletions WHERE digest = ?", (digest,)).fetchone():
                                if table == "gc_projects":
                                    run_store.fence_deletion(conn, row["owner"], row["id"], replay=True)
                                    conn.execute("UPDATE threads SET project_id = NULL WHERE owner = ? AND project_id = ?", (row["owner"], row["id"]))
                                deleted += conn.execute(f"DELETE FROM {table} WHERE owner = ? AND id = ?", (row["owner"], row["id"])).rowcount
                run_store.replay_purges(conn, ledger)
                return deleted
            finally:
                ledger.close()

    def update_thread(
        self, owner: str, thread_id: str, *, title: str | None = None,
        pinned: bool | None = None, save: bool = False,
    ) -> bool:
        if title is not None and (not title.strip() or len(title) > 200):
            raise ValueError("invalid title")
        if save and self._temporary_session is not None:
            raise ValueError("temporary sessions cannot be saved")
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_threads(conn, int(time.time()))
            row = conn.execute(
                "SELECT id FROM threads WHERE owner = ? AND id = ?", (owner, thread_id)
            ).fetchone()
            if row is None:
                return False
            if title is not None:
                conn.execute("UPDATE threads SET title = ? WHERE owner = ? AND id = ?",
                             (title.strip(), owner, thread_id))
            if pinned is not None:
                conn.execute("UPDATE threads SET pinned = ? WHERE owner = ? AND id = ?",
                             (int(pinned), owner, thread_id))
            if save:
                conn.execute("UPDATE threads SET saved = 1, expires_at = NULL WHERE owner = ? AND id = ?",
                             (owner, thread_id))
            return True

    def get_original_file(self, owner: str, thread_id: str, file_id: int) -> tuple[str, str, bytes] | None:
        file = self.get_file(owner, thread_id, file_id)
        if file is None or file["original"] is None:
            return None
        return file["name"], file["media_type"], file["original"]

    def get_file(self, owner: str, thread_id: str, file_id: int) -> dict[str, Any] | None:
        with self._connection() as conn:
            self._expire_threads(conn, int(time.time()))
            row = conn.execute(
                "SELECT name, media_type, original, extracted_text FROM files WHERE owner = ? AND thread_id = ? AND id = ?",
                (owner, thread_id, file_id),
            ).fetchone()
            if row is None:
                return None
            return {"name": row["name"], "media_type": row["media_type"] or "application/octet-stream",
                    "original": bytes(row["original"]) if row["original"] is not None else None,
                    "extracted_text": row["extracted_text"]}

    def link_project(self, owner: str, thread_id: str, project_id: str | None) -> bool:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_threads(conn, int(time.time()))
            if project_id is not None:
                from .project_store import ensure_schema

                ensure_schema(conn)
                if self._project_head(conn, owner, project_id) is None:
                    return False
            return conn.execute("UPDATE threads SET project_id = ? WHERE owner = ? AND id = ? AND saved = 1", (project_id, owner, thread_id)).rowcount == 1

    def branch_thread(self, owner: str, thread_id: str, *, through_message_id: int | None = None,
                      request_key: str | None = None) -> dict[str, Any] | None:
        if through_message_id is not None and through_message_id < 0:
            raise ValueError("invalid branch point")
        if request_key is not None and (not request_key or len(request_key) > 200):
            raise ValueError("invalid request key")
        now = int(time.time())
        new_id = uuid.uuid4().hex
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_threads(conn, now)
            row = conn.execute("SELECT title, mode, project_id FROM threads WHERE owner = ? AND id = ? AND saved = 1", (owner, thread_id)).fetchone()
            if row is None:
                return None
            conn.execute("CREATE TABLE IF NOT EXISTS gc_branch_requests (owner TEXT NOT NULL, source_id TEXT NOT NULL, request_key TEXT NOT NULL, branch_point INTEGER, result_id TEXT NOT NULL, PRIMARY KEY(owner, source_id, request_key))")
            if request_key is not None:
                prior = conn.execute("SELECT branch_point, result_id FROM gc_branch_requests WHERE owner = ? AND source_id = ? AND request_key = ?", (owner, thread_id, request_key)).fetchone()
                if prior:
                    if prior["branch_point"] != through_message_id:
                        raise ValueError("request key already used")
                    existing = conn.execute("SELECT id, title, mode, updated_at FROM threads WHERE owner = ? AND id = ?", (owner, prior["result_id"])).fetchone()
                    return self._thread_dict(existing) if existing else None
            if through_message_id and not conn.execute("SELECT 1 FROM messages WHERE thread_id = ? AND id = ?", (thread_id, through_message_id)).fetchone():
                raise ValueError("branch point not found")
            if conn.execute("SELECT count(*) FROM threads WHERE owner = ?", (owner,)).fetchone()[0] >= MAX_THREADS_PER_OWNER:
                raise ChatLimitError("Thread limit reached. Delete an older chat to continue.")
            current_bytes = conn.execute("SELECT COALESCE(sum(length(original)), 0) FROM files WHERE owner = ?", (owner,)).fetchone()[0]
            copied_bytes = conn.execute("SELECT COALESCE(sum(length(original)), 0) FROM files WHERE owner = ? AND thread_id = ?", (owner, thread_id)).fetchone()[0]
            if current_bytes + copied_bytes > 100 * 1024 * 1024:
                raise ChatLimitError("attachment storage limit reached")
            project_id = row["project_id"]
            if project_id is not None and self._project_head(conn, owner, project_id) is None:
                project_id = None
            conn.execute("INSERT INTO threads(id, owner, title, mode, created_at, updated_at, saved, project_id) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                         (new_id, owner, row["title"], row["mode"], now, now, project_id))
            conn.execute(
                "INSERT INTO messages(thread_id, role, content, sources_json, queries_json, segments_json, "
                "research_feedback_json, incomplete) SELECT ?, role, content, sources_json, queries_json, segments_json, "
                "research_feedback_json, incomplete FROM messages WHERE thread_id = ? AND (? IS NULL OR id <= ?) ORDER BY id",
                (new_id, thread_id, through_message_id, through_message_id),
            )
            conn.execute("INSERT INTO files(thread_id, owner, name, extracted_text, original, media_type, deletion_key) SELECT ?, owner, name, extracted_text, original, media_type, lower(hex(randomblob(16))) FROM files WHERE owner = ? AND thread_id = ?", (new_id, owner, thread_id))
            if request_key is not None:
                conn.execute("INSERT INTO gc_branch_requests VALUES (?, ?, ?, ?, ?)", (owner, thread_id, request_key, through_message_id, new_id))
            return {"id": new_id, "title": row["title"], "mode": row["mode"], "updated_at": now}
