"""Issue #1260 acceptance checks — the durable in-progress index-swap marker.

RED at base, GREEN after the fix.

Under the official base leg this file is ABSENT (the marker surface does not
exist at the base revision) — that is the published NEW-SURFACE signature of
these three checks. Run directly at the base revision, every test below fails
with a NAMED assertion that names the missing surface, so the checks can be
replayed and reasoned about at base as well as on the fixed tree.

The frozen contract of the marker surface and every shared fixture live in
``backend/tests/e03_swap_harness.py`` (the 500-line test-file cap). Every
LanceDB interaction in the checks runs against a REAL, ISOLATED store: the
canonical schema, typed non-empty vectors, a durable embedding-identity
sidecar, and the real ``drop_table``/``create_table`` calls — a count-only
double cannot show whether a replacement really landed on disk, whether the
identity sidecar really moved, or whether a failure happened BEFORE or AFTER
the drop.
"""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "backend"))

import e03_swap_harness as H  # noqa: E402

from scripts import backup_set as backup_set_module  # noqa: E402

# ---------------------------------------------------------------------------
# AC4 (#1260 AC1) — the marker brackets the table replacement
# ---------------------------------------------------------------------------


def test_swap_marker_brackets_table_replacement(tmp_path, monkeypatch):
    """AC4 (#1260 AC1): both replacement paths publish an in-progress marker
    BEFORE dropping the ``chunks`` table, keep it in progress until the last
    durable write of the swap, and end it when the call returns.

    RED at base, GREEN after the fix.
    """
    H.require_surface(
        "AC4",
        "begin_index_swap",
        "mark_index_swap_replacement_started",
        "end_index_swap",
        "read_index_swap",
    )

    # --- leg 1: VectorStore._swap_chunks_table -----------------------------
    leg1 = H.new_leg(tmp_path, "leg1", with_files=False, seed_plain_table=False)
    db_path = leg1 / "app.db"
    lance_dir = leg1 / "lancedb"
    H.patch_settings(
        monkeypatch, leg1, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM
    )
    observer = H.Observer(db_path)
    asyncio.run(H.run_staging_swap(lance_dir, observer))

    at_drop = observer.state_at("drop_table:chunks")
    assert at_drop is not None, (
        "AC4: no in-progress swap marker was visible to a separate SQLite "
        "connection at the instant _swap_chunks_table invoked "
        "drop_table('chunks') — a concurrent reader cannot see the swap"
    )
    assert at_drop.get("stage") == "replacement_started", (
        "AC4: the marker was still at stage "
        f"{at_drop.get('stage')!r} when _swap_chunks_table dropped the "
        "'chunks' table — the replacement-begun flag must be recorded BEFORE "
        "the drop, otherwise a process that dies inside the drop is "
        "indistinguishable from one that died before it"
    )
    assert observer.current() is None, (
        "AC4: the in-progress swap marker was still set after "
        "_swap_chunks_table returned — the swap must end its own marker"
    )
    live = H.store_snapshot(lance_dir)
    assert "chunks" in live["tables"], (
        "AC4: the real LanceDB store carries no 'chunks' table after "
        "_swap_chunks_table returned — the swap did not replace the real "
        f"table (tables: {live['tables']})"
    )
    assert live["chunks"]["ids"] == ["new-1", "new-2", "new-3"], (
        "AC4: the real 'chunks' table does not carry the replacement rows "
        f"(ids: {live['chunks']['ids']}) — the swap did not install the "
        "staged payload into the real store"
    )
    assert (
        live["chunks"]["vector_dim"] == H.OLD_DIM
        and live["chunks"]["vector_count"] == 3
    ), (
        "AC4: the replacement table's 'embedding' column is not a typed "
        f"non-empty vector payload (width: {live['chunks']['vector_dim']}, "
        f"non-empty vectors: {live['chunks']['vector_count']})"
    )

    # --- leg 2: VectorStore.commit_dimension_rebuild -----------------------
    leg2 = H.new_leg(tmp_path, "leg2", with_files=False, seed_plain_table=False)
    db_path2 = leg2 / "app.db"
    lance_dir2 = leg2 / "lancedb"
    H.patch_settings(
        monkeypatch, leg2, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM
    )
    observer2 = H.Observer(db_path2)
    asyncio.run(H.run_dimension_commit(lance_dir2, observer2))

    at_drop = observer2.state_at("drop_table:chunks")
    assert at_drop is not None, (
        "AC4: no in-progress swap marker was visible to a separate SQLite "
        "connection at the instant commit_dimension_rebuild invoked "
        "drop_table('chunks') — a concurrent reader cannot see the swap"
    )
    assert at_drop.get("stage") == "replacement_started", (
        "AC4: the marker was still at stage "
        f"{at_drop.get('stage')!r} when commit_dimension_rebuild dropped the "
        "'chunks' table — the replacement-begun flag must be recorded BEFORE "
        "the drop"
    )
    at_identity = observer2.state_at("record_embedding_metadata")
    assert at_identity is not None, (
        "AC4: the in-progress swap marker was already gone when "
        "commit_dimension_rebuild was about to write the embedding identity "
        "— the marker must be cleared only AFTER that write, or a backup "
        "taken in between pairs the new vectors with the old identity"
    )
    identity_at_write = observer2.identity_at("record_embedding_metadata")
    assert identity_at_write.get("embedding_model_id") == H.OLD_MODEL, (
        "AC4: the durable embedding-identity sidecar no longer holds the "
        "pre-swap identity when commit_dimension_rebuild is about to write "
        f"it (identity: {identity_at_write}) — the check cannot tell the "
        "swap's own identity write from a pre-existing one"
    )
    assert observer2.current() is None, (
        "AC4: the in-progress swap marker was still set after "
        "commit_dimension_rebuild returned — the swap must end its own marker"
    )
    final_identity = H.identity_rows(db_path2)
    assert final_identity.get("embedding_model_id") == H.NEW_MODEL, (
        "AC4: the durable embedding-identity sidecar still holds the pre-swap "
        f"model id after the swap (identity: {final_identity}) — the swap's "
        "identity write did not land in the application database"
    )
    assert final_identity.get("embedding_dim") == str(H.NEW_DIM), (
        "AC4: the durable embedding-identity sidecar does not hold the "
        f"swapped-in dimension after the swap (identity: {final_identity})"
    )
    assert final_identity.get("embedding_prefix_hash") == H.NEW_PREFIX_HASH, (
        "AC4: the durable embedding-identity sidecar does not hold the "
        f"staged prefix hash after the swap (identity: {final_identity})"
    )
    live2 = H.store_snapshot(lance_dir2)
    assert "chunks_dim_rebuild" not in live2["tables"], (
        "AC4: the dimension-rebuild temp table survived the commit "
        f"(tables: {live2['tables']}) — the swap did not complete against "
        "the real store"
    )
    assert live2["chunks"]["ids"] == ["new-1", "new-2", "new-3"], (
        "AC4: the real 'chunks' table does not carry the rebuilt rows "
        f"(ids: {live2['chunks']['ids']}) — the commit did not install the "
        "rebuilt payload into the real store"
    )
    assert live2["chunks"]["vector_dim"] == H.NEW_DIM, (
        "AC4: the real 'chunks' table does not carry the rebuilt embedding "
        f"width (width: {live2['chunks']['vector_dim']}, expected {H.NEW_DIM})"
    )

    # --- edge leg: the swap raises after the drop --------------------------
    # The staged frame is SHORT (two rows against a three-row live table) so
    # that a refusal raised by a PREFLIGHT — which never reaches the drop —
    # is distinguishable from the injected post-drop create fault.
    leg3 = H.new_leg(tmp_path, "leg3", with_files=False, seed_plain_table=False)
    lance_dir3 = leg3 / "lancedb"
    H.patch_settings(
        monkeypatch, leg3, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM
    )
    observer3 = H.Observer(leg3 / "app.db")
    with pytest.raises(RuntimeError):
        asyncio.run(H.run_failing_swap(lance_dir3, observer3))

    events = observer3.event_names()
    assert "drop_table:chunks" in events, (
        "AC4: the failing swap never dropped the 'chunks' table "
        f"(events: {events}) — the failure was raised by a preflight, so the "
        "error leg did not exercise the post-drop window"
    )
    assert events.index("drop_table:chunks") < events.index("create_table:chunks"), (
        "AC4: the failing swap created the replacement table BEFORE it "
        f"dropped the old one (events: {events}) — the injected create fault "
        "is not the post-drop failure the error leg must exercise"
    )
    assert observer3.current() is None, (
        "AC4: the swap raised after the 'chunks' table was dropped but left "
        "its in-progress marker in place — a live process must terminate its "
        "own marker, or every later backup is blocked forever"
    )
    live3 = H.store_snapshot(lance_dir3)
    assert "chunks" not in live3["tables"], (
        "AC4: the real 'chunks' table survived the failed swap "
        f"(tables: {live3['tables']}) — the drop never reached the disk "
        "store, so the error leg did not exercise the post-drop window"
    )
    assert "chunks_rebuild" in live3["tables"], (
        "AC4: the failed swap left no staging table on the real store "
        f"(tables: {live3['tables']}) — the recoverable copy of the corpus "
        "is gone"
    )


