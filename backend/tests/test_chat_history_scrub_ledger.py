"""Issue #1248: the boot-time chat-history scrub runs once per database."""

import sqlite3

import pytest

from app.models import database
from app.models.database import (
    init_db,
    migrate_sanitize_existing_chat_messages_once,
    run_migrations,
)
from app.models.migration_journal import MIGRATION_JOURNAL_DDL

_JOURNAL_NAME = "migrate_sanitize_existing_chat_messages"


def _insert_assistant(path: str, content: str) -> int:
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT OR IGNORE INTO chat_sessions (id, vault_id) VALUES (1, 1)")
        row_id = conn.execute(
            "INSERT INTO chat_messages (session_id, role, content) VALUES (1, 'assistant', ?)",
            (content,),
        ).lastrowid
        conn.commit()
    return row_id


def _content(path: str, row_id: int) -> str:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT content FROM chat_messages WHERE id = ?", (row_id,)
        ).fetchone()[0]


def _ok_rows(path: str) -> int:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM migration_journal"
            " WHERE migration_name = ? AND outcome = 'ok'",
            (_JOURNAL_NAME,),
        ).fetchone()[0]


def test_history_scrub_runs_once_per_database(tmp_path):
    path = str(tmp_path / "once.db")
    init_db(path)
    run_migrations(path)
    row_id = _insert_assistant(path, "<think>x</think>later")
    run_migrations(path)

    assert _ok_rows(path) == 1
    assert _content(path, row_id) == "<think>x</think>later"


def test_pre_ledger_history_scrub_keeps_fenced_code(tmp_path):
    path = str(tmp_path / "pre_ledger.db")
    init_db(path)
    run_migrations(path)
    code = "```python\ndef split(expr_lhs, expr_rhs):\n    return expr_lhs + expr_rhs\n```"
    row_id = _insert_assistant(path, "<think>plan</think>Here:\n" + code)
    # Simulate a database that predates the ledger.
    with sqlite3.connect(path) as conn:
        conn.execute(
            "DELETE FROM migration_journal WHERE migration_name = ?", (_JOURNAL_NAME,)
        )
        conn.commit()

    run_migrations(path)

    assert _content(path, row_id) == "Here:\n" + code
    assert _ok_rows(path) == 1


def _journal(path: str) -> list:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT phase, outcome, detail FROM migration_journal"
            " WHERE migration_name = ? ORDER BY id",
            (_JOURNAL_NAME,),
        ).fetchall()


def test_failed_scrub_rolls_back_journals_error_and_retries(tmp_path, monkeypatch):
    path = str(tmp_path / "failed.db")
    init_db(path)
    run_migrations(path)
    row_id = _insert_assistant(path, "<think>x</think>kept")
    with sqlite3.connect(path) as conn:
        conn.execute(
            "DELETE FROM migration_journal WHERE migration_name = ?", (_JOURNAL_NAME,)
        )
        conn.commit()

    def boom(conn):
        conn.execute("UPDATE chat_messages SET content = 'half-written'")
        raise RuntimeError("scrub failed")

    monkeypatch.setattr(database, "_scrub_assistant_chat_rows", boom)
    with pytest.raises(RuntimeError, match="scrub failed"):
        migrate_sanitize_existing_chat_messages_once(path)

    assert _content(path, row_id) == "<think>x</think>kept"
    assert _journal(path) == [("failed", "error", "RuntimeError: scrub failed")]

    monkeypatch.undo()
    migrate_sanitize_existing_chat_messages_once(path)
    assert _content(path, row_id) == "kept"
    assert _journal(path)[-1] == ("succeeded", "ok", "assistant rows rewritten: 1")
    assert _ok_rows(path) == 1


def test_missing_chat_messages_table_journals_ok(tmp_path):
    path = str(tmp_path / "bare.db")
    with sqlite3.connect(path) as conn:
        conn.execute(MIGRATION_JOURNAL_DDL)
        conn.commit()

    migrate_sanitize_existing_chat_messages_once(path)

    assert _journal(path) == [("succeeded", "ok", "assistant rows rewritten: 0")]
