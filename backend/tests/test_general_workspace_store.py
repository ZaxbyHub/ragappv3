"""Durability, ownership and revision contracts for General Chat."""

import sqlite3
import time

import pytest

from general_chat.project_store import ProjectStore, RevisionConflict
from general_chat.store import THREAD_TTL_SECONDS, GeneralStore


def test_legacy_expiry_and_explicit_save(tmp_path):
    store = GeneralStore(tmp_path)
    legacy = store.create_thread("owner")
    saved = store.create_thread("owner")
    assert store.update_thread("owner", saved["id"], save=True)
    with store._connection() as conn:
        conn.execute("UPDATE threads SET updated_at = ?", (int(time.time()) - THREAD_TTL_SECONDS - 1,))
    assert store.get_thread("owner", legacy["id"]) is None
    assert store.get_thread("owner", saved["id"])["saved"] is True
    assert store.get_thread("other", saved["id"]) is None


def test_project_revision_is_complete_owner_scoped_and_idempotent(tmp_path):
    projects = ProjectStore(GeneralStore(tmp_path))
    project = projects.create("alice", "Project")
    files = [{"path": "src/a.txt", "content": b"hello", "media_type": "text/plain"}]
    revision = projects.commit("alice", project["id"], project["head"], "key", "rules", files, ["src/a.txt"])
    assert projects.commit("alice", project["id"], project["head"], "key", "rules", files, ["src/a.txt"]) == revision
    with pytest.raises(RevisionConflict):
        projects.commit("alice", project["id"], project["head"], "different", "rules", files)
    with pytest.raises(RevisionConflict):
        projects.commit("alice", project["id"], project["head"], "key", "changed", files)
    snapshot = projects.get_project_revision("alice", project["id"], revision)
    assert snapshot["files"][0]["content"] == b"hello"
    assert snapshot["selected_paths"] == ["src/a.txt"]
    assert projects.get_project_revision("bob", project["id"], revision) is None
    assert not projects.delete("bob", project["id"])
    assert projects.delete("alice", project["id"])
    assert projects.get_project_revision("alice", project["id"], revision) is None


def test_new_turn_does_not_renew_a_legacy_deadline(tmp_path, monkeypatch):
    store = GeneralStore(tmp_path)
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    old = store.create_thread("owner")
    saved = store.create_thread("owner")
    assert store.update_thread("owner", saved["id"], save=True)
    initial = store.get_thread("owner", old["id"])
    assert initial["expires_at"] == now + THREAD_TTL_SECONDS
    now += THREAD_TTL_SECONDS - 1
    assert store.append_message("owner", old["id"], "user", "another question")
    assert store.list_threads("owner")[0]["expires_at"] == initial["expires_at"]
    now += 1
    assert not store.update_thread("owner", old["id"], save=True)
    assert store.get_thread("owner", old["id"]) is None
    assert store.get_thread("owner", saved["id"])["saved"] is True


def test_temporary_store_is_separate_and_revoked(tmp_path):
    store = GeneralStore(tmp_path)
    session = "a" * 64
    transient = store.temporary(session)
    thread = transient.create_thread("owner")
    assert transient.get_thread("owner", thread["id"]) is not None
    assert store.get_thread("owner", thread["id"]) is None
    store.expire_session(session)
    with pytest.raises(ValueError, match="expired"):
        transient.get_thread("owner", thread["id"])


def test_branch_point_and_original_bytes(tmp_path):
    store = GeneralStore(tmp_path)
    thread = store.create_thread("owner", saved=True)
    assert store.append_message("owner", thread["id"], "user", "first")
    assert store.append_message("owner", thread["id"], "assistant", "reply")
    first = store.get_thread("owner", thread["id"], include_ids=True)["messages"][0]["id"]
    file = store.add_file("owner", thread["id"], "a.txt", "text", max_files=8, original=b"original", media_type="text/plain")
    assert store.get_original_file("other", thread["id"], file["id"]) is None
    branch = store.branch_thread("owner", thread["id"], through_message_id=first, request_key="once")
    assert store.branch_thread("owner", thread["id"], through_message_id=first, request_key="once")["id"] == branch["id"]
    assert [m["content"] for m in store.get_thread("owner", branch["id"])["messages"]] == ["first"]


def test_attachment_import_is_explicit_and_keeps_prior_revision(tmp_path):
    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    project = projects.create("alice", "project")
    thread = store.create_thread("alice", saved=True)
    upload = store.add_file("alice", thread["id"], "data.txt", "text", max_files=8, original=b"data")
    assert projects.get_project_revision("alice", project["id"])["files"] == []
    revision = projects.import_attachment("alice", project["id"], project["head"], "import", thread["id"], upload["id"], "data.txt", True)
    assert projects.import_attachment("alice", project["id"], project["head"], "import", thread["id"], upload["id"], "data.txt", True) == revision
    assert projects.get_project_revision("alice", project["id"], project["head"])["files"] == []
    assert projects.get_project_revision("alice", project["id"], revision)["files"][0]["content"] == b"data"
    assert store.delete_file("alice", thread["id"], upload["id"])
    assert projects.get_project_revision("alice", project["id"], revision)["files"][0]["content"] == b"data"


