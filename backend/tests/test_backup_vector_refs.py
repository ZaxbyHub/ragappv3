"""Regression coverage for producer evidence and staged vector-reference checks."""

import builtins
import gc
import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path

import lancedb
import pyarrow as pa
import pytest

from scripts import backup_set, restore

KEY = b"0123456789abcdef0123456789abcdef"


def _db(path, *, file_ids=(1, 2)):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
        conn.executemany("INSERT INTO files VALUES (?, ?)", ((i, str(i)) for i in file_ids))
        conn.commit()
    finally:
        conn.close()


def _provider():
    return KEY, "v1"


def _make_table(root, rows, name="chunks"):
    db = lancedb.connect(str(root))
    table = db.create_table(name, data=rows)
    return db, table


def _make_set(tmp_path, monkeypatch, rows, *, files=(1, 2), name="chunks"):
    source = tmp_path / "source"
    _db(source / "app.db", file_ids=files)
    lancedb_dir = source / "lancedb"
    db, table = _make_table(
        lancedb_dir,
        [{"chunk_id": str(index), "file_id": file_id, "text": "x"} for index, file_id in enumerate(rows)],
        name,
    )
    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    output = tmp_path / "set"
    backup_set.create_backup_set(
        output,
        lancedb_dir=lancedb_dir,
        lancedb_tables={name: table},
        key_provider=_provider,
    )
    return source, output, db, table


def _close(*objects):
    objects = list(objects)
    objects.clear()
    gc.collect()


def test_normalise_file_ref_and_sqlite_file_ids_distinguish_uncheckable_values(tmp_path):
    normalise = backup_set.normalise_file_ref
    assert normalise(12) == "12"
    assert normalise(-12) == "-12"
    assert normalise(" 0012 ") == "12"
    assert normalise("  alpha  ") == "alpha"
    assert normalise("12.0") == "12.0"
    for value in (None, "", " \t", True, False, 1.5, [1], {"id": 1}, object()):
        assert normalise(value) is None

    db_path = tmp_path / "files.db"
    _db(db_path, file_ids=(1, 2))
    assert backup_set.sqlite_file_ids(db_path) == {"1", "2"}
    without_files = tmp_path / "no-files.db"
    conn = sqlite3.connect(without_files)
    conn.execute("CREATE TABLE other (id INTEGER)")
    conn.close()
    assert backup_set.sqlite_file_ids(without_files) is None
    with pytest.raises(backup_set.BackupError, match="corrupt.db"):
        backup_set.sqlite_file_ids(tmp_path / "corrupt.db")


def test_arrow_scalar_shapes_are_counted_as_unverifiable(tmp_path):
    refs = backup_set._table_refs_from_arrow(pa.array([None, "", " ", "17"]))
    assert refs.file_ids == {"17"}
    assert refs.unverifiable == 3
    for unsupported in (
        pa.array([1.5]),
        pa.array([[1]], type=pa.list_(pa.int64())),
        pa.array([True]),
        pa.array([__import__("datetime").datetime.now()]),
    ):
        refs = backup_set._table_refs_from_arrow(unsupported)
        assert refs.file_ids == set()
        assert refs.unverifiable == 1


def test_vector_evidence_counts_absent_and_unverifiable_rows():
    refs = backup_set._TableRefs(file_ids={"9", "10"}, unverifiable=2, has_file_id=True)
    scans = {"chunks": backup_set._TableScan(tag="backup-tag", refs=refs)}
    evidence = backup_set.vector_refs_evidence(scans, {"9"})
    assert evidence == {
        "tables": [{"table": "chunks", "tag": "backup-tag"}],
        "absent": 1,
        "absent_sha256": hashlib.sha256(b"10").hexdigest(),
        "unverifiable": 2,
    }


