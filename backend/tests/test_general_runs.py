"""Run receipts and owner-scoped route behavior; no contributed code executes."""

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from general_chat import context, run_client, run_store
from general_chat.auth import current_user
from general_chat.project_store import ProjectStore, RevisionConflict
from general_chat.run_router import (
    Input,
    _record,
    cancel_all_runs,
    cancel_expired_runs,
    cancel_project_runs,
    purge_deleted_runs,
    resume_runs,
    run_router,
)
from general_chat.store import GeneralStore

PROFILE = {"id": "python", "label": "Python", "platform": "linux", "image": "image-v1",
           "fixture": "fixture-v1", "dependencies": "catalog-v1", "required_checks": ["logic"]}


def _statuses(intents, status):
    return [{"id": item["id"], "owner": item["owner"], "project_id": item["project_id"],
             "status": status} for item in intents]


def receipt(**changes):
    value = {"id": "a" * 32, "project_id": "b" * 32, "revision_id": "c" * 32,
             "manifest_digest": "d" * 64, "state": "completed", "exit_code": 0,
             "cleanup_verified": True, "profile": PROFILE, "paths": ["a.py"],
             "checks": [{"id": "logic", "outcome": "passed"}],
             "chain_root": "a" * 32, "repair_of": None, "attempt": 0,
             "created_at": 1, "finished_at": 2, "duration_ms": 1000}
    value.update(changes)
    return value


@pytest.mark.parametrize("changes", [
    {"checks": []}, {"checks": [{"id": "logic", "outcome": "failed"}]},
    {"checks": [{"id": "logic", "outcome": "skipped"}]}, {"cleanup_verified": False},
    {"state": "cancelled"}, {"state": "quarantined"}, {"exit_code": False},
    {"duration_ms": None},
])
def test_no_verified_claim_without_complete_receipt(changes):
    assert _record(receipt(**changes))["verified"] is False


def test_complete_receipt_and_duplicate_checks():
    assert _record(receipt())["verified"] is True
    for value in (receipt(checks=[{"id": "logic", "outcome": "passed"}] * 2),
                  receipt(state=[]), receipt(checks=[{"id": "logic", "outcome": {}}])):
        with pytest.raises(HTTPException) as error:
            _record(value)
        assert error.value.status_code == 503


def test_preview_never_qualifies_as_an_independent_check():
    profile = {**PROFILE, "id": "browser-preview-v1", "required_checks": ["manual-preview"]}
    value = receipt(state="preview_finished", profile=profile, checks=[], exit_code=None)
    assert _record(value)["verified"] is False
    for missing in ({"cleanup_verified": False}, {"duration_ms": None}, {"exit_code": 0}):
        with pytest.raises(HTTPException, match="Invalid preview receipt"):
            _record({**value, **missing})
    claimed = receipt(profile=profile, checks=[{"id": "manual-preview", "outcome": "passed"}])
    assert _record(claimed)["verified"] is False
    for invalid in (True, "1", -1, 4097, 12.5):
        with pytest.raises(ValidationError):
            Input(kind="click", x=invalid, y=30)


