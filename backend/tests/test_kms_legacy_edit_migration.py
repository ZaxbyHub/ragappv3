"""Legacy KMS edits survive startup and unchanged saves remain refreshable."""

import sqlite3
from contextlib import contextmanager

from app.models.database import (
    init_db,
    migrate_add_files_parsed_text,
    migrate_add_kms_content_edit_marker,
    run_migrations,
)
from app.services.content_classifiers import entry_summary
from app.services.kms_store import KMSStore


@contextmanager
def _connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def test_legacy_backfill_runs_once_and_preserves_possible_edits(tmp_path):
    path = str(tmp_path / "legacy.db")
    with _connect(path) as conn:
        # This is the pre-marker KMS table, created before startup migrations.
        conn.execute("""
            CREATE TABLE kms_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vault_id INTEGER NOT NULL,
                file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                summary TEXT DEFAULT '',
                tags_json TEXT DEFAULT '[]',
                source_type TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'draft',
                created_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_compiled_at TIMESTAMP,
                UNIQUE(vault_id, slug)
            )
        """)
    init_db(path)
    migrate_add_files_parsed_text(path)
    with _connect(path) as conn:
        source_rows = [
            (1, 1, "1.txt", "source title", 1, "indexed", "source body",
             "2000-01-01T00:00:00", "2000-01-01T00:00:00"),
            (2, 1, "2.txt", "unknown title", 1, "indexed", "unknown body",
             "2000-01-01T00:00:00", "2000-01-01T00:00:00"),
            (3, 1, "3.txt", "source title", 1, "indexed", "source body",
             "2000-01-01T00:00:00", "2000-01-01T00:00:00"),
            (4, 1, "4.txt", "summary title", 1, "indexed", "summary body",
             "2000-01-01T00:00:00", "2000-01-01T00:00:00"),
            (5, 1, "5.txt", "changed title", 1, "indexed", "changed body",
             "2000-01-02T00:00:00", "2000-01-02T00:00:00"),
            (6, 1, "6.txt", "missing parsed title", 1, "indexed", None,
             "2000-01-01T00:00:00", "2000-01-01T00:00:00"),
            (7, 2, "7.txt", "cross-vault title", 1, "indexed", "cross-vault body",
             "2000-01-01T00:00:00", "2000-01-01T00:00:00"),
        ]
        conn.executemany(
            "INSERT INTO files "
            "(id, vault_id, file_path, file_name, file_size, status, parsed_text, "
            "processed_at, modified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            source_rows,
        )
        conn.executemany(
            "INSERT INTO kms_entries "
            "(id, vault_id, file_id, slug, title, body, summary, tags_json, "
            "source_type, status, updated_at, last_compiled_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1, 1, "edited", "edited title", "edited body", "edited summary",
                 "[]", "document", "draft", "2000-01-02T00:00:00", "2000-01-01T00:00:00"),
                (2, 1, 2, "unknown", "unknown title", "unknown body", "unknown summary",
                 "[]", "document", "draft", "2000-01-01T00:00:00", None),
                (3, 1, 3, "approved", "source title", "source body", entry_summary("source body"),
                 '["approved"]', "document", "published", "2000-01-02T00:00:00", "2000-01-01T00:00:00"),
                (4, 1, 4, "summary-edit", "summary title", "summary body", "manual summary",
                 "[]", "document", "draft", "2000-01-02T00:00:00", "2000-01-01T00:00:00"),
                (5, 1, 5, "source-changed", "changed title", "changed body", entry_summary("changed body"),
                 "[]", "document", "draft", "2000-01-03T00:00:00", "2000-01-01T00:00:00"),
                (6, 1, 6, "missing-parsed", "missing parsed title", "legacy body", "legacy summary",
                 "[]", "document", "draft", "2000-01-02T00:00:00", "2000-01-01T00:00:00"),
                (7, 1, 7, "cross-vault", "cross-vault title", "cross-vault body", entry_summary("cross-vault body"),
                 "[]", "document", "draft", "2000-01-02T00:00:00", "2000-01-01T00:00:00"),
                (8, 1, None, "manual", "manual title", "manual body", "manual summary",
                 "[]", "manual", "draft", "2000-01-02T00:00:00", None),
            ],
        )

    run_migrations(path)
    with _connect(path) as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(kms_entries)")}
        marker = info["content_edited_by_user"]
        assert marker["notnull"] == 1
        assert str(marker["dflt_value"]).strip("()'") == "0"
        rows = conn.execute(
            "SELECT id, content_edited_by_user FROM kms_entries ORDER BY id"
        ).fetchall()
        assert [(r["id"], r["content_edited_by_user"]) for r in rows] == [
            (1, 1), (2, 1), (3, 0), (4, 1), (5, 1), (6, 1), (7, 1), (8, 0),
        ]
        store = KMSStore(conn)
        saved = store.update_entry(
            3, 1, title="source title", body="source body",
            summary=entry_summary("source body"), tags=["approved"], status="published",
        )
        assert saved.status == "published"
        row = conn.execute("SELECT * FROM kms_entries WHERE id = 3").fetchone()
        assert row["updated_at"] > row["last_compiled_at"]
        assert row["content_edited_by_user"] == 0
        assert row["tags_json"] == '["approved"]'

    # A later startup must not reclassify this status/tag-only save as an edit.
    run_migrations(path)
    with _connect(path) as conn:
        store = KMSStore(conn)
        assert conn.execute(
            "SELECT content_edited_by_user FROM kms_entries WHERE id = 3"
        ).fetchone()[0] == 0
        refreshed = store.upsert_document_entry(1, 3, "new title", "new body", "new summary")
        assert (refreshed.title, refreshed.body, refreshed.summary, refreshed.status) == (
            "new title", "new body", "new summary", "published",
        )
        assert refreshed.tags == ["approved"]
        for entry_id in (1, 2, 4, 5, 6, 7):
            before = conn.execute("SELECT * FROM kms_entries WHERE id = ?", (entry_id,)).fetchone()
            saved = store.upsert_document_entry(1, entry_id, "new title", "new body", "new summary")
            after = conn.execute("SELECT * FROM kms_entries WHERE id = ?", (entry_id,)).fetchone()
            assert (saved.title, saved.body, saved.summary) == (
                before["title"], before["body"], before["summary"],
            )
            assert after["updated_at"] == before["updated_at"]
            assert after["last_compiled_at"] is not None
            if before["last_compiled_at"] is not None:
                assert after["last_compiled_at"] > before["last_compiled_at"]