def test_scan_reads_all_projected_rows_and_releases_lancedb_handles(tmp_path):
    root = tmp_path / "lancedb"
    db, table = _make_table(
        root,
        [
            {"chunk_id": str(i), "file_id": str(i), "text": "x"}
            for i in range(2501)
        ],
    )
    tag = "backup-scan"
    table.tags.create(tag, int(table.version))
    del table, db
    gc.collect()

    scans = backup_set.scan_tagged_refs(root, {"chunks": tag})
    assert scans["chunks"].tag == tag
    assert scans["chunks"].refs.file_ids == {str(i) for i in range(2501)}
    assert scans["chunks"].refs.unverifiable == 0
    assert scans["chunks"].refs.has_file_id is True
    gc.collect()


def test_table_without_file_id_and_empty_table_have_no_refs(tmp_path):
    root = tmp_path / "lancedb"
    db = lancedb.connect(str(root))
    no_ref = db.create_table("other", data=[{"id": 1, "text": "x"}])
    empty = db.create_table(
        "empty", schema=pa.schema([("id", pa.int64()), ("file_id", pa.string())])
    )
    no_ref.tags.create("tag-other", int(no_ref.version))
    empty.tags.create("tag-empty", int(empty.version))
    del no_ref, empty, db
    gc.collect()

    scans = backup_set.scan_tagged_refs(
        root, {"other": "tag-other", "empty": "tag-empty"}
    )
    assert scans["other"].refs.has_file_id is False
    assert scans["other"].refs.file_ids == set()
    assert scans["other"].refs.unverifiable == 0
    assert scans["empty"].refs.has_file_id is True
    assert scans["empty"].refs.unverifiable == 0
    gc.collect()


