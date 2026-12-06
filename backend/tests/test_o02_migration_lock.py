"""Concurrent startup must serialize the wiki lint schema decision."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from app.models import database

_OLD_LINT_DDL = """
CREATE TABLE wiki_lint_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vault_id INTEGER NOT NULL,
    finding_type TEXT NOT NULL CHECK (finding_type IN (
        'contradiction','stale','orphan','missing_page',
        'unsupported_claim','duplicate_entity','weak_provenance')),
    severity TEXT NOT NULL DEFAULT 'medium' CHECK (severity IN (
        'low','medium','high','critical')),
    title TEXT NOT NULL,
    details TEXT DEFAULT '',
    related_page_ids_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_type(related_page_ids_json) = 'array'),
    related_claim_ids_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_type(related_claim_ids_json) = 'array'),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
        'open','acknowledged','resolved','dismissed')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def test_concurrent_run_migrations_preserves_origin_and_rebuilds_once(tmp_path):
    db = str(tmp_path / "migration.db")
    database.run_migrations(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DROP TABLE wiki_lint_findings")
        conn.execute(_OLD_LINT_DDL)
        conn.execute(
            "INSERT INTO wiki_lint_findings (id, vault_id, finding_type, title) "
            "VALUES (1, 1, 'orphan', 'survivor')"
        )

    # Both full runners reach the origin migration. Pause the first immediately
    # before BEGIN until the second is also about to BEGIN. On the old code
    # both have already read the old schema; on the fixed code neither has.
    second_at_begin = threading.Event()
    first_finished = threading.Event()
    local = threading.local()
    role_lock = threading.Lock()
    roles = iter((1, 2))
    real_connect = sqlite3.connect
    real_migrate = database.migrate_wiki_lint_findings_origin_auto_resolved

    class ConnectionProxy:
        def __init__(self, conn, role):
            object.__setattr__(self, "_conn", conn)
            object.__setattr__(self, "_role", role)

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def __setattr__(self, name, value):
            setattr(self._conn, name, value)

        def execute(self, sql, *args):
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                if self._role == 1:
                    if not second_at_begin.wait(15):
                        raise TimeoutError(
                            "second origin connection never reached BEGIN"
                        )
                else:
                    second_at_begin.set()
                    if not first_finished.wait(15):
                        raise TimeoutError("first origin migration did not finish")
            return self._conn.execute(sql, *args)

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        role = getattr(local, "role", None)
        return ConnectionProxy(conn, role) if role else conn

    def coordinated_migration(path):
        with role_lock:
            role = next(roles)
        local.role = role
        try:
            real_migrate(path)
            if role == 1:
                # Simulate a legitimate writer after the first migration. The
                # second startup must not overwrite this newly assigned origin.
                with closing(real_connect(path)) as conn, conn:
                    conn.execute(
                        "UPDATE wiki_lint_findings SET origin='curator' WHERE id=1"
                    )
        finally:
            local.role = None
            if role == 1:
                first_finished.set()

    with (
        patch.object(database.sqlite3, "connect", side_effect=connect),
        patch.object(
            database,
            "migrate_wiki_lint_findings_origin_auto_resolved",
            side_effect=coordinated_migration,
        ),
    ):
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(database.run_migrations, db) for _ in range(2)]
            for future in futures:
                future.result(timeout=60)

    with closing(real_connect(db)) as conn:
        assert conn.execute(
            "SELECT id, title, origin FROM wiki_lint_findings"
        ).fetchall() == [(1, "survivor", "curator")]
        assert conn.execute(
            "SELECT phase, outcome FROM migration_journal "
            "WHERE migration_name = ? AND outcome = 'ok' ORDER BY id",
            ("migrate_wiki_lint_findings_origin_auto_resolved",),
        ).fetchall() == [("start", "ok"), ("succeeded", "ok")]
        assert (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE name = '_wiki_lint_findings_old'"
            ).fetchone()
            is None
        )
