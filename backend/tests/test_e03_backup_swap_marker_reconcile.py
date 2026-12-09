"""T-C regression tests for backup/index-swap marker reconciliation."""

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import lancedb
import pytest

from app.models import migration_journal
from scripts import backup_set

KEY = b"0123456789abcdef0123456789abcdef"


def _database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO files VALUES (1, 'file-1')")
        conn.execute(migration_journal.MIGRATION_JOURNAL_DDL)
        conn.commit()
    finally:
        conn.close()


def _provider():
    return KEY, "v1"


class _Tags:
    def __init__(self):
        self.created = []
        self.deleted = []

    def create(self, tag, version):
        self.created.append((tag, version))

    def delete(self, tag):
        self.deleted.append(tag)


class _Table:
    def __init__(self):
        self.version = 1
        self.tags = _Tags()


class _LiveDB:
    def __init__(self, table):
        self.table = table

    def open_table(self, _name):
        return self.table

    def list_tables(self, page_token=None):
        assert page_token is None
        return SimpleNamespace(tables=["chunks"], page_token=None)


def _write_state():
    return backup_set._WriteState(
        {}, None, [], None, None, None, lambda _state: None, None
    )


def test_legacy_positional_write_state_defaults_swap_state_to_none():
    state = _write_state()

    assert state.swap_state is None