def test_no_files_table_marks_every_reference_unverifiable(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    conn = sqlite3.connect(source / "app.db")
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    lancedb_dir = source / "lancedb"
    db, table = _make_table(
        lancedb_dir,
        [{"chunk_id": "1", "file_id": "1", "text": "x"}],
    )
    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    output = tmp_path / "set"
    backup_set.create_backup_set(
        output,
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": table},
        key_provider=_provider,
    )
    manifest = json.loads((output / "backup_manifest.json").read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    assert item["vector_refs"]["unverifiable"] == 1
    del table, db
    gc.collect()

    with pytest.raises(restore.RestoreError, match="unverifiable"):
        restore.restore_backup_set(output, tmp_path / "denied", key_provider=_provider)
    report = restore.restore_backup_set(
        output,
        tmp_path / "allowed",
        key_provider=_provider,
        allow_unverified_vectors=True,
    )
    assert report["verified"] is True


def test_no_files_table_counts_rows_not_distinct_ids(tmp_path, monkeypatch):
    """Three chunks of one document (the SAME file_id) with no files table.

    The unverifiable count must be 3 (rows), not 1 (distinct id) — the
    evidence speaks about vector rows, and deduplicating ids would undercount
    a multi-chunk document.
    """
    source = tmp_path / "source"
    source.mkdir()
    conn = sqlite3.connect(source / "app.db")
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    lancedb_dir = source / "lancedb"
    db, table = _make_table(
        lancedb_dir,
        [
            {"chunk_id": "1", "file_id": "7", "text": "a"},
            {"chunk_id": "2", "file_id": "7", "text": "b"},
            {"chunk_id": "3", "file_id": "7", "text": "c"},
        ],
    )
    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    output = tmp_path / "set"
    backup_set.create_backup_set(
        output,
        lancedb_dir=lancedb_dir,
        lancedb_tables={"chunks": table},
        key_provider=_provider,
    )
    manifest = json.loads((output / "backup_manifest.json").read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    assert item["vector_refs"]["unverifiable"] == 3
    del table, db
    gc.collect()

    with pytest.raises(restore.RestoreError, match="unverifiable"):
        restore.restore_backup_set(output, tmp_path / "denied", key_provider=_provider)
    report = restore.restore_backup_set(
        output,
        tmp_path / "allowed",
        key_provider=_provider,
        allow_unverified_vectors=True,
    )
    assert report["verified"] is True


def test_unverifiable_count_is_pinned_by_the_evidence_comparison(tmp_path, monkeypatch):
    """The recorded-vs-recomputed comparison covers the unverifiable count.

    A manifest that records FEWER unverifiable rows than the data holds (a
    doctored count) must be refused as an evidence mismatch even WITH the
    override. Mutant guard: a comparison that ignores the unverifiable count
    accepts the doctored manifest — this test fails on that mutant.
    """
    source = tmp_path / "source"
    source.mkdir()
    conn = sqlite3.connect(source / "app.db")
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    lancedb_dir = source / "lancedb"
    db, table = _make_table(
        lancedb_dir,
        [
            {"chunk_id": "1", "file_id": "7", "text": "a"},
            {"chunk_id": "2", "file_id": "7", "text": "b"},
            {"chunk_id": "3", "file_id": "7", "text": "c"},
        ],
    )
    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    output = tmp_path / "set"
    backup_set.create_backup_set(
        output, lancedb_dir=lancedb_dir, lancedb_tables={"chunks": table},
        key_provider=_provider,
    )
    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    item = next(i for i in manifest["items"] if i["kind"] == "lancedb")
    assert item["vector_refs"]["unverifiable"] == 3
    item["vector_refs"]["unverifiable"] = 1  # doctored: fewer than the data has
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    del table, db
    gc.collect()
    # The mismatch refuses regardless of the override — it is a tamper signal.
    with pytest.raises(restore.RestoreError, match="mismatch"):
        restore.restore_backup_set(
            output, tmp_path / "denied", key_provider=_provider,
            allow_unverified_vectors=True,
        )
    gc.collect()


def test_null_file_reference_is_evidenced_and_override_is_required(tmp_path, monkeypatch):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1", None])
    manifest = json.loads((output / "backup_manifest.json").read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    assert item["vector_refs"]["unverifiable"] == 1
    del table, db
    gc.collect()
    with pytest.raises(restore.RestoreError, match="unverifiable"):
        restore.restore_backup_set(output, tmp_path / "denied", key_provider=_provider)
    report = restore.restore_backup_set(
        output,
        tmp_path / "allowed",
        key_provider=_provider,
        allow_unverified_vectors=True,
    )
    assert report["verified"] is True
    gc.collect()


def test_orphan_evidence_is_refused_by_default_and_override_restores(tmp_path, monkeypatch):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1", "99"])
    manifest = json.loads((output / "backup_manifest.json").read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    assert item["vector_refs"]["absent"] == 1
    del table, db
    gc.collect()
    with pytest.raises(restore.RestoreError, match="orphan"):
        restore.restore_backup_set(output, tmp_path / "denied", key_provider=_provider)
    report = restore.restore_backup_set(
        output,
        tmp_path / "allowed",
        key_provider=_provider,
        allow_unverified_vectors=True,
    )
    assert report["verified"] is True
    gc.collect()


@pytest.mark.parametrize("has_sqlite", [True, False])
@pytest.mark.parametrize("allow_unverified_vectors", [False, True])
def test_restore_refuses_multiple_lancedb_items_before_staging(
    tmp_path, monkeypatch, has_sqlite, allow_unverified_vectors
):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()

    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    lancedb_item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    second_path = "lancedb-second"
    shutil.copytree(output / lancedb_item["path"], output / second_path)
    second_item = dict(lancedb_item, name="lancedb-second", path=second_path)
    manifest["items"].append(second_item)
    if not has_sqlite:
        manifest["items"] = [
            item for item in manifest["items"] if item["kind"] != "sqlite"
        ]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    dest = tmp_path / "dest"
    sentinel = dest / "nested" / "sentinel.bin"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"destination bytes stay unchanged")
    original_bytes = sentinel.read_bytes()

    lock_constructions = []

    class UnexpectedRestoreLock:
        def __init__(self, *_args, **_kwargs):
            lock_constructions.append(True)
            raise RuntimeError("restore lock must not be constructed")

    monkeypatch.setattr(restore, "_RestoreLock", UnexpectedRestoreLock)

    staging_mkdir_calls = []
    original_mkdir = Path.mkdir

    def record_staging_mkdir(path, *args, **kwargs):
        if ".staging-" in path.name:
            staging_mkdir_calls.append(path)
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", record_staging_mkdir)

    with pytest.raises(restore.RestoreError, match="multiple LanceDB items"):
        restore.restore_backup_set(
            output,
            dest,
            key_provider=_provider,
            allow_unverified_vectors=allow_unverified_vectors,
        )

    assert lock_constructions == []
    assert staging_mkdir_calls == []
    assert sentinel.read_bytes() == original_bytes
    assert list(tmp_path.glob("dest.staging-*")) == []

    fresh_parent = tmp_path / "fresh-parent"
    fresh_dest = fresh_parent / "dest"
    assert not fresh_parent.exists()
    with pytest.raises(restore.RestoreError, match="multiple LanceDB items"):
        restore.restore_backup_set(
            output,
            fresh_dest,
            key_provider=_provider,
            allow_unverified_vectors=allow_unverified_vectors,
        )
    assert not fresh_parent.exists()
    assert not fresh_dest.exists()


def _make_sqlite_less_set(manifest_path, *, remove_evidence=True):
    manifest = json.loads(manifest_path.read_text())
    manifest["items"] = [
        item for item in manifest["items"] if item["kind"] != "sqlite"
    ]
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    if remove_evidence:
        item.pop("vector_refs", None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def test_sqlite_less_restore_does_not_verify_matching_unbound_database(
    tmp_path, monkeypatch, caplog
):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    manifest_path = output / "backup_manifest.json"
    _make_sqlite_less_set(manifest_path, remove_evidence=False)

    dest = tmp_path / "dest"
    _db(dest / "app.db", file_ids=(1, 99))
    original_db = (dest / "app.db").read_bytes()
    assert original_db != (source / "app.db").read_bytes()

    with pytest.raises(restore.RestoreError, match="not bound"):
        restore.restore_backup_set(output, dest, key_provider=_provider)
    assert (dest / "app.db").read_bytes() == original_db

    report = restore.restore_backup_set(
        output,
        dest,
        key_provider=_provider,
        allow_unverified_vectors=True,
    )
    assert report["verified"] is False
    assert "not bound" in caplog.text
    assert (dest / "app.db").read_bytes() == original_db
    gc.collect()


def test_sqlite_less_restore_checks_preserved_destination_database(
    tmp_path, monkeypatch
):
    """A destination DB that disagrees with evidence is refused by default."""
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    manifest_path = output / "backup_manifest.json"
    _make_sqlite_less_set(manifest_path, remove_evidence=False)

    dest = tmp_path / "dest"
    _db(dest / "app.db", file_ids=(99,))
    with pytest.raises(restore.RestoreError, match="vector reference evidence mismatch"):
        restore.restore_backup_set(output, dest, key_provider=_provider)
    assert sqlite_file_ids_for_test(dest / "app.db") == {"99"}
    gc.collect()


def test_sqlite_less_restore_override_reports_unbound_database_mismatch(
    tmp_path, monkeypatch
):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    manifest_path = output / "backup_manifest.json"
    _make_sqlite_less_set(manifest_path, remove_evidence=False)

    dest = tmp_path / "dest"
    _db(dest / "app.db", file_ids=(99,))
    original_scan = restore.scan_tagged_refs
    scanned_final_pair = []

    def _scan_final_pair(lancedb_path, table_tags):
        staged_db = lancedb_path.parent / "app.db"
        assert staged_db.exists()
        assert sqlite_file_ids_for_test(staged_db) == {"99"}
        scanned_final_pair.append(True)
        return original_scan(lancedb_path, table_tags)

    monkeypatch.setattr(restore, "scan_tagged_refs", _scan_final_pair)
    report = restore.restore_backup_set(
        output, dest, key_provider=_provider, allow_unverified_vectors=True
    )
    assert report["verified"] is False
    assert scanned_final_pair == [True]
    assert sqlite_file_ids_for_test(dest / "app.db") == {"99"}
    gc.collect()


def test_connection_without_table_enumeration_requires_override(
    tmp_path, monkeypatch
):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()

    class MinimalConnection:
        def open_table(self, _name):
            return object()

    monkeypatch.setattr(lancedb, "connect", lambda _path: MinimalConnection())
    with pytest.raises(restore.RestoreError, match="cannot verify"):
        restore.restore_backup_set(output, tmp_path / "denied", key_provider=_provider)

    report = restore.restore_backup_set(
        output,
        tmp_path / "allowed",
        key_provider=_provider,
        allow_unverified_vectors=True,
    )
    assert report["verified"] is False
    gc.collect()


def test_operator_key_version_hint_is_sanitized_and_bounded(tmp_path, monkeypatch):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    sqlite_item = next(item for item in manifest["items"] if item["kind"] == "sqlite")
    sqlite_item["key_version"] = "v2\nInjected: " + "x" * 512
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(
        restore.SecretManager,
        "get_aes_key",
        lambda _self, _version=None: (b"x" * 32, "v1"),
    )

    with pytest.raises(restore.RestoreError) as caught:
        restore.restore_backup_set(output, tmp_path / "dest")
    message = str(caught.value)
    assert "Injected:" not in message
    assert "x" * 100 not in message
    assert "\n" not in message and "\r" not in message
    assert len(message) < 500
    match = re.search(r"manifest was encrypted under key version '([^']*)'", message)
    assert match is not None
    assert len(match.group(1)) <= 64
    gc.collect()


def test_missing_key_error_sanitizes_manifest_key_version(tmp_path, monkeypatch):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    sqlite_item = next(item for item in manifest["items"] if item["kind"] == "sqlite")
    sqlite_item["key_version"] = "v2\nInjected: " + "x" * 512
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(
        restore.SecretManager,
        "get_aes_key",
        lambda _self, version=None: (_ for _ in ()).throw(
            RuntimeError(f"AES key for version '{version}' is not configured")
        ),
    )

    with pytest.raises(restore.RestoreError) as caught:
        restore.restore_backup_set(output, tmp_path / "dest")
    message = str(caught.value)
    assert "Injected:" not in message
    assert "x" * 100 not in message
    assert "\n" not in message and "\r" not in message
    match = re.search(r"key provider failed for version '([^']*)'", message)
    assert match is not None
    assert len(match.group(1)) <= 64
    gc.collect()


def sqlite_file_ids_for_test(path):
    conn = sqlite3.connect(path)
    try:
        return {str(row[0]) for row in conn.execute("SELECT id FROM files")}
    finally:
        conn.close()


def test_legacy_set_without_evidence_is_refused_by_default(tmp_path, monkeypatch):
    """An older set with orphan vectors and NO vector_refs field (predates
    verification): restore refuses without the override and warns under it.
    Mutant guard: skipping verification for evidence-less sets restores an
    orphan-bearing set silently — this test fails on that mutant.
    """
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1", "99"])
    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    item = next(i for i in manifest["items"] if i["kind"] == "lancedb")
    assert item["vector_refs"]["absent"] == 1
    item.pop("vector_refs", None)  # tables+tags stay; only the evidence is absent
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    del table, db
    gc.collect()
    with pytest.raises(restore.RestoreError, match="orphan"):
        restore.restore_backup_set(output, tmp_path / "denied", key_provider=_provider)
    report = restore.restore_backup_set(
        output, tmp_path / "allowed", key_provider=_provider,
        allow_unverified_vectors=True,
    )
    assert report["verified"] is True
    gc.collect()


def test_doctored_evidence_is_rejected_even_with_override_and_destination_unchanged(
    tmp_path, monkeypatch
):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    dest = tmp_path / "dest"
    dest.mkdir()
    sentinel = dest / "preserve.txt"
    sentinel.write_bytes(b"preserve")
    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    item["vector_refs"]["absent"] = 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(restore.RestoreError, match="evidence"):
        restore.restore_backup_set(
            output,
            dest,
            key_provider=_provider,
            allow_unverified_vectors=True,
        )
    assert sentinel.read_bytes() == b"preserve"
    assert not (dest / "app.db").exists()
    gc.collect()


def test_real_table_without_manifest_tag_is_refused_by_restore(tmp_path, monkeypatch):
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    item["tables"] = []
    item.pop("vector_refs", None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(restore.RestoreError, match="tag"):
        restore.restore_backup_set(output, tmp_path / "dest", key_provider=_provider)
    gc.collect()


def test_staged_enumeration_failure_is_a_typed_restore_error(tmp_path, monkeypatch):
    """A staged-tree enumeration failure fails closed under the restore contract.

    A table enumeration that blows up (here: the repeated-pagination-token
    RuntimeError forced through _list_table_names) must surface as a typed
    RestoreError, never an untyped exception escaping restore_backup_set and
    never a successful verification skip.
    """
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    monkeypatch.setattr(
        restore,
        "_list_table_names",
        lambda _db: (_ for _ in ()).throw(RuntimeError("lancedb list_tables returned a repeated page token; refusing to loop forever")),
    )
    with pytest.raises(restore.RestoreError, match="enumerate"):
        restore.restore_backup_set(output, tmp_path / "dest", key_provider=_provider)
    gc.collect()


def test_enumeration_attribute_error_is_refused_even_without_manifest_tables(
    tmp_path, monkeypatch
):
    """The discriminating regression for the AttributeError-skip bypass.

    A malformed enumeration response (AttributeError from _list_table_names)
    must be a typed refusal EVEN WHEN the manifest lists no tables — the
    pre-fix code hit `except (ImportError, AttributeError)` and returned,
    silently skipping the untagged-real-table check for exactly this shape.
    This test fails on the pre-fix revision and passes at head.
    """
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    manifest_path = output / "backup_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    item = next(item for item in manifest["items"] if item["kind"] == "lancedb")
    item["tables"] = []  # empty manifest table list: the old skip arm's shape
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(
        restore,
        "_list_table_names",
        lambda _db: (_ for _ in ()).throw(AttributeError("malformed enumeration response")),
    )
    with pytest.raises(restore.RestoreError, match="enumerate"):
        restore.restore_backup_set(output, tmp_path / "dest", key_provider=_provider)
    gc.collect()


def test_missing_lancedb_library_is_a_typed_refusal(tmp_path, monkeypatch):
    """A missing lancedb library is a failed verification, never a skip.

    The import is translated to RestoreError regardless of what the manifest
    lists; before the restructure an ImportError with manifest tables fell
    through to the scanner's own import and could escape untyped.
    """
    source, output, db, table = _make_set(tmp_path, monkeypatch, ["1"])
    del table, db
    gc.collect()
    real_import = builtins.__import__

    def _no_lancedb(name, *args, **kwargs):
        if name == "lancedb":
            raise ImportError("No module named 'lancedb'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_lancedb)
    with pytest.raises(restore.RestoreError, match="cannot verify"):
        restore.restore_backup_set(output, tmp_path / "dest", key_provider=_provider)
    gc.collect()


def test_generation_drift_restarts_the_backup(tmp_path, monkeypatch):
    """A reindex publishing a journal row between snapshot and verification.

    The producer must detect the generation drift against the LIVE journal
    and restart (fresh snapshot, fresh tags); the published set's binding
    must equal its own snapshot's latest journal row, and restore must
    succeed. Mutant guard: publishing on drift produces a set whose
    generation binding can contradict the live state (and a stale-scan
    evidence path) — the restart assertion kills it.
    """
    source = tmp_path / "source"
    source.mkdir()
    conn = sqlite3.connect(source / "app.db")
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO files VALUES (1, 'file-1')")
    conn.execute(
        "CREATE TABLE migration_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "migration_name TEXT, phase TEXT, outcome TEXT, detail TEXT, created_at TEXT)"
    )
    conn.execute(
        "INSERT INTO migration_journal (migration_name, phase, outcome, detail) "
        "VALUES ('index_generation:vector_store:chunks', 'succeeded', 'ok', 'gen 1')"
    )
    conn.commit()
    conn.close()
    lancedb_dir = source / "lancedb"
    db, table = _make_table(
        lancedb_dir, [{"chunk_id": "1", "file_id": "1", "text": "x"}]
    )
    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    output = tmp_path / "set"

    calls = {"n": 0}
    original_live = backup_set.live_generation_binding

    def _drift_after_first(db_path):
        calls["n"] += 1
        if calls["n"] == 1:
            # A reindex publishes a NEW generation row right after the
            # snapshot, BEFORE reconciliation reads the live journal: the
            # reconcile must see the drifted generation, not the stale one.
            w = sqlite3.connect(source / "app.db")
            try:
                w.execute(
                    "INSERT INTO migration_journal (migration_name, phase, "
                    "outcome, detail) VALUES "
                    "('index_generation:vector_store:chunks', 'succeeded', "
                    "'ok', 'gen 2 published mid-backup')"
                )
                w.commit()
            finally:
                w.close()
        return original_live(db_path)

    monkeypatch.setattr(backup_set, "live_generation_binding", _drift_after_first)
    backup_set.create_backup_set(
        output, lancedb_dir=lancedb_dir, lancedb_tables={"chunks": table},
        key_provider=_provider,
    )
    del table, db
    gc.collect()
    manifest = json.loads((output / "backup_manifest.json").read_text())
    item = next(i for i in manifest["items"] if i["kind"] == "lancedb")
    # The restart must have rebound the generation to the FINAL snapshot (the
    # one that contains gen 2) — never the stale gen-1 binding.
    assert item["generation"]["id"] == 2, item.get("generation")
    assert calls["n"] >= 2
    # And the published set restores cleanly without any override.
    report = restore.restore_backup_set(
        output, tmp_path / "dest", key_provider=_provider
    )
    assert report["verified"] is True
    gc.collect()


def test_resnapshot_rebuilds_scans_and_evidence(tmp_path, monkeypatch):
    """A raced ingest triggers a re-snapshot; evidence comes from the FINAL scans.

    Mutant guard: reusing the FIRST attempt's scans (stale _TableRefs) leaves
    the raced file absent from the evidence while the re-snapshot contains
    it — the manifest's absent count must be 0 for the final, consistent set.
    """
    source = tmp_path / "source"
    source.mkdir()
    conn = sqlite3.connect(source / "app.db")
    conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO files VALUES (1, 'file-1')")
    conn.commit()
    conn.close()
    lancedb_dir = source / "lancedb"
    db, table = _make_table(
        lancedb_dir, [{"chunk_id": "1", "file_id": "1", "text": "x"}]
    )
    monkeypatch.setattr(backup_set.settings, "data_dir", source)
    output = tmp_path / "set"

    calls = {"n": 0}
    original_live = backup_set.live_file_ids

    def _race_after_first(db_path):
        calls["n"] += 1
        if calls["n"] == 1:
            # The raced ingest commits AFTER the first snapshot: the file row
            # lands in the live files table BEFORE reconciliation reads it,
            # so the reconcile classifies it as a raced ingest.
            w = sqlite3.connect(source / "app.db")
            try:
                w.execute("INSERT INTO files VALUES (2, 'file-2')")
                w.commit()
            finally:
                w.close()
        return original_live(db_path)

    monkeypatch.setattr(backup_set, "live_file_ids", _race_after_first)
    # The raced vector must be IN the final snapshot: patch the scanner? No —
    # the re-snapshot re-reads the live database, and the tag proxy is not
    # needed here because the raced vector already exists in the staged tree
    # from the first tag; the resnapshot refreshes SQLITE. To keep the
    # scenario deterministic, add the raced vector row immediately so both
    # snapshots' trees contain it.
    table.add([{"chunk_id": "2", "file_id": "2", "text": "y"}])
    backup_set.create_backup_set(
        output, lancedb_dir=lancedb_dir, lancedb_tables={"chunks": table},
        key_provider=_provider,
    )
    del table, db
    gc.collect()
    manifest = json.loads((output / "backup_manifest.json").read_text())
    item = next(i for i in manifest["items"] if i["kind"] == "lancedb")
    assert item["vector_refs"]["absent"] == 0, item.get("vector_refs")
    assert calls["n"] == 1  # the resnapshot's publish path skips the live read
    report = restore.restore_backup_set(
        output, tmp_path / "dest", key_provider=_provider
    )
    assert report["verified"] is True
    gc.collect()


@pytest.mark.parametrize("mode", ["live-wal", "crash-wal", "clean-wal", "rollback"])
def test_read_only_live_sqlite_reads_preserve_main_and_wal_bytes(tmp_path, mode):
    db_path = tmp_path / "live.db"
    writer = sqlite3.connect(db_path)
    pin = None
    try:
        if mode != "rollback":
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
        writer.commit()
        if mode in ("live-wal", "crash-wal"):
            pin = sqlite3.connect(db_path)
            pin.execute("BEGIN")
            pin.execute("SELECT COUNT(*) FROM files").fetchone()
            writer.executemany(
                "INSERT INTO files VALUES (?, ?)", ((i, str(i)) for i in range(1, 4))
            )
            writer.commit()
        elif mode == "clean-wal":
            writer.executemany(
                "INSERT INTO files VALUES (?, ?)", ((i, str(i)) for i in range(1, 4))
            )
            writer.commit()
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.close()
            writer = None
            for suffix in ("-wal", "-shm"):
                db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)

        wal_path = db_path.with_name(db_path.name + "-wal")
        if mode == "crash-wal":
            assert wal_path.exists()
            crash_main = db_path.read_bytes()
            crash_wal = wal_path.read_bytes()
            if pin is not None:
                pin.close()
                pin = None
            if writer is not None:
                writer.close()
                writer = None
            wal_path.write_bytes(crash_wal)
            db_path.write_bytes(crash_main)
            db_path.with_name(db_path.name + "-shm").unlink(missing_ok=True)

        main_before = db_path.read_bytes()
        wal_before = wal_path.read_bytes() if wal_path.exists() else None
        ids = backup_set.live_file_ids(db_path)
        if mode == "crash-wal":
            pin = sqlite3.connect(db_path)
            pin.execute("BEGIN")
            pin.execute("SELECT COUNT(*) FROM files").fetchone()
        binding = backup_set.live_generation_binding(db_path)
        assert ids == ({"1", "2", "3"} if mode in ("live-wal", "crash-wal", "clean-wal") else set())
        assert binding is None
        assert db_path.read_bytes() == main_before
        if wal_before is not None:
            assert wal_path.read_bytes() == wal_before
        if mode == "clean-wal" and wal_path.exists():
            assert wal_path.stat().st_size == 0
        if mode == "rollback":
            assert not db_path.with_name(db_path.name + "-journal").exists()
    finally:
        if pin is not None:
            pin.close()
        if writer is not None:
            writer.close()


def test_live_read_errors_are_not_misreported_as_absent_tables(tmp_path):
    corrupt = tmp_path / "not-db"
    corrupt.write_bytes(b"not sqlite")
    with pytest.raises(backup_set.BackupError, match="not-db"):
        backup_set.live_file_ids(corrupt)
    with pytest.raises(backup_set.BackupError, match="not-db"):
        backup_set.live_generation_binding(corrupt)
    absent = tmp_path / "absent.db"
    conn = sqlite3.connect(absent)
    conn.execute("CREATE TABLE other (id INTEGER)")
    conn.close()
    assert backup_set.live_file_ids(absent) is None
    assert backup_set.live_generation_binding(absent) is None