def test_routes_scope_snapshot_and_history(monkeypatch, tmp_path):
    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    project = projects.create("alice", "Example")
    revision = projects.commit("alice", project["id"], project["head"], "key", "",
                               [{"path": "a.py", "content": b"x"}], ["a.py"])
    records = {}
    calls = []

    async def fake_call(operation, **fields):
        calls.append((operation, fields))
        if operation == "profiles":
            return [{**PROFILE, "qualified": True}]
        if operation == "reserve":
            assert set(fields) == {"owner", "project_id", "grant_digest"}
            return f"{len(calls):032x}"
        if operation == "start":
            record = receipt(id=fields["id"], project_id=fields["project_id"],
                             revision_id=fields["revision_id"], manifest_digest=fields["manifest_digest"],
                             state="running", checks=[], cleanup_verified=False,
                             chain_root=fields["chain_root"], repair_of=fields["repair_of"], attempt=fields["attempt"])
            records[fields["id"]] = (fields["owner"], record)
            return record
        if operation == "list":
            return [record for owner, record in records.values() if owner == fields["owner"]]
        owner, record = records[fields["id"]]
        if owner != fields["owner"]:
            raise run_client.RunnerUnavailable("not found")
        if operation == "cancel":
            record = {**record, "state": "cancelled", "cleanup_verified": True}
            records[fields["id"]] = (owner, record)
        return record

    async def authorize(request, owner):
        return None

    monkeypatch.setattr(context, "request_store", lambda request: store)
    monkeypatch.setattr(context, "saved_store", lambda: store)
    monkeypatch.setattr(context, "reauthorize", authorize)
    monkeypatch.setattr(run_client, "call", fake_call)
    monkeypatch.setattr("general_chat.run_router.read_grant", lambda digest: ["alice", ""])
    app = FastAPI()
    @app.middleware("http")
    async def grant(request, call_next):
        request.state.general_session = "e" * 64
        return await call_next(request)

    app.include_router(run_router())
    app.dependency_overrides[current_user] = lambda: "alice"
    client = TestClient(app)
    body = {"project_id": project["id"], "revision_id": revision, "profile": "python", "paths": ["a.py"]}
    for reservation in (None, "invalid", {"id": "a" * 32}):
        async def cannot_reserve(operation, _value=reservation, **fields):
            if operation == "reserve":
                if _value is None:
                    raise run_client.RunnerUnavailable("lost reservation")
                return _value
            return await fake_call(operation, **fields)

        with monkeypatch.context() as scoped:
            scoped.setattr(run_client, "call", cannot_reserve)
            assert client.post("/runs", json=body).status_code == 503
        assert run_store.active(store) == []
        assert not any(op == "start" for op, _ in calls)
    started = client.post("/runs", json=body)
    assert started.status_code == 200
    run = started.json()
    assert run["verified"] is False and run["paths"] == ["a.py"]
    assert calls[-1][1]["files"][0]["content_base64"] == "eA=="
    with monkeypatch.context() as scoped:
        def no_download(*args):
            pytest.fail("polling run history must not load the full file snapshot")

        scoped.setattr(ProjectStore, "get_project_revision", no_download)
        assert client.get(f'/projects/{project["id"]}/runs').json()[0]["id"] == run["id"]
        assert client.get(f'/runs/{run["id"]}').json()["paths"] == ["a.py"]
    assert client.post(f'/runs/{run["id"]}/cancel').json()["state"] == "cancelled"
    assert run_store.active(store) == []
    second = client.post("/runs", json=body).json()
    owner, record = records[second["id"]]
    completed = {**record, "state": "completed", "cleanup_verified": True}
    for change in ({"paths": ["wrong.py"]}, {"manifest_digest": "9" * 64}, {"revision_id": "d" * 32}):
        records[second["id"]] = (owner, {**completed, **change})
        assert client.get(f'/projects/{project["id"]}/runs').status_code == 503
        assert run_store.find(store, second["id"], owner) is not None
    records[second["id"]] = (owner, completed)
    assert client.get(f'/projects/{project["id"]}/runs').status_code == 200
    assert run_store.active(store) == []

    for error, status in ((run_client.RunnerBusy, 409), (run_client.RunnerNotStarted, 409),
                          (run_client.RunnerUnavailable, 503)):
        async def refused(operation, _error=error, **fields):
            if operation == "start":
                raise _error("test refusal")
            return await fake_call(operation, **fields)

        monkeypatch.setattr(run_client, "call", refused)
        assert client.post("/runs", json=body).status_code == status
        assert len(run_store.active(store)) == int(status == 503)
    monkeypatch.setattr(run_client, "call", fake_call)
    app.dependency_overrides[current_user] = lambda: "bob"
    assert client.get(f'/projects/{project["id"]}/runs').status_code == 404
    assert client.post("/runs", json=body).status_code == 404


def test_run_intent_is_persistent_and_fence_is_project_scoped(tmp_path):
    import general_chat.run_router as module

    store = GeneralStore(tmp_path)
    owner = module._owner("alice")
    project = ProjectStore(store).create("alice", "Race")["id"]
    assert run_store.admit(store, "a" * 32, owner, project, "d" * 64)
    reopened = GeneralStore(tmp_path)
    assert run_store.find(reopened, "a" * 32, owner)["grant_digest"] == "d" * 64
    with pytest.raises(RevisionConflict):
        ProjectStore(reopened).delete("alice", project)
    assert reopened.replay_deletions() == 0
    assert ProjectStore(reopened).get_project_revision("alice", project) is not None
    run_store.finish(reopened, "a" * 32, owner, project)
    assert ProjectStore(reopened).delete("alice", project)
    assert not run_store.admit(GeneralStore(tmp_path), "e" * 32, owner, project, "d" * 64)
    assert run_store.admit(reopened, "f" * 32, "b" * 64, "1" * 32, "d" * 64)
    assert not run_store.reject_start(reopened, "f" * 32, "e" * 64, "1" * 32, "d" * 64)
    assert run_store.find(reopened, "f" * 32, "b" * 64) is not None
    assert run_store.reject_start(reopened, "f" * 32, "b" * 64, "1" * 32, "d" * 64)
    assert run_store.find(reopened, "f" * 32, "b" * 64) is None