def test_live_generation_and_swap_state_share_one_explicit_read_transaction(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "app.db"
    _database(db_path)
    calls = []
    real_read_generation = backup_set._read_generation_binding

    def read_generation(conn):
        calls.append(("generation", conn, conn.in_transaction))
        return real_read_generation(conn)

    def read_swap_state(conn, *, store, table_name):
        calls.append(("swap_state", conn, conn.in_transaction))
        assert store == "vector_store"
        assert table_name == "chunks"
        return {"markers": [], "debts": []}

    monkeypatch.setattr(backup_set, "_read_generation_binding", read_generation)
    monkeypatch.setattr(
        backup_set.migration_journal, "read_index_swap_state", read_swap_state
    )
    monkeypatch.setattr(backup_set, "scan_tagged_refs", lambda *_args, **_kwargs: {})
    state = _write_state()
    state.swap_state = {"markers": [], "debts": []}

    verdict = backup_set._reconcile_vector_refs(state, db_path, tmp_path / "lancedb")

    assert verdict.action == "publish"
    assert [call[0] for call in calls] == ["generation", "swap_state"] or [
        call[0] for call in calls
    ] == ["swap_state", "generation"]
    assert len({id(call[1]) for call in calls}) == 1
    assert all(in_transaction for _name, _conn, in_transaction in calls)


def test_snapshot_metadata_and_resnapshot_swap_state_use_the_same_bytes(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "app.db"
    _database(db_path)
    lancedb_dir = tmp_path / "lancedb"
    lancedb_dir.mkdir()
    (lancedb_dir / "store.data").write_bytes(b"snapshot tree")
    monkeypatch.setattr(backup_set.settings, "data_dir", tmp_path)
    table = _Table()
    snapshot_bytes = []
    generation_bytes = []
    file_id_bytes = []
    swap_bytes = []
    reconciliation_states = []

    original_snapshot = backup_set.snapshot_sqlite
    original_generation = backup_set._snapshot_generation_binding
    original_ids = backup_set.sqlite_file_ids_from_bytes
    original_swap = backup_set._snapshot_swap_state

    def snapshot(path):
        result = original_snapshot(path)
        snapshot_bytes.append(result)
        if len(snapshot_bytes) == 1:
            conn = sqlite3.connect(path)
            try:
                conn.execute("INSERT INTO files VALUES (2, 'file-2')")
                conn.commit()
            finally:
                conn.close()
        return result

    def generation(data):
        generation_bytes.append(data)
        return original_generation(data)

    def file_ids(data):
        file_id_bytes.append(data)
        return original_ids(data)

    def swap_state(data):
        swap_bytes.append(data)
        return original_swap(data)

    def reconcile(state, _live_db, _live_lancedb):
        reconciliation_states.append((state.swap_state, state.snapshot_ids))
        if len(reconciliation_states) == 1:
            return backup_set._ReconcileVerdict(
                "resnapshot", set(), 0, {}, "test resnapshot"
            )
        return backup_set._ReconcileVerdict("publish", set(), 0, {}, "stable")

    monkeypatch.setattr(backup_set, "snapshot_sqlite", snapshot)
    monkeypatch.setattr(backup_set, "_snapshot_generation_binding", generation)
    monkeypatch.setattr(backup_set, "sqlite_file_ids_from_bytes", file_ids)
    monkeypatch.setattr(backup_set, "_snapshot_swap_state", swap_state)
    monkeypatch.setattr(backup_set, "_reconcile_vector_refs", reconcile)

    backup_set._write_set(
        tmp_path / "staging",
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": table},
        vault_dirs=(),
        draft_room_dir=None,
        key_provider=_provider,
        created_tags=[],
    )

    assert len(reconciliation_states) == 2
    assert len(snapshot_bytes) == 2
    assert generation_bytes == file_id_bytes == swap_bytes == snapshot_bytes
    assert reconciliation_states[0][0] == {"markers": [], "debts": []}
    assert reconciliation_states[1][0] == {"markers": [], "debts": []}
    assert reconciliation_states[0][1] == {"1"}
    assert reconciliation_states[1][1] == {"1", "2"}


def test_stale_pre_drop_marker_is_closed_by_exact_id_and_forces_restart(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "app.db"
    _database(db_path)
    marker = {
        "swap_id": 42,
        "store": "vector_store",
        "table_name": "chunks",
        "owner_pid": 999999,
        "owner_proof": None,
        "stage": "swap_started",
        "active": True,
        "outcome": None,
        "required_facts": ["table", "generation"],
        "intent": None,
    }
    close_calls = []

    monkeypatch.setattr(backup_set, "scan_tagged_refs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        backup_set.migration_journal,
        "read_index_swap_state",
        lambda *_args, **_kwargs: {"markers": [marker], "debts": []},
    )
    monkeypatch.setattr(
        migration_journal, "inspect_index_swap_owner", lambda *_args, **_kwargs: "dead"
    )
    monkeypatch.setattr(
        migration_journal,
        "index_swap_preflight_token",
        lambda _conn, *, swap_id: f"token-{swap_id}",
    )

    def close_stale(conn, **kwargs):
        close_calls.append((conn, kwargs))
        return True

    def refreshed_state(_db_path, *, store, table_name):
        assert store == "vector_store"
        assert table_name == "chunks"
        return {"markers": [], "debts": []}

    monkeypatch.setattr(migration_journal, "close_stale_index_swap", close_stale)
    monkeypatch.setattr(
        migration_journal, "read_index_swap_state_path", refreshed_state
    )
    monkeypatch.setattr(
        backup_set,
        "_snapshot_swap_state",
        lambda _bytes: {"markers": [], "debts": []},
    )
    state = _write_state()
    state.snapshot_ids = set()
    state.swap_state = {"markers": [], "debts": []}

    verdict = backup_set._reconcile_vector_refs(state, db_path, tmp_path / "lancedb")

    assert verdict.action == "restart"
    assert len(close_calls) == 1
    _conn, kwargs = close_calls[0]
    assert kwargs["swap_id"] == 42
    assert kwargs["store_path"] == (tmp_path / "lancedb").resolve()
    assert kwargs["expected_marker"] == marker
    assert kwargs["preflight_token"] == "token-42"


def test_stale_pre_drop_marker_restarts_then_publishes_fresh_snapshot(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "app.db"
    _database(db_path)
    lancedb_dir = tmp_path / "lancedb"
    lancedb_dir.mkdir()
    (lancedb_dir / "store.data").write_bytes(b"live store")
    conn = sqlite3.connect(db_path)
    try:
        swap_id = migration_journal.begin_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
    finally:
        conn.close()

    table = _Table()
    monkeypatch.setattr(backup_set.settings, "data_dir", tmp_path)
    monkeypatch.setattr(lancedb, "connect", lambda _path: _LiveDB(table))
    monkeypatch.setattr(backup_set, "scan_tagged_refs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        migration_journal,
        "inspect_index_swap_owner",
        lambda *_args, **_kwargs: "dead",
    )
    monkeypatch.setattr(migration_journal, "_owner_probe_pid", lambda _pid: False)
    snapshots = []
    original_snapshot = backup_set.snapshot_sqlite

    def snapshot(path):
        snapshots.append(path)
        return original_snapshot(path)

    monkeypatch.setattr(backup_set, "snapshot_sqlite", snapshot)
    manifest_path = backup_set.create_backup_set(
        tmp_path / "set",
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": table},
        key_provider=_provider,
    )

    conn = sqlite3.connect(db_path)
    try:
        marker = migration_journal.read_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
    finally:
        conn.close()
    assert marker is None
    assert swap_id > 0
    assert len(snapshots) == 2
    assert len(table.tags.created) == 2
    assert [tag for tag, _version in table.tags.created[:1]] == table.tags.deleted
    assert len(table.tags.deleted) == 1
    assert manifest_path.exists()


def test_terminal_post_drop_debt_rolls_back_every_backup_tag_before_refusal(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "app.db"
    _database(db_path)
    monkeypatch.setattr(backup_set.settings, "data_dir", tmp_path)
    lancedb_dir = tmp_path / "lancedb"
    lancedb_dir.mkdir()
    (lancedb_dir / "store.data").write_bytes(b"live store")
    table = _Table()
    monkeypatch.setattr(lancedb, "connect", lambda _path: _LiveDB(table))
    monkeypatch.setattr(backup_set, "scan_tagged_refs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        backup_set,
        "_snapshot_swap_state",
        lambda _bytes: {"markers": [], "debts": []},
    )
    monkeypatch.setattr(
        backup_set.migration_journal,
        "read_index_swap_state",
        lambda *_args, **_kwargs: {
            "markers": [],
            "debts": [
                {
                    "swap_id": 9,
                    "store": "vector_store",
                    "table_name": "chunks",
                    "facts": ["table", "generation"],
                }
            ],
        },
    )

    with pytest.raises(backup_set.BackupError, match="reconciliation exhausted"):
        backup_set.create_backup_set(
            tmp_path / "set",
            lancedb_dir=lancedb_dir,
            lancedb_tables={"chunks": table},
            key_provider=_provider,
        )

    assert len(table.tags.created) == backup_set._VECTOR_REF_ATTEMPTS
    assert [tag for tag, _version in table.tags.created] == table.tags.deleted
    assert len(set(table.tags.deleted)) == backup_set._VECTOR_REF_ATTEMPTS


def test_quiescent_legacy_state_does_not_claim_or_create_swap_lock(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "app.db"
    _database(db_path)
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    monkeypatch.setattr(backup_set.settings, "data_dir", tmp_path)
    monkeypatch.setattr(backup_set, "scan_tagged_refs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        backup_set.migration_journal,
        "read_index_swap_state",
        lambda *_args, **_kwargs: {"markers": [], "debts": []},
    )

    state = _write_state()
    state.snapshot_ids = {"1"}
    state.generation = None
    state.swap_state = {"markers": [], "debts": []}
    verdict = backup_set._reconcile_vector_refs(state, db_path, store_path)

    assert verdict.action == "publish"
    assert not (store_path / "index_swap.lock").exists()
