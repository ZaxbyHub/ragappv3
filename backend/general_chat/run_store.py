"""Durable admission intents and project fences for isolated jobs."""

import hashlib
from contextlib import closing

from .store import GeneralStore

PAGE_SIZE = 100


def owner_digest(owner: str) -> str:
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()


def _project_digest(owner_hash: str, project: str) -> str:
    return GeneralStore._deletion_digest(owner_hash, "run-project", project)


def _schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS gc_run_intents (id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL, grant_digest TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS gc_run_fences (owner TEXT NOT NULL, project_id TEXT NOT NULL, PRIMARY KEY(owner, project_id))")
    conn.execute("CREATE TABLE IF NOT EXISTS gc_run_history (owner TEXT NOT NULL, project_id TEXT NOT NULL, PRIMARY KEY(owner, project_id))")
    conn.execute("CREATE TABLE IF NOT EXISTS gc_run_control (id INTEGER PRIMARY KEY CHECK(id=1), stopped INTEGER NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO gc_run_control VALUES (1, 0)")


def admit(store: GeneralStore, run_id: str, owner: str, project: str, grant: str) -> bool:
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        if (conn.execute("SELECT stopped FROM gc_run_control WHERE id=1").fetchone()[0]
                or conn.execute("SELECT 1 FROM gc_run_fences WHERE owner=? AND project_id=?", (owner, project)).fetchone()):
            return False
        with closing(store._ledger()) as ledger, ledger:
            # A launch can already hold a snapshot when the independent
            # deletion record commits but the local fence rolls back. Check the
            # durable decision while still holding the controller write lock.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gc_projects'").fetchone():
                row = conn.execute("SELECT owner FROM gc_projects WHERE id=?", (project,)).fetchone()
                if row and (owner_digest(row[0]) != owner or store._project_deleted(ledger, row[0], project)):
                    return False
            conn.execute("INSERT INTO gc_run_intents VALUES (?, ?, ?, ?)", (run_id, owner, project, grant))
            # Before sending a start, remember that this project may have receipts.
            # One digest per project survives restoring an older controller DB.
            ledger.execute("INSERT OR IGNORE INTO run_projects VALUES (?)", (_project_digest(owner, project),))
        return True


def fence_deletion(conn, owner: str, project: str, *, replay: bool = False) -> bool:
    """Called inside the project DELETE transaction, serialized with admit()."""
    _schema(conn)
    key = (owner_digest(owner), project)
    # An independent deletion ledger can survive rollback of the local DB.
    # Replayed deletions are final. Startup still reconciles restored intents.
    if not replay and conn.execute("SELECT 1 FROM gc_run_intents WHERE owner=? AND project_id=?", key).fetchone():
        return False
    conn.execute("INSERT OR IGNORE INTO gc_run_fences VALUES (?, ?)", key)
    return True


def active(store: GeneralStore, after: str = "", scope: tuple[str, str] | None = None) -> list[dict]:
    """Keyset pages stay valid when earlier rows are settled during a sweep."""
    with store._connection() as conn:
        _schema(conn)
        if scope is None:
            rows = conn.execute("SELECT * FROM gc_run_intents WHERE id>? ORDER BY id LIMIT ?", (after, PAGE_SIZE))
        else:
            rows = conn.execute(
                "SELECT * FROM gc_run_intents WHERE id>? AND owner=? AND project_id=? ORDER BY id LIMIT ?",
                (after, *scope, PAGE_SIZE),
            )
        return [dict(row) for row in rows]


def stop(store: GeneralStore) -> bool:
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        conn.execute("UPDATE gc_run_control SET stopped=1 WHERE id=1")
        return conn.execute("SELECT 1 FROM gc_run_intents LIMIT 1").fetchone() is not None


def resume(store: GeneralStore) -> bool:
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        if conn.execute("SELECT 1 FROM gc_run_intents LIMIT 1").fetchone():
            return False
        conn.execute("UPDATE gc_run_control SET stopped=0 WHERE id=1")
        return True


def find(store: GeneralStore, run_id: str, owner: str) -> dict | None:
    with store._connection() as conn:
        _schema(conn)
        row = conn.execute("SELECT * FROM gc_run_intents WHERE id=? AND owner=?", (run_id, owner)).fetchone()
        return dict(row) if row else None


def finish(store: GeneralStore, run_id: str, owner: str, project: str) -> None:
    finish_many(store, owner, project, [run_id])


def finish_many(store: GeneralStore, owner: str, project: str, run_ids: list[str]) -> None:
    """Settle only matching intents. Retain a deletion marker, never the grant."""
    if not run_ids:
        return
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        removed = conn.executemany(
            "DELETE FROM gc_run_intents WHERE id=? AND owner=? AND project_id=?",
            [(run_id, owner, project) for run_id in run_ids],
        )
        if removed.rowcount:
            conn.execute("INSERT OR IGNORE INTO gc_run_history VALUES (?, ?)", (owner, project))


def settle(store: GeneralStore, intents: list[dict]) -> int:
    """Remember projects that may need supervisor cleanup after deletion."""
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        count = 0
        for item in intents:
            removed = conn.execute(
                "DELETE FROM gc_run_intents WHERE id=:id AND owner=:owner AND project_id=:project_id "
                "AND grant_digest=:grant_digest", item,
            )
            if removed.rowcount:
                conn.execute("INSERT OR IGNORE INTO gc_run_history VALUES (:owner, :project_id)", item)
                count += 1
        return count


def record_purge(conn, ledger, owner: str, project: str) -> None:
    """Share the tombstone transaction. A never-run project needs no supervisor."""
    key = (owner_digest(owner), project)
    if ledger.execute("SELECT 1 FROM run_projects WHERE digest=?", (_project_digest(*key),)).fetchone():
        # The user may be deleting a restored project before its first local run.
        conn.execute("INSERT OR IGNORE INTO gc_run_history VALUES (?, ?)", key)
    elif not conn.execute("SELECT 1 FROM gc_run_history WHERE owner=? AND project_id=?", key).fetchone():
        return
    ledger.execute("INSERT OR IGNORE INTO run_purges VALUES (?, ?)", key)


def replay_purges(conn, ledger) -> None:
    """Recover cleanup keys that may be newer than every local run table."""
    _schema(conn)
    for key in ledger.execute("SELECT owner_digest, project_id FROM run_purges"):
        conn.execute("INSERT OR IGNORE INTO gc_run_fences VALUES (?, ?)", key)
        conn.execute("INSERT OR IGNORE INTO gc_run_history VALUES (?, ?)", key)


def pending_purges(store: GeneralStore) -> list[dict]:
    """A fence alone is insufficient. Project deletion must have committed."""
    with store._connection() as conn:
        _schema(conn)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gc_projects'").fetchone():
            return []
        return [dict(row) for row in conn.execute(
            """SELECT h.owner, h.project_id FROM gc_run_history h
               JOIN gc_run_fences f ON f.owner=h.owner AND f.project_id=h.project_id
               WHERE NOT EXISTS (SELECT 1 FROM gc_projects p WHERE p.id=h.project_id)
               AND NOT EXISTS (SELECT 1 FROM gc_run_intents i
                               WHERE i.owner=h.owner AND i.project_id=h.project_id)
               LIMIT 20"""
        )]


def purged(store: GeneralStore, owner: str, project: str) -> None:
    with store._connection() as conn:
        _schema(conn)
        conn.execute("DELETE FROM gc_run_history WHERE owner=? AND project_id=?", (owner, project))
        # Only a verified, idempotent forget_project reply reaches this point.
        # A crash between commits can cause a retry, never a lost cleanup.
        with closing(store._ledger()) as ledger, ledger:
            ledger.execute("DELETE FROM run_purges WHERE owner_digest=? AND project_id=?", (owner, project))
            ledger.execute("DELETE FROM run_projects WHERE digest=?", (_project_digest(owner, project),))


def reject_start(store: GeneralStore, run_id: str, owner: str, project: str, grant: str) -> bool:
    """Clear only the exact admission row rejected before a runner job existed."""
    return settle(store, [{"id": run_id, "owner": owner, "project_id": project, "grant_digest": grant}]) == 1