def test_legacy_backfill_protects_when_source_schema_lacks_parsed_text(tmp_path):
    path = str(tmp_path / "missing-source-column.db")
    with _connect(path) as conn:
        conn.execute("""
            CREATE TABLE files (
                id INTEGER PRIMARY KEY,
                vault_id INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                processed_at TIMESTAMP,
                modified_at TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE kms_entries (
                id INTEGER PRIMARY KEY,
                vault_id INTEGER NOT NULL,
                file_id INTEGER,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                summary TEXT,
                source_type TEXT NOT NULL,
                updated_at TIMESTAMP,
                last_compiled_at TIMESTAMP
            )
        """)
        conn.execute(
            "INSERT INTO files VALUES (1, 1, 'same title', '2000-01-01T00:00:00', "
            "'2000-01-01T00:00:00')"
        )
        conn.execute(
            "INSERT INTO kms_entries VALUES "
            "(1, 1, 1, 'same title', 'same body', 'same summary', 'document', "
            "'2000-01-02T00:00:00', '2000-01-01T00:00:00')"
        )

    migrate_add_kms_content_edit_marker(path)
    with _connect(path) as conn:
        assert conn.execute(
            "SELECT content_edited_by_user FROM kms_entries WHERE id = 1"
        ).fetchone()[0] == 1


def test_null_summary_round_trip_does_not_freeze_document(tmp_path):
    path = str(tmp_path / "summary.db")
    run_migrations(path)
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO files (id, vault_id, file_path, file_name, file_size, status) "
            "VALUES (1, 1, 'one.txt', 'one.txt', 1, 'indexed')"
        )
        conn.commit()
        store = KMSStore(conn)
        entry = store.upsert_document_entry(1, 1, "source title", "source body", "")
        conn.execute("UPDATE kms_entries SET summary = NULL WHERE id = ?", (entry.id,))
        conn.commit()
        entry = store.get_entry(entry.id)
        assert entry.summary == ""
        saved = store.update_entry(
            entry.id, 1, title=entry.title, body=entry.body,
            summary=entry.summary, status="published",
        )
        assert saved.summary == ""
        assert conn.execute(
            "SELECT content_edited_by_user FROM kms_entries WHERE id = ?", (entry.id,)
        ).fetchone()[0] == 0
        refreshed = store.upsert_document_entry(1, 1, "new title", "new body", "new summary")
        assert (refreshed.title, refreshed.body, refreshed.summary, refreshed.status) == (
            "new title", "new body", "new summary", "published",
        )
