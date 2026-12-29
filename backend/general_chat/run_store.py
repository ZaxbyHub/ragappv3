"""Durable admission intents and project fences for isolated jobs."""

from .store import GeneralStore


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
        conn.execute("INSERT INTO gc_run_intents VALUES (?, ?, ?, ?)", (run_id, owner, project, grant))
        return True


def fence(store: GeneralStore, owner: str, project: str) -> list[dict]:
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        conn.execute("INSERT OR IGNORE INTO gc_run_fences VALUES (?, ?)", (owner, project))
        return [dict(row) for row in conn.execute("SELECT * FROM gc_run_intents WHERE owner=? AND project_id=?", (owner, project))]


def active(store: GeneralStore) -> list[dict]:
    with store._connection() as conn:
        _schema(conn)
        return [dict(row) for row in conn.execute("SELECT * FROM gc_run_intents LIMIT 1001")]


def stop(store: GeneralStore) -> list[dict]:
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        conn.execute("UPDATE gc_run_control SET stopped=1 WHERE id=1")
        return [dict(row) for row in conn.execute("SELECT * FROM gc_run_intents LIMIT 1001")]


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


def reject_start(store: GeneralStore, run_id: str, owner: str, project: str, grant: str) -> bool:
    """Clear only the exact admission row rejected before a runner job existed."""
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn)
        cursor = conn.execute(
            "DELETE FROM gc_run_intents WHERE id=? AND owner=? AND project_id=? AND grant_digest=?",
            (run_id, owner, project, grant),
        )
        return cursor.rowcount == 1
