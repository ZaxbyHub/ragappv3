"""Issue #1248: the boot-time chat-history scrub runs once per database."""

import sqlite3

from app.models.database import init_db, run_migrations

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
