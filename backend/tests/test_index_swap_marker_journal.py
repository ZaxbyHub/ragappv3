"""T-B regression tests for durable index-swap journal and writer ownership."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.models import migration_journal as journal


def _database(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute(journal.MIGRATION_JOURNAL_DDL)
    conn.commit()
    return conn


def _state(conn: sqlite3.Connection) -> dict:
    return journal.read_index_swap_state(
        conn, store="vector_store", table_name="chunks"
    )


def _markers(state: dict) -> dict[int, dict]:
    return {int(marker["swap_id"]): marker for marker in state["markers"]}


def _debts(state: dict) -> dict[int, set[str]]:
    return {
        int(debt["swap_id"]): set(debt["facts"])
        for debt in state["debts"]
    }


def test_bare_marker_defaults_facts_is_durable_and_terminal_keeps_debt(tmp_path):
    path = tmp_path / "app.db"
    conn = _database(path)
    swap_id = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks", detail="bare fixture"
    )

    separate = sqlite3.connect(path)
    try:
        marker = journal.read_index_swap(
            separate, store="vector_store", table_name="chunks"
        )
        assert marker["swap_id"] == swap_id
        assert marker["stage"] == "swap_started"
        assert marker["owner_pid"] > 0
        assert marker["required_facts"] == ["table", "generation"]
    finally:
        separate.close()

    journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
    journal.end_index_swap(conn, swap_id=swap_id, outcome="failed")
    journal.end_index_swap(conn, swap_id=swap_id, outcome="succeeded")

    state = _state(conn)
    assert not _markers(state)[swap_id]["active"]
    assert _markers(state)[swap_id]["outcome"] == "failed"
    assert _debts(state)[swap_id] == {"table", "generation"}
    conn.close()


def test_newer_safe_swap_does_not_erase_exact_predecessor_debt(tmp_path):
    conn = _database(tmp_path / "app.db")
    old_id = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    journal.mark_index_swap_replacement_started(conn, swap_id=old_id)
    journal.end_index_swap(conn, swap_id=old_id, outcome="failed")

    new_id = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    journal.mark_index_swap_replacement_started(conn, swap_id=new_id)
    journal.record_index_swap_fact(
        conn, swap_id=new_id, fact="table", value={"rows": 4}, commit=False
    )
    journal.record_index_swap_fact(
        conn, swap_id=new_id, fact="generation", value=12, commit=False
    )
    journal.end_index_swap(conn, swap_id=new_id)
    state = _state(conn)
    assert _debts(state)[old_id] == {"table", "generation"}
    assert new_id not in _debts(state)

    journal.settle_index_swap_fact(
        conn,
        swap_id=old_id,
        fact="table",
        store="vector_store",
        table_name="chunks",
        evidence="successor validated canonical table",
    )
    assert _debts(_state(conn))[old_id] == {"generation"}
    journal.settle_index_swap_fact(
        conn,
        swap_id=old_id,
        fact="generation",
        store="vector_store",
        table_name="chunks",
        evidence="successor published generation",
    )
    assert old_id not in _debts(_state(conn))
    conn.close()


def test_schema_settlement_cannot_clear_inherited_identity_debt(tmp_path):
    conn = _database(tmp_path / "app.db")
    old_id = journal.begin_index_swap(
        conn,
        store="vector_store",
        table_name="chunks",
        required_facts=("table", "generation", "identity"),
    )
    journal.mark_index_swap_replacement_started(conn, swap_id=old_id)
    journal.end_index_swap(conn, swap_id=old_id, outcome="failed")

    for fact in ("table", "generation"):
        journal.settle_index_swap_fact(
            conn,
            swap_id=old_id,
            fact=fact,
            store="vector_store",
            table_name="chunks",
            evidence="schema-only successor proof",
        )
    assert _debts(_state(conn))[old_id] == {"identity"}

    journal.settle_index_swap_fact(
        conn,
        swap_id=old_id,
        fact="identity",
        store="vector_store",
        table_name="chunks",
        evidence="identity proof",
    )
    assert old_id not in _debts(_state(conn))
    conn.close()


def test_swap_ids_and_store_scope_are_validated(tmp_path):
    conn = _database(tmp_path / "app.db")
    with pytest.raises((ValueError, journal.IndexSwapJournalError)):
        journal.begin_index_swap(conn, store="bad:store", table_name="chunks")

    swap_id = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    with pytest.raises(journal.IndexSwapJournalError):
        journal.settle_index_swap_fact(
            conn,
            swap_id=swap_id + 100,
            fact="table",
            store="vector_store",
            table_name="chunks",
            evidence="wrong marker",
        )
    with pytest.raises(journal.IndexSwapJournalError):
        journal.settle_index_swap_fact(
            conn,
            swap_id=swap_id,
            fact="table",
            store="another_store",
            table_name="chunks",
            evidence="wrong store",
        )
    conn.close()


def test_unknown_or_malformed_relevant_rows_fail_closed(tmp_path):
    conn = _database(tmp_path / "app.db")
    conn.execute(
        "INSERT INTO migration_journal"
        " (migration_name, phase, outcome, detail)"
        " VALUES (?, ?, ?, ?)",
        ("index_swap:vector_store:chunks:77", "future_phase", "ok", "{}"),
    )
    conn.commit()
    with pytest.raises(journal.IndexSwapJournalError):
        _state(conn)

    conn.execute("DELETE FROM migration_journal")
    conn.execute(
        "INSERT INTO migration_journal"
        " (migration_name, phase, outcome, detail)"
        " VALUES (?, ?, ?, ?)",
        ("index_swap:vector_store:chunks:78", "swap_begin", "active", "not-json"),
    )
    conn.commit()
    with pytest.raises(journal.IndexSwapJournalError):
        journal.read_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
    conn.close()


def test_publish_and_fact_building_blocks_can_join_caller_transaction(tmp_path):
    conn = _database(tmp_path / "app.db")
    swap_id = journal.begin_index_swap(
        conn,
        store="vector_store",
        table_name="chunks",
        required_facts=("table", "generation", "identity"),
    )
    journal.record_index_swap_intent(
        conn, swap_id=swap_id, descriptor={"staging": "chunks_rebuild"}
    )
    conn.execute("BEGIN IMMEDIATE")
    generation_id = journal.publish_index_generation(
        conn,
        store="vector_store",
        table_name="chunks",
        detail="atomic swap",
        commit=False,
    )
    journal.record_index_swap_fact(
        conn, swap_id=swap_id, fact="generation", value=generation_id, commit=False
    )
    journal.record_index_swap_fact(
        conn,
        swap_id=swap_id,
        fact="identity",
        value={"model": "model-a", "dimension": 8},
        commit=False,
    )
    conn.rollback()
    journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)

    assert conn.execute(
        "SELECT COUNT(*) FROM migration_journal"
        " WHERE migration_name = 'index_generation:vector_store:chunks'"
    ).fetchone()[0] == 0
    assert "identity" in _debts(_state(conn))[swap_id]
    conn.close()


def test_read_only_path_reader_does_not_create_journal_or_sidecar(tmp_path):
    path = tmp_path / "app.db"
    sqlite3.connect(path).close()
    store_path = tmp_path / "lancedb"
    store_path.mkdir()

    state = journal.read_index_swap_state_path(
        path, store="vector_store", table_name="chunks"
    )

    assert state["markers"] == []
    assert state["debts"] == []
    check = sqlite3.connect(path)
    try:
        assert check.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='migration_journal'"
        ).fetchone() is None
    finally:
        check.close()
    assert sorted(p.name for p in store_path.iterdir()) == []


def test_writer_claim_proves_live_then_dead_without_reader_locking(tmp_path):
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    path = tmp_path / "app.db"
    conn = _database(path)
    claim_factory = journal.index_swap_owner_claim
    inspect = journal.inspect_index_swap_owner

    with claim_factory(store_path, timeout=0) as claim:
        swap_id = journal.begin_index_swap(
            conn,
            store="vector_store",
            table_name="chunks",
            owner_claim=claim,
        )
        marker = journal.read_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
        assert marker["owner_proof"] == claim.proof
        assert inspect(store_path, marker=marker) == "live"
        assert journal.read_index_swap_state_path(
            path, store="vector_store", table_name="chunks"
        )["markers"]
        assert (store_path / "index_swap.lock").exists()

    assert inspect(store_path, marker=marker) == "dead"
    conn.close()


def test_owner_inspection_never_creates_or_trusts_a_missing_or_replaced_lock(tmp_path):
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    marker = {
        "swap_id": 1,
        "store": "vector_store",
        "table_name": "chunks",
        "owner_pid": 1,
        "owner_proof": {
            "version": 1,
            "managed": True,
            "host": journal._host_identity(),
            "pid": 1,
            "boot_id": journal._kernel_boot_id(),
            "filesystem": journal._local_filesystem_identity(store_path),
            "sidecar_path": str((store_path / "index_swap.lock").resolve()),
            "sidecar_dev": 1,
            "sidecar_ino": 1,
        },
    }
    assert journal.inspect_index_swap_owner(store_path, marker=marker) == "unknown"
    assert not (store_path / "index_swap.lock").exists()


def test_managed_owner_is_probed_across_pid_namespace_identity(tmp_path):
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    conn = _database(tmp_path / "app.db")
    with journal.index_swap_owner_claim(store_path, timeout=0) as claim:
        swap_id = journal.begin_index_swap(
            conn,
            store="vector_store",
            table_name="chunks",
            owner_claim=claim,
        )
        marker = journal.read_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
        marker["owner_proof"] = dict(
            claim.proof,
            pid_namespace="other-namespace",
            host="other-host" if os.name != "nt" else journal._host_identity(),
        )
        expected = (
            "live"
            if os.name == "nt" or claim.proof["boot_id"]
            else "unknown"
        )
        assert journal.inspect_index_swap_owner(store_path, marker=marker) == expected
        assert swap_id == marker["swap_id"]
    conn.close()


def test_unsupported_local_store_refuses_writer_claim(tmp_path, monkeypatch):
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    monkeypatch.setattr(journal, "_local_filesystem_identity", lambda _path: None)
    with pytest.raises(journal.IndexSwapOwnershipError):
        with journal.index_swap_owner_claim(store_path, timeout=0):
            pytest.fail("unsupported store acquired a writer claim")


def test_bare_replacement_successor_validation_requires_held_claim_and_token(tmp_path):
    conn = _database(tmp_path / "app.db")
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    swap_id = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    begin_name = journal._swap_migration_name("vector_store", "chunks", swap_id)
    detail = conn.execute(
        "SELECT detail FROM migration_journal WHERE migration_name=?"
        " AND phase='swap_begin'",
        (begin_name,),
    ).fetchone()[0]
    payload = json.loads(detail)
    payload["owner_pid"] = owner.pid
    conn.execute(
        "UPDATE migration_journal SET detail=? WHERE migration_name=?"
        " AND phase='swap_begin'",
        (json.dumps(payload), begin_name),
    )
    conn.commit()
    journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
    marker = journal.read_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    token = journal.index_swap_preflight_token(conn, swap_id=swap_id)
    owner.terminate()
    owner.wait(timeout=10)
    with journal.index_swap_owner_claim(store_path, timeout=0) as claim:
        assert journal.validate_stale_replacement_successor(
            conn,
            swap_id=swap_id,
            store_path=store_path,
            owner_claim=claim,
            expected_marker=marker,
            preflight_token=token,
        )
        assert not journal.validate_stale_replacement_successor(
            conn,
            swap_id=swap_id,
            store_path=store_path,
            owner_claim=claim,
            expected_marker=marker,
            preflight_token="wrong-token",
        )
    assert journal.read_index_swap(
        conn, store="vector_store", table_name="chunks"
    )["active"]
    conn.close()


def test_live_bare_replacement_is_not_validated_as_stale_successor(tmp_path):
    conn = _database(tmp_path / "app.db")
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        swap_id = journal.begin_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
        begin_name = journal._swap_migration_name("vector_store", "chunks", swap_id)
        detail = conn.execute(
            "SELECT detail FROM migration_journal WHERE migration_name=?"
            " AND phase='swap_begin'",
            (begin_name,),
        ).fetchone()[0]
        payload = json.loads(detail)
        payload["owner_pid"] = owner.pid
        conn.execute(
            "UPDATE migration_journal SET detail=? WHERE migration_name=?"
            " AND phase='swap_begin'",
            (json.dumps(payload), begin_name),
        )
        conn.commit()
        journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
        marker = journal.read_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
        token = journal.index_swap_preflight_token(conn, swap_id=swap_id)
        with journal.index_swap_owner_claim(store_path, timeout=0) as claim:
            assert not journal.validate_stale_replacement_successor(
                conn,
                swap_id=swap_id,
                store_path=store_path,
                owner_claim=claim,
                expected_marker=marker,
                preflight_token=token,
            )
    finally:
        owner.terminate()
        owner.wait(timeout=10)
    conn.close()


def test_terminal_managed_owner_validation_requires_exact_marker_debt_and_held_claim(
    tmp_path,
):
    conn = _database(tmp_path / "app.db")
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    with journal.index_swap_owner_claim(store_path, timeout=0) as original_claim:
        swap_id = journal.begin_index_swap(
            conn,
            store="vector_store",
            table_name="chunks",
            required_facts=("table", "generation", "identity"),
            owner_claim=original_claim,
        )
        journal.record_index_swap_intent(
            conn, swap_id=swap_id, descriptor={"stage": "chunks_rebuild"}
        )
        journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
        journal.end_index_swap(conn, swap_id=swap_id, outcome="failed")
    terminal = _markers(_state(conn))[swap_id]
    expected_facts = {"table", "generation", "identity"}
    assert not terminal["active"]
    assert terminal["intent"] == {"stage": "chunks_rebuild"}

    with journal.index_swap_owner_claim(store_path, timeout=0) as claim:
        validate = journal.validate_terminal_index_swap_owner
        assert validate(
            conn,
            swap_id=swap_id,
            store_path=store_path,
            owner_claim=claim,
            expected_marker=terminal,
            expected_facts=expected_facts,
        )
        changed_intent = dict(terminal, intent={"stage": "different"})
        assert not validate(
            conn,
            swap_id=swap_id,
            store_path=store_path,
            owner_claim=claim,
            expected_marker=changed_intent,
            expected_facts=expected_facts,
        )
        assert not validate(
            conn,
            swap_id=swap_id,
            store_path=store_path,
            owner_claim=claim,
            expected_marker=terminal,
            expected_facts={"table", "generation"},
        )
        assert not validate(
            conn,
            swap_id=swap_id,
            store_path=tmp_path / "other-store",
            owner_claim=claim,
            expected_marker=terminal,
            expected_facts=expected_facts,
        )
        released_claim = claim

    assert not journal.validate_terminal_index_swap_owner(
        conn,
        swap_id=swap_id,
        store_path=store_path,
        owner_claim=released_claim,
        expected_marker=terminal,
        expected_facts=expected_facts,
    )
    assert _debts(_state(conn))[swap_id] == expected_facts
    conn.close()


def _old_intact_descriptor(conn: sqlite3.Connection) -> dict:
    conn.execute(
        "CREATE TABLE settings_kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
    )
    identity = {
        "embedding_model_id": "model-before",
        "embedding_dim": "4",
        "embedding_prefix_hash": "prefix-before",
    }
    conn.executemany(
        "INSERT INTO settings_kv (key, value) VALUES (?, ?)", identity.items()
    )
    generation = journal.publish_index_generation(
        conn,
        store="vector_store",
        table_name="chunks",
        detail="before swap",
    )
    canonical = {
        "row_count": 3,
        "schema": "c2NoZW1h",
        "schema_sha256": "schema-hash",
        "content_sha256": "canonical-hash",
        "table_version": 5,
    }
    return {
        "version": 1,
        "artifact_id": "artifact-before",
        "stage_table": "chunks_rebuild",
        "stage_version": 6,
        "row_count": 3,
        "schema": "c2NoZW1h",
        "schema_sha256": "schema-hash",
        "content_sha256": "stage-hash",
        "mutation_kind": "schema",
        "identity": None,
        "prior_identity": identity,
        "prior_generation": generation,
        "prior_canonical": canonical,
    }


def test_old_intact_resolution_is_exact_transactional_and_preserves_older_debt(
    tmp_path,
):
    conn = _database(tmp_path / "app.db")
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    older = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    journal.mark_index_swap_replacement_started(conn, swap_id=older)
    journal.end_index_swap(conn, swap_id=older, outcome="failed")
    for fact in ("table", "generation"):
        journal.settle_index_swap_fact(
            conn, swap_id=older, fact=fact, store="vector_store",
            table_name="chunks", evidence="older proof",
        )
    descriptor = _old_intact_descriptor(conn)
    with journal.index_swap_owner_claim(store_path, timeout=0) as claim:
        swap_id = journal.begin_index_swap(
            conn, store="vector_store", table_name="chunks",
            required_facts=("table", "generation", "identity"),
            owner_claim=claim,
        )
        journal.record_index_swap_intent(conn, swap_id=swap_id, descriptor=descriptor)
        journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
        journal.end_index_swap(conn, swap_id=swap_id, outcome="failed")
        marker = _markers(_state(conn))[swap_id]
        evidence = {
            "canonical_proof": descriptor["prior_canonical"],
            "identity": descriptor["prior_identity"],
            "generation": descriptor["prior_generation"],
        }
        conn.execute("BEGIN IMMEDIATE")
        journal.resolve_index_swap_old_intact(
            conn,
            swap_id=swap_id,
            store_path=store_path,
            owner_claim=claim,
            expected_marker=marker,
            descriptor=descriptor,
            evidence=evidence,
        )
        conn.commit()
    state = _state(conn)
    assert _debts(state) == {}
    resolved = _markers(state)[swap_id]
    assert not resolved["active"]
    assert resolved["outcome"] == "failed"
    assert resolved["old_intact"] == evidence
    assert older not in _debts(state)
    conn.close()


def test_old_intact_resolution_rejects_binding_drift_and_released_claim(tmp_path):
    conn = _database(tmp_path / "app.db")
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    descriptor = _old_intact_descriptor(conn)
    with journal.index_swap_owner_claim(store_path, timeout=0) as claim:
        swap_id = journal.begin_index_swap(
            conn, store="vector_store", table_name="chunks",
            required_facts=("table", "generation", "identity"),
            owner_claim=claim,
        )
        journal.record_index_swap_intent(conn, swap_id=swap_id, descriptor=descriptor)
        journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
        marker = _markers(_state(conn))[swap_id]
        drifted = dict(descriptor, prior_generation=descriptor["prior_generation"] + 1)
        evidence = {
            "canonical_proof": descriptor["prior_canonical"],
            "identity": descriptor["prior_identity"],
            "generation": descriptor["prior_generation"],
        }
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(journal.IndexSwapJournalError):
            journal.resolve_index_swap_old_intact(
                conn, swap_id=swap_id, store_path=store_path,
                owner_claim=claim, expected_marker=marker,
                descriptor=drifted, evidence=evidence,
            )
        conn.rollback()
        released_claim = claim

    marker = _markers(_state(conn))[swap_id]
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(journal.IndexSwapJournalError):
        journal.resolve_index_swap_old_intact(
            conn, swap_id=swap_id, store_path=store_path,
            owner_claim=released_claim, expected_marker=marker,
            descriptor=descriptor,
            evidence={
                "canonical_proof": descriptor["prior_canonical"],
                "identity": descriptor["prior_identity"],
                "generation": descriptor["prior_generation"],
            },
        )
    conn.rollback()
    assert swap_id in _debts(_state(conn))
    conn.close()


def test_pre_intent_markers_have_no_own_debt_and_closure_preserves_inherited_debt(
    tmp_path,
):
    conn = _database(tmp_path / "app.db")
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    older = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    journal.mark_index_swap_replacement_started(conn, swap_id=older)
    journal.end_index_swap(conn, swap_id=older, outcome="failed")

    managed = journal.begin_index_swap(
        conn,
        store="vector_store",
        table_name="chunks",
        required_facts=("table", "generation", "identity"),
    )
    assert _debts(_state(conn))[older] == {"table", "generation"}
    assert managed not in _debts(_state(conn))
    journal.end_index_swap(conn, swap_id=managed, outcome="recovered")
    assert _debts(_state(conn))[older] == {"table", "generation"}
    assert managed not in _debts(_state(conn))

    for fact in ("table", "generation"):
        journal.settle_index_swap_fact(
            conn,
            swap_id=older,
            fact=fact,
            store="vector_store",
            table_name="chunks",
            evidence="successor proof",
        )
    bare = journal.begin_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    marker = journal.read_index_swap(
        conn, store="vector_store", table_name="chunks"
    )
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        begin = journal._swap_migration_name("vector_store", "chunks", bare)
        row = conn.execute(
            "SELECT detail FROM migration_journal"
            " WHERE migration_name = ? AND phase = 'swap_begin'",
            (begin,),
        ).fetchone()
        payload = json.loads(row[0])
        payload["owner_pid"] = owner.pid
        conn.execute(
            "UPDATE migration_journal SET detail = ?"
            " WHERE migration_name = ? AND phase = 'swap_begin'",
            (json.dumps(payload), begin),
        )
        conn.commit()
        marker = journal.read_index_swap(
            conn, store="vector_store", table_name="chunks"
        )
        token = journal.index_swap_preflight_token(conn, swap_id=bare)
        assert journal.inspect_index_swap_owner(store_path, marker=marker) == "live"
    finally:
        owner.terminate()
        owner.wait(timeout=10)
    assert journal.inspect_index_swap_owner(store_path, marker=marker) == "dead"
    token = journal.index_swap_preflight_token(conn, swap_id=bare)
    assert journal.close_stale_index_swap(
        conn,
        swap_id=bare,
        store_path=store_path,
        expected_marker=marker,
        preflight_token=token,
    )
    state = _state(conn)
    assert bare not in _debts(state)
    assert _debts(state) == {}
    assert not (store_path / "index_swap.lock").exists()
    conn.close()


def test_old_intact_artifact_retirement_is_transactional_and_exact(tmp_path):
    conn = _database(tmp_path / "app.db")
    store_path = tmp_path / "lancedb"
    store_path.mkdir()
    descriptor = _old_intact_descriptor(conn)
    with journal.index_swap_owner_claim(store_path, timeout=0) as claim:
        swap_id = journal.begin_index_swap(
            conn, store="vector_store", table_name="chunks",
            required_facts=("table", "generation", "identity"),
            owner_claim=claim,
        )
        journal.record_index_swap_intent(conn, swap_id=swap_id, descriptor=descriptor)
        journal.mark_index_swap_replacement_started(conn, swap_id=swap_id)
        journal.end_index_swap(conn, swap_id=swap_id, outcome="failed")
        marker = _markers(_state(conn))[swap_id]
        evidence = {
            "canonical_proof": descriptor["prior_canonical"],
            "identity": descriptor["prior_identity"],
            "generation": descriptor["prior_generation"],
        }
        conn.execute("BEGIN IMMEDIATE")
        journal.resolve_index_swap_old_intact(
            conn, swap_id=swap_id, store_path=store_path, owner_claim=claim,
            expected_marker=marker, descriptor=descriptor, evidence=evidence,
        )
        journal.retire_old_intact_artifact(
            conn, swap_id=swap_id, store_path=store_path,
            owner_claim=claim, expected_marker=_markers(_state(conn))[swap_id],
        )
        conn.commit()
        assert _markers(_state(conn))[swap_id]["artifact_pending"]

        pending = _markers(_state(conn))[swap_id]
        assert pending["artifact_pending"]
        conn.execute("BEGIN IMMEDIATE")
        journal.complete_old_intact_artifact_retirement(
            conn, swap_id=swap_id, store_path=store_path,
            owner_claim=claim, expected_marker=pending,
        )
        conn.commit()

    retired = _markers(_state(conn))[swap_id]
    assert retired["artifact_pending"] is False
    assert retired["artifact_retired"] is True
    conn.close()


def test_read_only_path_uses_migration_connection_timeout(tmp_path, monkeypatch):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    real_connect = sqlite3.connect
    timeouts = []

    def capture_timeout(*args, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(journal.sqlite3, "connect", capture_timeout)
    journal.read_index_swap_state_path(
        path, store="vector_store", table_name="chunks"
    )

    assert timeouts == [journal.MIGRATION_CONNECT_TIMEOUT_SECONDS]


def _legacy_journal(path: Path, *, include_swap: bool) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE migration_journal ("
        "id INTEGER PRIMARY KEY, migration_name TEXT, detail TEXT)"
    )
    conn.execute(
        "INSERT INTO migration_journal (id, migration_name, detail)"
        " VALUES (1, 'index_generation:vector_store:chunks', 'generation')"
    )
    if include_swap:
        conn.execute(
            "INSERT INTO migration_journal (id, migration_name, detail)"
            " VALUES (2, 'index_swap:vector_store:chunks:2', '{}')"
        )
    conn.commit()
    conn.close()


def test_read_only_path_accepts_legacy_journal_without_swap_rows(tmp_path):
    path = tmp_path / "legacy.db"
    _legacy_journal(path, include_swap=False)

    state = journal.read_index_swap_state_path(
        path, store="vector_store", table_name="chunks"
    )

    assert state == {"markers": [], "debts": []}
    check = sqlite3.connect(path)
    try:
        columns = {
            row[1] for row in check.execute("PRAGMA table_info(migration_journal)")
        }
        assert columns == {"id", "migration_name", "detail"}
    finally:
        check.close()


def test_read_only_path_fails_closed_for_swap_rows_in_legacy_journal(tmp_path):
    path = tmp_path / "legacy-with-swap.db"
    _legacy_journal(path, include_swap=True)

    with pytest.raises(journal.IndexSwapJournalError):
        journal.read_index_swap_state_path(
            path, store="vector_store", table_name="chunks"
        )
