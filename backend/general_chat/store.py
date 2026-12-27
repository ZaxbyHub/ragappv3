"""Private SQLite storage for isolated General Chat threads and files."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

THREAD_TTL_SECONDS = 24 * 60 * 60
MAX_THREADS_PER_OWNER = 50
MAX_MESSAGES_PER_THREAD = 100


class ChatLimitError(ValueError):
    """A user must delete a thread or start a new one to continue."""


class GeneralStore:
    """Store thread state under a dedicated General Chat data directory."""

    def __init__(self, data_dir: Path) -> None:
        self.root = Path(data_dir) / "general-chat"
        self.db_path = self.root / "threads.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30)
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
                queries_json TEXT NOT NULL DEFAULT '[]'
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
                "SELECT owner, id FROM threads WHERE updated_at < ?", (cutoff,)
            )
        ]
        if expired:
            conn.executemany("DELETE FROM threads WHERE owner = ? AND id = ?", expired)
        return expired

    @staticmethod
    def _thread_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "mode": row["mode"],
            "updated_at": int(row["updated_at"]),
        }

    def purge_expired(self) -> int:
        now = int(time.time())
        with self._connection() as conn:
            expired = self._expire_threads(conn, now)
        return len(expired)

    def list_threads(self, owner: str) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._connection() as conn:
            self._expire_threads(conn, now)
            rows = conn.execute(
                "SELECT id, title, mode, updated_at FROM threads "
                "WHERE owner = ? ORDER BY updated_at DESC, id",
                (owner,),
            ).fetchall()
        return [self._thread_dict(row) for row in rows]

    def create_thread(self, owner: str) -> dict[str, Any]:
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
            conn.execute(
                "INSERT INTO threads(id, owner, title, mode, created_at, updated_at) "
                "VALUES (?, ?, 'New chat', 'auto', ?, ?)",
                (thread_id, owner, now, now),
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

    def get_thread(self, owner: str, thread_id: str) -> dict[str, Any] | None:
        now = int(time.time())
        with self._connection() as conn:
            self._expire_threads(conn, now)
            thread = conn.execute(
                "SELECT id, owner, title, mode, updated_at FROM threads "
                "WHERE owner = ? AND id = ?",
                (owner, thread_id),
            ).fetchone()
            if thread is None:
                result = None
            else:
                messages = conn.execute(
                    "SELECT role, content, sources_json, queries_json FROM messages "
                    "WHERE thread_id = ? ORDER BY id",
                    (thread_id,),
                ).fetchall()
                files = conn.execute(
                    "SELECT id, name, extracted_text FROM files "
                    "WHERE owner = ? AND thread_id = ? ORDER BY id",
                    (owner, thread_id),
                ).fetchall()
                result = self._thread_dict(thread)
                result["messages"] = [
                    {
                        "role": row["role"],
                        "content": row["content"],
                        "sources": json.loads(row["sources_json"]),
                        "queries": json.loads(row["queries_json"]),
                    }
                    for row in messages
                ]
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
        mode: str | None = None,
    ) -> bool:
        if role not in {"user", "assistant"}:
            raise ValueError("invalid message role")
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
                # Reserve room for the reply before accepting a new question.
                count = conn.execute(
                    "SELECT count(*) FROM messages WHERE thread_id = ?", (thread_id,)
                ).fetchone()[0]
                if count + (2 if role == "user" else 1) > MAX_MESSAGES_PER_THREAD:
                    raise ChatLimitError("Message limit reached. Start a new chat to continue.")
                conn.execute(
                    "INSERT INTO messages(thread_id, role, content, sources_json, queries_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        thread_id,
                        role,
                        content,
                        json.dumps(sources or [], ensure_ascii=False),
                        json.dumps(queries or [], ensure_ascii=False),
                    ),
                )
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
        return created

    def add_file(
        self,
        owner: str,
        thread_id: str,
        name: str,
        extracted_text: str,
        *,
        max_files: int,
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
                cursor = conn.execute(
                    "INSERT INTO files(thread_id, owner, name, extracted_text) "
                    "VALUES (?, ?, ?, ?)",
                    (thread_id, owner, name, extracted_text),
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
                "SELECT id FROM files "
                "WHERE id = ? AND owner = ? AND thread_id = ?",
                (file_id, owner, thread_id),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "DELETE FROM files WHERE id = ? AND owner = ? AND thread_id = ?",
                    (file_id, owner, thread_id),
                )
        return row is not None
