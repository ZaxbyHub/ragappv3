"""An origin migration parity failure reports the state left by rollback."""

import sqlite3
from contextlib import closing

import pytest

from app.models import database


def test_origin_parity_failure_restores_source_table_and_journals_error(tmp_path, monkeypatch):
    path = str(tmp_path / "wiki.db")
    database.run_migrations(path)
    connect = sqlite3.connect
    with closing(connect(path)) as conn, conn:
        conn.execute("ALTER TABLE wiki_lint_findings DROP COLUMN origin")
        conn.execute(
            "INSERT INTO wiki_lint_findings (id, vault_id, finding_type, title) "
            "VALUES (1, 1, 'orphan', 'legacy finding')"
        )

    class DropCopiedRows(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.lstrip().startswith("INSERT INTO wiki_lint_findings") and (
                "FROM _wiki_lint_findings_old" in sql
            ):
                sql = sql.rstrip() + " WHERE 0"
            return super().execute(sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(
            database.sqlite3,
            "connect",
            lambda *args, **kwargs: connect(*args, factory=DropCopiedRows, **kwargs),
        )
        with pytest.raises(RuntimeError, match=r"row-count parity failed \(1 -> 0\)\.$") as error:
            database.migrate_wiki_lint_findings_origin_auto_resolved(path)

    with closing(connect(path)) as conn:
        assert conn.execute("SELECT id, title FROM wiki_lint_findings").fetchall() == [
            (1, "legacy finding")
        ]
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = '_wiki_lint_findings_old'"
        ).fetchone() is None
        assert conn.execute(
            "SELECT detail FROM migration_journal WHERE migration_name = ? AND phase = 'failed'",
            ("migrate_wiki_lint_findings_origin_auto_resolved",),
        ).fetchone() == (f"RuntimeError: {error.value}",)