def test_project_paths_and_membership_are_owner_scoped(tmp_path):
    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    project = projects.create("alice", "project")
    thread = store.create_thread("bob", saved=True)
    assert not store.link_project("bob", thread["id"], project["id"])
    for bad in ("../secret", "/absolute", "C:/escape", "dir\\escape", "a//b"):
        with pytest.raises(ValueError):
            projects.commit("alice", project["id"], project["head"], "key", "", [{"path": bad, "content": b"x"}])


def test_legacy_adoption_requires_original_installation_and_keeps_clock(tmp_path):
    store = GeneralStore(tmp_path)
    old = store.create_thread("42")
    old_time = store.get_thread("42", old["id"])["updated_at"]
    owner = "a" * 32 + "." + "b" * 32
    assert store.adopt_legacy(owner, "42", int(time.time()) - 5) == 1
    assert store.get_thread("42", old["id"]) is None
    assert store.get_thread(owner, old["id"])["updated_at"] == old_time
    other = store.create_thread("43")
    replacement = "c" * 32 + "." + "d" * 32
    assert store.adopt_legacy(replacement, "43", 0) == 0
    assert store.get_thread("43", other["id"]) is not None


def test_deletion_ledger_replays_after_database_restore(tmp_path):
    import hashlib

    from general_chat import run_store

    store = GeneralStore(tmp_path, deletion_ledger_path=tmp_path / "independent" / "deletions.sqlite3")
    thread = store.create_thread("owner", saved=True)
    project = ProjectStore(store).create("owner", "project")
    owner = hashlib.sha256(b"owner").hexdigest()
    assert run_store.admit(store, "a" * 32, owner, project["id"], "b" * 64)
    backup_path = tmp_path / "backup.sqlite3"
    with store._connection() as source, sqlite3.connect(backup_path) as backup:
        source.backup(backup)
    run_store.finish(store, "a" * 32, owner, project["id"])
    assert store.delete_thread("owner", thread["id"])
    assert ProjectStore(store).delete("owner", project["id"])
    with sqlite3.connect(backup_path) as backup, sqlite3.connect(store.db_path) as destination:
        backup.backup(destination)
    assert store.replay_deletions() == 2
    assert store.get_thread("owner", thread["id"]) is None
    assert ProjectStore(store).get_project_revision("owner", project["id"]) is None
    assert not run_store.admit(store, "c" * 32, owner, project["id"], "b" * 64)
    assert run_store.pending_purges(store) == []
    run_store.finish(store, "a" * 32, owner, project["id"])
    assert run_store.pending_purges(store) == [{"owner": owner, "project_id": project["id"]}]


def test_deletions_survive_restoring_a_snapshot_from_before_identity_migration(tmp_path):
    store = GeneralStore(tmp_path, deletion_ledger_path=tmp_path / "independent" / "ledger.sqlite3")
    owner = "a" * 32 + "." + "b" * 32
    since = int(time.time()) - 5
    removed = store.create_thread("42")["id"]
    kept = store.create_thread("42")["id"]
    deleted_file = store.add_file("42", kept, "notes.txt", "private notes", max_files=2)
    other_file = store.add_file("42", kept, "keep.txt", "retained notes", max_files=2)
    backup_path = tmp_path / "legacy.sqlite3"
    with store._connection() as source, sqlite3.connect(backup_path) as backup:
        source.backup(backup)

    assert store.adopt_legacy(owner, "42", since) == 2
    assert store.delete_thread(owner, removed)
    assert store.delete_file(owner, kept, deleted_file["id"])
    with sqlite3.connect(backup_path) as backup, sqlite3.connect(store.db_path) as destination:
        backup.backup(destination)

    store.replay_deletions()
    assert store.adopt_legacy(owner, "42", since) == 1
    assert store.get_thread(owner, removed) is None
    assert store.get_thread("42", removed) is None
    assert store.get_file(owner, kept, deleted_file["id"]) is None
    assert store.get_file(owner, kept, other_file["id"])["name"] == "keep.txt"
    assert store.adopt_legacy(owner, "42", since) == 0


def test_missing_bound_deletion_ledger_fails_closed(tmp_path):
    ledger_path = tmp_path / "independent" / "deletions.sqlite3"
    store = GeneralStore(tmp_path, deletion_ledger_path=ledger_path)
    store.create_thread("owner", saved=True)
    ledger_path.unlink()
    with pytest.raises(RuntimeError, match="ledger is missing"):
        store.list_threads("owner")
