"""Run receipts and owner-scoped route behavior; no contributed code executes."""

import asyncio
import json
import os
import sys

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from general_chat import context, run_client, run_store
from general_chat.auth import current_user
from general_chat.project_store import ProjectStore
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
    store = GeneralStore(tmp_path)
    assert run_store.admit(store, "a" * 32, "b" * 64, "c" * 32, "d" * 64)
    reopened = GeneralStore(tmp_path)
    assert run_store.find(reopened, "a" * 32, "b" * 64)["grant_digest"] == "d" * 64
    assert len(run_store.fence(reopened, "b" * 64, "c" * 32)) == 1
    assert not run_store.admit(reopened, "e" * 32, "b" * 64, "c" * 32, "d" * 64)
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
        if operation == "cancel":
            return receipt(id=fields["id"], project_id="f" * 32, chain_root=fields["id"], state="cancelled")
        return {"cleanup_verified": True}

    monkeypatch.setattr(run_client, "call", call)
    monkeypatch.setattr(module, "read_grant", lambda digest: None)
    async def scenario():
        assert run_store.admit(store, "a" * 32, owner, "c" * 32, "b" * 64)
        await cancel_project_runs("alice", "c" * 32)
        assert not run_store.admit(store, "d" * 32, owner, "c" * 32, "b" * 64)
        assert run_store.admit(store, "e" * 32, owner, "f" * 32, "b" * 64)
        await cancel_expired_runs()
        assert run_store.admit(store, "1" * 32, owner, "2" * 32, "b" * 64)
        await cancel_all_runs()

    asyncio.run(scenario())
    assert [operation for operation, _ in operations] == ["cancel_project", "cancel", "cancel_all"]
    assert run_store.active(store) == []


def test_expired_cancel_settles_completed_run_with_verified_cleanup(monkeypatch, tmp_path):
    import general_chat.run_router as module

    store = GeneralStore(tmp_path)
    owner = module._owner("alice")
    monkeypatch.setattr(context, "saved_store", lambda: store)
    monkeypatch.setattr(module, "read_grant", lambda _digest: None)

    async def call(operation, **fields):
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
    project = projects.create("alice", "History")["id"]
    monkeypatch.setattr(context, "saved_store", lambda: store)
    assert run_store.admit(store, "a" * 32, owner, project, "b" * 64)
    run_store.finish(store, "a" * 32, owner, project)
    asyncio.run(cancel_project_runs("alice", project))
    assert run_store.pending_purges(store) == []
    assert not projects.delete("bob", project)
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
    assert run_store.pending_purges(GeneralStore(tmp_path)) == [{"owner": owner, "project_id": project}]
    asyncio.run(purge_deleted_runs())
    assert run_store.pending_purges(store) == []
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