def test_lifecycle_cancels_revoked_grants_and_fences(monkeypatch, tmp_path):
    import general_chat.run_router as module

    operations = []
    owner = module._owner("alice")
    store = GeneralStore(tmp_path)
    monkeypatch.setattr(context, "saved_store", lambda: store)

    async def call(operation, **fields):
        operations.append((operation, fields))
        if operation == "reconcile":
            return _statuses(fields["intents"], "settled" if fields["intents"][0]["id"] == "1" * 32 else "live")
        if operation == "cancel":
            project = "c" * 32 if fields["id"] == "a" * 32 else "f" * 32
            return receipt(id=fields["id"], project_id=project, chain_root=fields["id"], state="cancelled")
        return {"cleanup_verified": True}

    monkeypatch.setattr(run_client, "call", call)
    monkeypatch.setattr(module, "read_grant", lambda digest: None)
    async def scenario():
        assert run_store.admit(store, "a" * 32, owner, "c" * 32, "b" * 64)
        await cancel_project_runs("alice", "c" * 32)
        # The deletion may still be aborted by the following auth check.
        assert run_store.admit(store, "d" * 32, owner, "c" * 32, "b" * 64)
        assert run_store.reject_start(store, "d" * 32, owner, "c" * 32, "b" * 64)
        assert run_store.admit(store, "e" * 32, owner, "f" * 32, "b" * 64)
        await cancel_expired_runs()
        assert run_store.admit(store, "1" * 32, owner, "2" * 32, "b" * 64)
        await cancel_all_runs()

    asyncio.run(scenario())
    assert [op for op, _ in operations] == ["reconcile", "cancel", "reconcile", "cancel", "cancel_all", "reconcile"]
    assert run_store.active(store) == []


def test_expired_cancel_settles_completed_run_with_verified_cleanup(monkeypatch, tmp_path):
    import general_chat.run_router as module

    store = GeneralStore(tmp_path)
    owner = module._owner("alice")
    monkeypatch.setattr(context, "saved_store", lambda: store)
    monkeypatch.setattr(module, "read_grant", lambda _digest: None)

    async def call(operation, **fields):
        if operation == "reconcile":
            return _statuses(fields["intents"], "live")
        assert operation == "cancel"
        return receipt(id=fields["id"], project_id="c" * 32, state="completed")

    monkeypatch.setattr(run_client, "call", call)
    assert run_store.admit(store, "a" * 32, owner, "c" * 32, "b" * 64)

    asyncio.run(module.cancel_expired_runs())

    assert run_store.find(store, "a" * 32, owner) is None


def test_unresolved_cancellation_does_not_block_other_expired_jobs(monkeypatch, tmp_path):
    import general_chat.run_router as module

    store = GeneralStore(tmp_path)
    owner = module._owner("alice")
    monkeypatch.setattr(context, "saved_store", lambda: store)
    monkeypatch.setattr(module, "read_grant", lambda _digest: None)

    async def call(operation, **fields):
        if operation == "reconcile":
            return _statuses(fields["intents"], "live")
        assert operation == "cancel"
        if fields["id"] == "1" * 32:
            raise run_client.RunnerUnavailable("lost response")
        project = "d" * 32 if fields["id"] == "2" * 32 else "c" * 32
        return receipt(id=fields["id"], project_id=project, chain_root=fields["id"], state="cancelled")

    monkeypatch.setattr(run_client, "call", call)
    for identity in "123":
        assert run_store.admit(store, identity * 32, owner, "c" * 32, "b" * 64)
    with pytest.raises(HTTPException) as pending:
        asyncio.run(cancel_expired_runs())
    assert pending.value.status_code == 503
    assert {item["id"] for item in run_store.active(store)} == {"1" * 32, "2" * 32}


