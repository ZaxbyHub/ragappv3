"""Regression coverage for the assign_tags rollback path (issue #1410, F-002).

The fix for #1410 wraps the assign_tags insert loop + commit in
try/except with an explicit ``rollback()`` and re-raise, so a mid-batch
failure never leaves a partial write. The frozen acceptance spec
(meridian_audit/test_b1222.py) declines over-limit requests at the schema
boundary before the store runs, so it never exercises this path. This test
injects a failure INSIDE the loop (after at least one successful insert) and
proves the rollback: the error propagates, the write transaction is ended,
and a later commit on the same connection persists zero rows.

Discrimination: with the try/except+rollback removed, the injected exception
still propagates, but the transaction is left open and the first insert is
still pending — ``conn.in_transaction`` is True and the pending row is visible
to a same-connection query. With the rollback present, both assertions hold
(transaction ended, zero rows). The test therefore fails on the pre-fix tree
and passes on the fixed tree.

Self-contained: plain pytest, in-memory sqlite built from the application's
own SCHEMA, direct TagStore use (no HTTP layer).
"""

import sqlite3
import sys

# Stub optional heavy deps exactly like test_b1222.py so importing the store
# is cheap in CI.
try:
    import lancedb  # noqa: F401
except ImportError:
    import types

    sys.modules["lancedb"] = types.ModuleType("lancedb")
try:
    import pyarrow  # noqa: F401
except ImportError:
    import types

    sys.modules["pyarrow"] = types.ModuleType("pyarrow")

import pytest

from app.models.database import SCHEMA
from app.services.tag_store import TagStore


def _build_connection():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO vaults (id, name, description) VALUES (2, 'Write Vault', 'w')"
    )
    conn.commit()
    return conn


def _seed_file(conn, vault_id=2, name="f.txt"):
    cur = conn.execute(
        "INSERT INTO files (vault_id, file_path, file_name, file_size, status) "
        "VALUES (?, ?, ?, ?, 'indexed')",
        (vault_id, f"/uploads/{name}", name, 10),
    )
    conn.commit()
    return cur.lastrowid


def _make_tag_sql(conn, vault_id, name):
    cur = conn.execute(
        "INSERT INTO tags (vault_id, name, color, created_at, updated_at) "
        "VALUES (?, ?, '', '', '')",
        (vault_id, name),
    )
    conn.commit()
    return cur.lastrowid


def _document_tag_count(conn, file_id):
    return conn.execute(
        "SELECT COUNT(*) FROM document_tags WHERE file_id = ?", (file_id,)
    ).fetchone()[0]


def test_assign_tags_rolls_back_partial_batch_on_mid_loop_failure():
    """A failure after the first successful insert rolls the whole batch back."""
    conn = _build_connection()
    try:
        file_id = _seed_file(conn)
        tag_a = _make_tag_sql(conn, 2, "keep")
        tag_b = _make_tag_sql(conn, 2, "boom")

        # Inject a failure on the SECOND insert only: the first (tag_a) succeeds,
        # the second (tag_b) aborts. RAISE(ABORT) overrides INSERT OR IGNORE.
        conn.execute(
            f"CREATE TRIGGER abort_second BEFORE INSERT ON document_tags "
            f"WHEN NEW.tag_id = {tag_b} "
            f"BEGIN SELECT RAISE(ABORT, 'injected mid-batch failure'); END"
        )
        conn.commit()

        store = TagStore(conn)
        with pytest.raises(sqlite3.DatabaseError):
            store.assign_tags(2, [file_id], [tag_a, tag_b])

        # The rollback ended the write transaction and discarded the first insert.
        assert conn.in_transaction is False
        assert _document_tag_count(conn, file_id) == 0

        # A later commit on the same connection persists nothing.
        conn.commit()
        assert _document_tag_count(conn, file_id) == 0
    finally:
        conn.close()


def test_assign_tags_commits_when_no_failure():
    """Control: without an injected failure the batch commits normally."""
    conn = _build_connection()
    try:
        file_id = _seed_file(conn)
        tag_a = _make_tag_sql(conn, 2, "ok-a")
        tag_b = _make_tag_sql(conn, 2, "ok-b")

        store = TagStore(conn)
        created = store.assign_tags(2, [file_id], [tag_a, tag_b])

        assert created == 2
        assert conn.in_transaction is False
        assert _document_tag_count(conn, file_id) == 2
    finally:
        conn.close()