# ---------------------------------------------------------------------------
# AC5 (#1260 AC2) — the producer refuses a tag cut during a swap
# ---------------------------------------------------------------------------


def test_backup_refuses_tag_cut_during_swap(tmp_path, monkeypatch):
    """AC5 (#1260 AC2): a backup whose vector tag was cut while the swap
    marker is set must refuse (and restart) instead of publishing.

    RED at base, GREEN after the fix.
    """
    H.require_surface("AC5", "begin_index_swap", "end_index_swap", "read_index_swap")
    # --- leg (i): the marker is begun AT TAG TIME and never ended ---------
    store = H.new_leg(tmp_path, "leg1", monkeypatch=monkeypatch)
    out_dir = tmp_path / "leg1-set"
    raised = H.producer_leg_at_tag_cut(store, out_dir)
    assert raised is not None, (
        "AC5 (leg i): the producer PUBLISHED a backup set although the swap "
        "marker was set while it cut the vector tag — the set pairs the "
        "pre-swap SQLite image with post-swap vectors"
    )
    H.assert_refused("AC5 (leg i)", out_dir, store / "lancedb", raised)

    # --- leg (ii): the marker is set BEFORE the producer is called --------
    store = H.new_leg(tmp_path, "leg2", monkeypatch=monkeypatch)
    out_dir = tmp_path / "leg2-set"
    raised = H.producer_leg_marker_before(store, out_dir)
    assert raised is not None, (
        "AC5 (leg ii): the producer PUBLISHED a backup set although an index "
        "swap was already in progress when it started — its SQLite snapshot "
        "was taken mid-swap"
    )
    H.assert_refused("AC5 (leg ii)", out_dir, store / "lancedb", raised)

    # --- leg (ii-b): the producer's OWN snapshot was taken mid-swap -------
    # The marker is set before the producer runs and ended at the tag cut:
    # the snapshot the producer froze carries an in-progress marker while
    # the LIVE database no longer does. Only a check of the producer's own
    # snapshot can catch that — and catching it must not publish a set built
    # from the half-swapped snapshot.
    store = H.new_leg(tmp_path, "leg2b", monkeypatch=monkeypatch)
    db_path = store / "app.db"
    out_dir = tmp_path / "leg2b-set"
    raised, attempts = H.producer_leg_snapshot_mid_swap(store, out_dir)
    assert raised is not None or len(attempts) >= 2, (
        "AC5 (leg ii-b): the producer published a set on the FIRST attempt "
        "although its OWN SQLite snapshot was taken while the swap marker "
        "was in progress — that snapshot is half-swapped and the published "
        "set would pair it with post-swap vectors"
    )
    if raised is None:
        manifest_path = out_dir / backup_set_module.MANIFEST_NAME
        assert manifest_path.exists(), (
            "AC5 (leg ii-b): the restarted attempt published no set"
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert H.manifest_generation_id(manifest) == H.latest_generation_id(
            db_path
        ), (
            "AC5 (leg ii-b): the published set's manifest generation binding "
            f"({H.manifest_generation_id(manifest)}) does not match the "
            f"generation of the content that was tagged "
            f"({H.latest_generation_id(db_path)})"
        )

    # --- leg (iii): RESTART semantics -------------------------------------
    store = H.new_leg(tmp_path, "leg3", monkeypatch=monkeypatch)
    db_path = store / "app.db"
    out_dir = tmp_path / "leg3-set"
    attempts = H.producer_leg_restart(store, out_dir)
    manifest_path = out_dir / backup_set_module.MANIFEST_NAME
    assert manifest_path.exists(), (
        "AC5 (leg iii): the producer never published a set after the "
        f"restart (attempts: {len(attempts)}, output: {sorted(out_dir.glob('*')) if out_dir.exists() else 'missing'})"
    )
    assert len(attempts) >= 2, (
        "AC5 (leg iii): the producer did not restart the attempt after the "
        f"swap marker was observed (attempts: {len(attempts)})"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_generation = H.latest_generation_id(db_path)
    assert H.manifest_generation_id(manifest) == expected_generation, (
        "AC5 (leg iii): the published set's manifest generation binding "
        f"({H.manifest_generation_id(manifest)}) does not match the "
        f"generation of the content that was tagged ({expected_generation})"
    )
    lancedb_items = [
        i for i in manifest.get("items", []) if i.get("kind") == "lancedb"
    ]
    assert lancedb_items, (
        f"AC5 (leg iii): the published manifest carries no lancedb item: "
        f"{manifest.get('items')}"
    )
    tagged = H.tagged_file_ids(out_dir, lancedb_items[0]["tables"][0]["tag"])
    live_ids = H.live_file_ids(store / "lancedb")
    assert sorted(tagged) == sorted(live_ids), (
        "AC5 (leg iii): the published set's tagged table does not carry the "
        f"live content (tagged: {tagged}, live: {live_ids}) — the set is "
        "not cross-store consistent"
    )

    # --- leg (iv): control — no marker, publish on the first attempt ------
    store = H.new_leg(tmp_path, "leg4", monkeypatch=monkeypatch)
    out_dir = tmp_path / "leg4-set"
    attempts = H.producer_leg_control(store, out_dir)
    assert len(attempts) == 1, (
        "AC5 (leg iv): the control run did not publish on the first attempt "
        f"(attempts: {len(attempts)}) — the producer refuses backups it "
        "should accept"
    )
    assert (out_dir / backup_set_module.MANIFEST_NAME).exists(), (
        "AC5 (leg iv): the control run published no set"
    )


# ---------------------------------------------------------------------------
# AC6 (#1260 AC3) — a stale marker recovers instead of blocking forever
# ---------------------------------------------------------------------------


def test_stale_swap_marker_recovers_without_blocking_later_backup(
    tmp_path, monkeypatch
):
    """AC6 (#1260 AC3): a marker left by a process that died must recover on
    the next swap attempt or backup run — and must NOT block every later
    backup.

    RED at base, GREEN after the fix.
    """
    H.require_surface(
        "AC6",
        "begin_index_swap",
        "mark_index_swap_replacement_started",
        "read_index_swap",
    )
    # --- leg (a): died BEFORE the table replacement began ------------------
    store = H.new_leg(tmp_path, "lega")
    db_path = store / "app.db"
    lance_dir = store / "lancedb"
    monkeypatch.setattr(backup_set_module.settings, "data_dir", store)
    H.patch_settings(
        monkeypatch, store, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM
    )
    H.spawn_dead_owner(db_path, "started")

    marker = H.read_marker(db_path)
    assert marker is not None, (
        "AC6 (leg a): the dead owner process left no in-progress marker — "
        "the harness cannot exercise the recovery"
    )
    assert marker.get("stage") == "swap_started", (
        "AC6 (leg a): the dead owner's marker is at stage "
        f"{marker.get('stage')!r}, not 'swap_started'"
    )

    out_dir = tmp_path / "lega-set"
    refusal = H.producer_run(store, out_dir)
    assert refusal is None, (
        "AC6 (leg a): the next backup run refused instead of recovering the "
        f"stale marker: {refusal}"
    )
    manifest_path = out_dir / backup_set_module.MANIFEST_NAME
    assert manifest_path.exists(), (
        "AC6 (leg a): the next backup run published no set after the stale "
        "marker was recovered"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_generation = H.latest_generation_id(db_path)
    assert H.manifest_generation_id(manifest) == expected_generation, (
        "AC6 (leg a): the published set's manifest generation binding "
        f"({H.manifest_generation_id(manifest)}) does not match the "
        f"generation of the content that was tagged ({expected_generation})"
    )
    assert H.read_marker(db_path) is None, (
        "AC6 (leg a): the stale marker is still in progress after the "
        "recovery — the next backup run must end it"
    )

    # --- leg (b): died AFTER the table replacement began ------------------
    store = H.new_leg(tmp_path, "legb", seed_plain_table=False)
    db_path = store / "app.db"
    lance_dir = store / "lancedb"
    monkeypatch.setattr(backup_set_module.settings, "data_dir", store)
    H.patch_settings(
        monkeypatch, store, embedding_model=H.OLD_MODEL, embedding_dim=H.OLD_DIM
    )
    asyncio.run(H.seed_real_store(lance_dir, dim=H.OLD_DIM, records=H.old_records()))
    H.spawn_dead_owner(db_path, "replacement")

    marker = H.read_marker(db_path)
    assert marker is not None, (
        "AC6 (leg b): the dead owner process left no in-progress marker — "
        "the harness cannot exercise the interrupted-swap state"
    )
    assert marker.get("stage") == "replacement_started", (
        "AC6 (leg b): the dead owner's marker is at stage "
        f"{marker.get('stage')!r}, not 'replacement_started'"
    )

    out_dir = tmp_path / "legb-set"
    raised = H.producer_run(store, out_dir)
    assert raised is not None, (
        "AC6 (leg b): the producer PUBLISHED a backup set although the store "
        "was in an interrupted-swap state — that is exactly the mismatched "
        "set issue #1260 exists to prevent"
    )
    text = H.exception_text(raised)
    assert "swap" in text.lower(), (
        f"AC6 (leg b): the refusal does not name the interrupted swap: {text!r}"
    )
    assert not (out_dir / backup_set_module.MANIFEST_NAME).exists(), (
        "AC6 (leg b): the producer PUBLISHED a set while the store was in an "
        "interrupted-swap state — that is exactly the mismatched set issue "
        "#1260 exists to prevent"
    )

    # ONE subsequent swap attempt on THAT store clears the marker — and it
    # really replaces the table the next backup reads.
    asyncio.run(H.run_recovery_swap(lance_dir))

    assert H.read_marker(db_path) is None, (
        "AC6 (leg b): the interrupted-swap marker is still in progress after "
        "one subsequent swap attempt — the swap must clear it"
    )
    live = H.store_snapshot(lance_dir)
    assert live["chunks"]["ids"] == ["recovered-1", "recovered-2", "recovered-3"], (
        "AC6 (leg b): the recovery swap did not replace the real 'chunks' "
        f"table (ids: {live['chunks']['ids']}) — the successor swap must run "
        "against the same real store the next backup reads"
    )

    # The successor swap REPLACED the table, so the second backup must
    # REACQUIRE the live table (the handle the first backup held is stale).
    out_dir2 = tmp_path / "legb-set2"
    refusal = H.producer_run(store, out_dir2)
    assert refusal is None, (
        "AC6 (leg b): the backup after the recovery swap still refuses — "
        f"the stale marker blocks every later backup: {refusal}"
    )
    assert (out_dir2 / backup_set_module.MANIFEST_NAME).exists(), (
        "AC6 (leg b): the backup after the recovery swap published no set"
    )
    manifest2 = json.loads(
        (out_dir2 / backup_set_module.MANIFEST_NAME).read_text(encoding="utf-8")
    )
    lancedb_items2 = [
        i for i in manifest2.get("items", []) if i.get("kind") == "lancedb"
    ]
    assert lancedb_items2, (
        "AC6 (leg b): the published manifest carries no lancedb item: "
        f"{manifest2.get('items')}"
    )
    published_ids = H.tagged_ids(out_dir2, lancedb_items2[0]["tables"][0]["tag"])
    assert sorted(published_ids) == ["recovered-1", "recovered-2", "recovered-3"], (
        "AC6 (leg b): the published set does not carry the recovered rows "
        f"(tagged ids: {published_ids}) — the backup published the pre-swap "
        "content"
    )