def test_purge_requires_committed_deletion_and_verified_receipt(monkeypatch, tmp_path):
    import general_chat.run_router as module

    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    owner = module._owner("alice")

    def snapshot(name):
        path = tmp_path / name
        with store._connection() as source, closing(sqlite3.connect(path)) as backup:
            source.backup(backup)
        return path

    def restore(path):
        with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(store.db_path)) as dest:
            source.backup(dest)
        return store.replay_deletions()

    before_project = snapshot("empty.sqlite3")
    project = projects.create("alice", "History")["id"]
    unused = projects.create("alice", "Never run")["id"]
    before_run = snapshot("before-run.sqlite3")
    monkeypatch.setattr(context, "saved_store", lambda: store)
    assert run_store.admit(store, "a" * 32, owner, project, "b" * 64)
    run_store.finish(store, "a" * 32, owner, project)
    asyncio.run(cancel_project_runs("alice", project))
    assert run_store.pending_purges(store) == []
    assert not projects.delete("bob", project)
    assert projects.delete("alice", unused)
    assert run_store.pending_purges(store) == []
    assert projects.delete("alice", project)
    receipts = iter([{"cleanup_verified": 1}, {"cleanup_verified": True}])

    async def call(operation, **fields):
        assert operation == "forget_project"
        assert fields == {"owner": owner, "project_id": project}
        return next(receipts)

    monkeypatch.setattr(run_client, "call", call)
    with pytest.raises(HTTPException):
        asyncio.run(purge_deleted_runs())
    pending = [{"owner": owner, "project_id": project}]
    assert run_store.pending_purges(GeneralStore(tmp_path)) == pending
    # Neither snapshot has local run history. Only the independently backed
    # ledger knows the supervisor still owes a verified cleanup.
    assert restore(before_run) == 2
    assert run_store.pending_purges(store) == pending, "restore lost the pending supervisor purge"
    assert restore(before_project) == 0
    assert run_store.pending_purges(store) == pending
    assert not run_store.admit(store, "c" * 32, owner, project, "b" * 64)
    asyncio.run(purge_deleted_runs())
    assert run_store.pending_purges(store) == []
    assert restore(before_run) == 2
    assert run_store.pending_purges(store) == []
    asyncio.run(purge_deleted_runs())  # No duplicate call and no call for the unused project.
    assert not run_store.admit(store, "d" * 32, owner, project, "b" * 64)


def test_no_supervisor_needed_until_an_intent_exists(monkeypatch, tmp_path):
    store = GeneralStore(tmp_path)
    monkeypatch.setattr(context, "saved_store", lambda: store)

    async def unavailable(operation, **fields):
        raise run_client.RunnerUnavailable("missing")

    monkeypatch.setattr(run_client, "call", unavailable)
    async def scenario():
        await cancel_project_runs("alice", "a" * 32)
        await cancel_expired_runs()
        await cancel_all_runs()
        await resume_runs()
        assert run_store.admit(store, "b" * 32, "c" * 64, "d" * 32, "e" * 64)
        with pytest.raises(Exception):
            await cancel_all_runs()
        assert len(run_store.active(store)) == 1

    asyncio.run(scenario())


def test_lost_start_response_reconciles_without_restarting_or_launching_late(monkeypatch, tmp_path):
    from general_runner.__main__ import dispatch
    from general_runner.supervisor import StartRefused, Supervisor

    class InertDriver:
        def run(self, _run_id, _files, _profile, cancelled):
            cancelled.wait(5)

        def cleanup(self, _run_id):
            return True

    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    project = projects.create("alice", "Lost response")
    revision = projects.commit("alice", project["id"], project["head"], "key", "",
                               [{"path": p, "content": b"x"} for p in ("a", "a/b")], ["a"])
    supervisor = Supervisor(str(tmp_path / "runner.db"), InertDriver(), [PROFILE])
    sent = []

    async def call(operation, **fields):
        request = {"version": 1, "operation": operation, **fields}
        if operation != "start":
            return dispatch(supervisor, request)
        sent.append(request)
        # A healthy periodic sweep must not preempt the in-flight start.
        await cancel_expired_runs()
        if len(sent) > 1:
            try:
                dispatch(supervisor, request)
            except StartRefused as exc:
                raise run_client.RunnerNotStarted() from exc
        raise run_client.RunnerUnavailable("lost reply")

    async def authorize(request, owner):
        pass

    monkeypatch.setattr(context, "request_store", lambda request: store)
    monkeypatch.setattr(context, "saved_store", lambda: store)
    monkeypatch.setattr(context, "reauthorize", authorize)
    monkeypatch.setattr(run_client, "call", call)
    monkeypatch.setattr("general_chat.run_router.read_grant", lambda _: ["alice", ""])
    app = FastAPI()

    @app.middleware("http")
    async def grant(request, call_next):
        request.state.general_session = "e" * 64
        return await call_next(request)

    app.include_router(run_router())
    app.dependency_overrides[current_user] = lambda: "alice"
    body = {"project_id": project["id"], "revision_id": revision, "profile": "python", "paths": ["a"]}
    try:
        with TestClient(app) as client:
            # No request reached the supervisor. The missing reply is not proof.
            assert client.post("/runs", json=body).status_code == 503
            assert [row["id"] for row in run_store.active(store)] == [sent[0]["id"]]
            asyncio.run(cancel_expired_runs())
            assert run_store.active(store) == []
            with pytest.raises(StartRefused):
                dispatch(supervisor, sent[0])

            # This time the launch happened. Keep monitoring the live job.
            assert client.post("/runs", json=body).status_code == 503
            asyncio.run(cancel_expired_runs())
            assert [row["id"] for row in run_store.active(store)] == [sent[1]["id"]]
            monkeypatch.setattr("general_chat.run_router.read_grant", lambda _: None)
            asyncio.run(cancel_expired_runs())
            assert run_store.active(store) == []
            assert supervisor.get(sent[1]["owner"], sent[1]["id"])["state"] == "cancelled"

            # A file and a child of the same path cannot both be materialized.
            response = client.post("/runs", json={**body, "paths": ["a", "a/b"]})
            assert response.status_code == 409
            assert run_store.active(store) == []
            assert len(supervisor.list(sent[1]["owner"], project["id"])) == 1
    finally:
        assert supervisor.fence()["cleanup_verified"]
        supervisor.db.close()


def test_reconciliation_pages_past_unresolved_and_invalid_receipts(monkeypatch, tmp_path):
    store = GeneralStore(tmp_path)
    monkeypatch.setattr(context, "saved_store", lambda: store)
    owner = "b" * 64
    assert run_store.admit(store, "0" * 32, owner, "e" * 32, "d" * 64)
    with store._connection() as conn:
        conn.executemany("INSERT INTO gc_run_intents VALUES (?, ?, ?, ?)",
                         [(f"{n:032x}", "a" * 64, "c" * 32, "d" * 64) for n in range(1, 1005)])
    sizes = []

    async def call(operation, **fields):
        assert operation == "reconcile"
        items = fields["intents"]
        sizes.append(len(items))
        results = _statuses(items, "no_launch")
        if len(sizes) == 1:
            results[0]["status"] = "unresolved"
            results[1]["owner"] = owner
            results[2]["project_id"] = "f" * 32
            results[3]["id"] = results[4]["id"]
            results[5]["extra"] = True
        return results

    monkeypatch.setattr(run_client, "call", call)
    with pytest.raises(HTTPException) as error:
        asyncio.run(cancel_expired_runs())
    assert error.value.status_code == 503
    assert sizes == [100] * 10 + [5]
    assert [int(row["id"], 16) for row in run_store.active(store)] == [0, 1, 2, 3, 5]
    asyncio.run(cancel_expired_runs())
    assert run_store.active(store) == []


def test_failed_startup_retries_cleanup_then_stops_global_cancellation(monkeypatch, tmp_path):
    from general_chat import main

    store = GeneralStore(tmp_path)
    monkeypatch.setattr(context, "saved_store", lambda: store)
    owner = "a" * 64
    assert run_store.admit(store, "b" * 32, owner, "c" * 32, "d" * 64)
    operations = []

    async def call(operation, **fields):
        operations.append(operation)
        if len(operations) == 1:
            raise run_client.RunnerUnavailable()
        if operation == "cancel_all":
            return {"cleanup_verified": True}
        assert operation == "reconcile"
        return _statuses(fields["intents"], "no_launch")

    monkeypatch.setattr(run_client, "call", call)

    async def scenario():
        swept = asyncio.Event()
        pause = asyncio.Event()
        ticks = 0

        async def observe_sweep():
            nonlocal ticks
            ticks += 1
            if ticks == 2:
                swept.set()
                await pause.wait()

        monkeypatch.setattr("general_chat.run_router.read_grant", lambda _: None)
        monkeypatch.setattr(main, "_store", lambda: store)
        monkeypatch.setattr(main, "_expire_threads_loop", pause.wait)
        monkeypatch.setattr(GeneralStore, "list_temporary_sessions", lambda: [])
        monkeypatch.setattr(main, "purge_deleted_runs", observe_sweep)
        monkeypatch.setattr(main, "RUN_GRANT_REVIEW_SECONDS", 0, raising=False)
        async with main.lifespan(main.app):
            # The first attempt failed. The background sweep has not yet run.
            assert not run_store.admit(store, "1" * 32, owner, "c" * 32, "d" * 64)
            await asyncio.wait_for(swept.wait(), timeout=8)
            assert operations == ["cancel_all", "cancel_all", "reconcile"]
            assert run_store.active(store) == []
            assert run_store.admit(store, "2" * 32, owner, "c" * 32, "d" * 64)
            assert run_store.reject_start(store, "2" * 32, owner, "c" * 32, "d" * 64)

    asyncio.run(scenario())


def test_failed_project_delete_keeps_admission_and_history_until_commit(monkeypatch, tmp_path):
    import general_chat.run_router as module

    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    owner = module._owner("alice")
    project = projects.create("alice", "Preserve on abort")["id"]
    monkeypatch.setattr(context, "saved_store", lambda: store)
    assert run_store.admit(store, "1" * 32, owner, project, "a" * 64)

    async def call(operation, **fields):
        raise run_client.RunnerUnavailable()

    monkeypatch.setattr(run_client, "call", call)
    with pytest.raises(HTTPException) as error:
        asyncio.run(cancel_project_runs("alice", project))
    assert error.value.status_code == 503
    assert run_store.find(store, "1" * 32, owner) is not None
    assert run_store.admit(store, "2" * 32, owner, project, "a" * 64)
    run_store.finish_many(store, owner, project, ["1" * 32, "2" * 32])

    def unavailable(*_args):
        raise OSError("ledger offline")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_record_deletion", unavailable)
        with pytest.raises(OSError, match="ledger offline"):
            projects.delete("alice", project)
    assert run_store.pending_purges(store) == []
    assert projects.get_project_revision("alice", project) is not None
    # A thread update can reject deletion after the fence has been staged.
    # Neither the permanent decision nor the controller fence may survive.
    thread = store.create_thread("alice", saved=True, project_id=project)["id"]
    with store._connection() as conn:
        conn.execute("""CREATE TRIGGER reject_unlink BEFORE UPDATE OF project_id ON threads
                        BEGIN SELECT RAISE(ABORT, 'thread busy'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="thread busy"):
        projects.delete("alice", project)
    with store._connection() as conn:
        conn.execute("DROP TRIGGER reject_unlink")
    assert store.replay_deletions() == 0, "thread rejection persisted a deletion"
    assert store.get_thread("alice", thread)["project_id"] == project
    assert run_store.admit(GeneralStore(tmp_path), "3" * 32, owner, project, "a" * 64)
    run_store.finish(store, "3" * 32, owner, project)
    assert projects.delete("alice", project)
    assert store.get_thread("alice", thread)["project_id"] is None
    assert run_store.pending_purges(store) == [{"owner": owner, "project_id": project}]
    assert not run_store.admit(store, "4" * 32, owner, project, "a" * 64)


def test_committed_project_deletion_blocks_new_work_before_replay(monkeypatch, tmp_path):
    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    owner = run_store.owner_digest("alice")
    saved = projects.create("alice", "Delete")
    project, head = saved["id"], saved["head"]
    kept = projects.create("alice", "Keep")
    linked = store.create_thread("alice", saved=True, project_id=project)["id"]
    assert run_store.admit(store, "1" * 32, owner, project, "a" * 64)
    run_store.finish(store, "1" * 32, owner, project)
    record = store._record_deletion

    def interrupt(*args):
        record(*args)
        raise OSError("controller commit interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_record_deletion", interrupt)
        with pytest.raises(OSError, match="controller commit interrupted"):
            projects.delete("alice", project)
    # The local transaction rolled back, including its fence. The independent
    # decision is already final, even for a launch holding an earlier snapshot.
    with store._connection() as conn:
        assert conn.execute("SELECT 1 FROM gc_projects WHERE id=?", (project,)).fetchone()
        assert not conn.execute("SELECT 1 FROM gc_run_fences WHERE project_id=?", (project,)).fetchone()
    assert not run_store.admit(store, "2" * 32, owner, project, "a" * 64), "admitted after durable deletion"
    assert not run_store.admit(store, "2" * 32, run_store.owner_digest("bob"), kept["id"], "a" * 64)
    assert not run_store.active(store)
    assert projects.get_project_revision("alice", project) is None
    assert projects.revisions("alice", project) is None
    assert projects.run_metadata("alice", project, {head}) is None
    assert [p["id"] for p in projects.list("alice")] == [kept["id"]]
    assert projects.commit("alice", project, head, "late", "", []) is None
    assert projects.import_attachment("alice", project, head, "late", linked, 1, "late.txt") is None
    with pytest.raises(ValueError, match="project not found"):
        store.create_thread("alice", saved=True, project_id=project)
    branch = store.branch_thread("alice", linked)["id"]
    assert store.get_thread("alice", branch)["project_id"] is None
    assert not store.link_project("alice", branch, project)
    assert projects.commit("alice", kept["id"], kept["head"], "ok", "edit", [])
    assert run_store.pending_purges(store) == []

    reopened = GeneralStore(tmp_path)
    assert reopened.replay_deletions() == 1
    assert reopened.replay_deletions() == 0
    assert reopened.get_thread("alice", linked)["project_id"] is None
    assert not run_store.admit(reopened, "3" * 32, owner, project, "a" * 64)
    assert run_store.pending_purges(reopened) == [{"owner": owner, "project_id": project}]


def test_isolated_socket_profiles_and_invalid_response(monkeypatch, tmp_path):
    async def scenario():
        path = str(tmp_path / "runner.sock")
        busy = {"version": 1, "ok": False, "error": "busy", "no_launch": True}
        responses = iter([{"version": 1, "ok": True, "result": [{**PROFILE, "qualified": True}]},
                          {"version": 1, "ok": False}, busy, busy, {**busy, "error": "not_admitted"},
                          {**busy, "version": True}, {**busy, "no_launch": 1}, {**busy, "extra": 0}])

        async def serve(reader, writer):
            request = json.loads(await reader.readline())
            assert request["operation"] in {"profiles", "start"}
            writer.write(json.dumps(next(responses)).encode() + b"\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        monkeypatch.setattr(run_client, "SOCKET", path)
        server = None
        if sys.platform == "linux":
            server = await asyncio.start_unix_server(serve, path=path)
            os.chmod(path, 0o600)
        else:
            import struct
            from types import SimpleNamespace

            with open(path, "wb"):
                pass

            class Reader:
                async def readline(self):
                    return json.dumps(next(responses)).encode() + b"\n"

            class Peer:
                def getsockopt(self, *_args):
                    return struct.pack("3i", 0, os.lstat(path).st_uid, 0)

            class Writer:
                def get_extra_info(self, name):
                    return Peer() if name == "socket" else None

                def write(self, payload):
                    request = json.loads(payload)
                    assert request["operation"] in {"profiles", "start"}

                async def drain(self):
                    pass

                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            async def open_unix_connection(sock_path, *, limit):
                assert sock_path == path
                assert limit == run_client.MAX_RESPONSE + 1
                return Reader(), Writer()

            monkeypatch.setattr(run_client, "_trusted_socket", lambda _info: True)
            monkeypatch.setattr(run_client, "socket", SimpleNamespace(SO_PEERCRED=1, SOL_SOCKET=1))
            monkeypatch.setattr(
                run_client,
                "asyncio",
                SimpleNamespace(
                    open_unix_connection=open_unix_connection,
                    wait_for=asyncio.wait_for,
                    TimeoutError=asyncio.TimeoutError,
                    LimitOverrunError=asyncio.LimitOverrunError,
                ),
            )
        try:
            assert await run_client.profiles() == [PROFILE]
            for operation, expected in (
                ("profiles", run_client.RunnerUnavailable), ("profiles", run_client.RunnerUnavailable),
                ("start", run_client.RunnerBusy), ("start", run_client.RunnerNotStarted),
                *[("start", run_client.RunnerUnavailable)] * 3,
            ):
                with pytest.raises(expected) as error:
                    await run_client.call(operation)
                assert type(error.value) is expected
        finally:
            if server is not None:
                server.close()
                await server.wait_closed()

    asyncio.run(scenario())
