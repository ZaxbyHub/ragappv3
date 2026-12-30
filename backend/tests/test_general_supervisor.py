"""Contract tests use an inert driver; no VM or project code is launched."""

import asyncio
import base64
import hashlib
import sqlite3
import threading
import time
from contextlib import closing

import pytest
from fastapi import HTTPException

from general_chat import context, run_client, run_store
from general_chat.project_store import ProjectStore
from general_chat.run_router import purge_deleted_runs
from general_chat.store import GeneralStore
from general_runner.__main__ import dispatch
from general_runner.driver import DriverResult
from general_runner.supervisor import (
    MAX_OWNER_PENDING_STARTS,
    MAX_PENDING_STARTS,
    START_PERMIT_SECONDS,
    Rejected,
    StartBusy,
    StartRefused,
    Supervisor,
)

PROFILE = {"id": "fixture", "label": "Fixture", "platform": "test", "image": "pinned",
           "fixture": "fixture-v1", "dependencies": "none", "required_checks": ["independent"]}
OWNER = "a" * 64
PROJECT = "b" * 32


class FakeDriver:
    def __init__(self, clean=True, result=None):
        self.clean = clean
        self.result = result or DriverResult(0, (("independent", "passed"),))
        self.entered = threading.Event()
        self.release = threading.Event()
        self.cleanups = []

    def run(self, run_id, files, profile, cancelled):
        self.entered.set()
        deadline = time.monotonic() + 2
        while not self.release.is_set() and not cancelled.is_set() and time.monotonic() < deadline:
            self.release.wait(0.01)
        return self.result

    def cleanup(self, run_id):
        self.cleanups.append(run_id)
        return self.clean


def request(run_id=None, content=b"data", **overrides):
    result = {"version": 1, "operation": "start", "owner": OWNER, "grant_digest": "d" * 64,
              "id": run_id, "project_id": PROJECT, "revision_id": "c" * 32,
              "manifest_digest": hashlib.sha256(content).hexdigest(), "profile": PROFILE,
              "files": [{"path": "src/file.py", "size": len(content),
                         "sha256": hashlib.sha256(content).hexdigest(),
                         "content_base64": base64.b64encode(content).decode()}],
              "chain_root": run_id, "repair_of": None, "attempt": 0}
    result.update(overrides)
    return result


def reserve_request(supervisor, item):
    previous_id = item["id"]
    run_id = supervisor.reserve(item["owner"], item["project_id"], item["grant_digest"])
    item["id"] = run_id
    if item["chain_root"] == previous_id:
        item["chain_root"] = run_id
    return run_id


def start_reserved(supervisor, item):
    reserve_request(supervisor, item)
    return supervisor.start(item)


def assert_no_launch_history(supervisor):
    present = supervisor.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='no_launch'"
    ).fetchone()
    assert present is None or supervisor.db.execute("SELECT count(*) FROM no_launch").fetchone()[0] == 0


def terminal(supervisor, run_id, owner=OWNER):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        record = supervisor.get(owner, run_id)
        if record["state"] not in ("queued", "running"):
            return record
        time.sleep(0.01)
    pytest.fail("worker did not finish")


def test_profiles_empty_by_default_and_owner_isolation(tmp_path):
    driver = FakeDriver()
    supervisor = Supervisor(str(tmp_path / "state"), driver)
    assert supervisor.profiles() == []
    with pytest.raises(Rejected):
        start_reserved(supervisor, request())
    supervisor = Supervisor(str(tmp_path / "state2"), driver, [PROFILE])
    item = request()
    start_reserved(supervisor, item)
    assert driver.entered.wait(1)
    assert supervisor.start(item)["id"] == item["id"]
    collision_request = request(run_id=item["id"], content=b"changed")
    with pytest.raises(Rejected) as collision:
        supervisor.start(collision_request)
    assert not isinstance(collision.value, StartRefused)
    with pytest.raises(Rejected):
        supervisor.get("e" * 64, item["id"])
    busy = request()
    busy_id = reserve_request(supervisor, busy)
    with pytest.raises(StartBusy):
        supervisor.start(busy)
    with pytest.raises(StartRefused):
        supervisor.start(busy)
    assert_no_launch_history(supervisor)
    assert reconcile(supervisor, intent({**busy, "id": "9" * 32}))[0]["status"] == "no_launch"
    assert busy_id != item["id"]
    driver.release.set()
    record = terminal(supervisor, item["id"])
    assert record["state"] == "completed"
    assert record["cleanup_verified"] is True
    assert "grant_digest" not in record


def test_quarantine_blocks_new_work_and_recovery_reconciles(tmp_path):
    database = str(tmp_path / "state")
    driver = FakeDriver(clean=False)
    supervisor = Supervisor(database, driver, [PROFILE])
    item = request()
    start_reserved(supervisor, item)
    driver.release.set()
    assert terminal(supervisor, item["id"])["state"] == "quarantined"
    with pytest.raises(Rejected):
        start_reserved(supervisor, request())
    supervisor.db.close()
    driver.clean = True
    recovered = Supervisor(database, driver, [PROFILE])
    assert recovered.get(OWNER, item["id"])["state"] == "cancelled"
    assert recovered.get(OWNER, item["id"])["cleanup_verified"] is True


def test_project_fence_persists_and_cancellation_wins(tmp_path):
    database = str(tmp_path / "state")
    driver = FakeDriver()
    supervisor = Supervisor(database, driver, [PROFILE])
    item = request()
    start_reserved(supervisor, item)
    assert driver.entered.wait(1)
    pending = request()
    pending_id = reserve_request(supervisor, pending)
    assert supervisor.fence(OWNER, PROJECT) == {"cleanup_verified": True}
    assert supervisor.get(OWNER, item["id"])["state"] == "cancelled"
    assert supervisor.forget_project("e" * 64, PROJECT) == {"cleanup_verified": True}
    assert len(supervisor.list(OWNER, PROJECT)) == 1
    assert supervisor.forget_project(OWNER, PROJECT) == {"cleanup_verified": True}
    assert supervisor.list(OWNER, PROJECT) == []
    with pytest.raises(Rejected):
        supervisor.get(OWNER, item["id"])
    supervisor.db.close()
    supervisor = Supervisor(database, driver, [PROFILE])
    with pytest.raises(StartRefused):
        supervisor.start({**pending, "id": pending_id, "chain_root": pending_id})


def test_deleting_restored_project_purges_newer_supervisor_history(monkeypatch, tmp_path):
    store = GeneralStore(tmp_path)
    projects = ProjectStore(store)
    owner = run_store.owner_digest("alice")
    project = projects.create("alice", "Ran after backup")["id"]
    unused = projects.create("alice", "Never ran")["id"]
    backup_path = tmp_path / "before-run.sqlite3"
    with store._connection() as source, closing(sqlite3.connect(backup_path)) as backup:
        source.backup(backup)

    driver = FakeDriver()
    driver.release.set()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    calls = []
    online = False

    async def call(operation, **fields):
        assert operation == "forget_project"
        calls.append(fields)
        if not online:
            raise run_client.RunnerUnavailable()
        return dispatch(supervisor, {"version": 1, "operation": operation, **fields})

    monkeypatch.setattr(context, "saved_store", lambda: GeneralStore(tmp_path))
    monkeypatch.setattr(run_client, "call", call)
    try:
        for _ in range(2):
            item = request(owner=owner, project_id=project)
            run_id = reserve_request(supervisor, item)
            assert run_store.admit(store, run_id, owner, project, item["grant_digest"])
            supervisor.start(item)
            result = terminal(supervisor, run_id, owner)
            assert result["state"] == "completed" and result["cleanup_verified"] is True
            run_store.finish(store, run_id, owner, project)
        assert run_store.active(store) == []
        assert len(supervisor.list(owner, project)) == 2
        with closing(sqlite3.connect(backup_path)) as backup, closing(sqlite3.connect(store.db_path)) as dest:
            backup.backup(dest)
        assert store.replay_deletions() == 0
        assert projects.delete("alice", unused)
        asyncio.run(purge_deleted_runs())
        assert calls == []

        assert projects.delete("alice", project)
        pending = {"owner": owner, "project_id": project}
        assert run_store.pending_purges(store) == [pending], "deleting after restore missed newer runs"
        with closing(store._ledger()) as ledger:
            assert ledger.execute("SELECT count(*) FROM run_projects").fetchone()[0] == 1
            assert ledger.execute("SELECT count(*) FROM run_purges").fetchone()[0] == 1
        with pytest.raises(HTTPException) as error:
            asyncio.run(purge_deleted_runs())
        assert error.value.status_code == 503
        assert len(supervisor.list(owner, project)) == 2
        assert store.replay_deletions() == 0
        online = True
        asyncio.run(purge_deleted_runs())
        assert calls == [pending, pending]
        assert supervisor.list(owner, project) == []
        assert run_store.pending_purges(store) == []
        with closing(store._ledger()) as ledger:
            assert ledger.execute("SELECT count(*) FROM run_projects").fetchone()[0] == 0
            assert ledger.execute("SELECT count(*) FROM run_purges").fetchone()[0] == 0
            assert ledger.execute("SELECT count(*) FROM deletions").fetchone()[0] == 2
    finally:
        assert supervisor.fence()["cleanup_verified"]
        supervisor.db.close()


@pytest.mark.parametrize("change", [
    {"path": "../escape"}, {"path": "/absolute"}, {"path": "a\\b"},
    {"size": 200}, {"sha256": "0" * 64}, {"content_base64": "%%%"},
])
def test_input_validation(tmp_path, change):
    driver = FakeDriver()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = request()
    item["files"][0].update(change)
    with pytest.raises(Rejected):
        start_reserved(supervisor, item)
    assert not driver.entered.is_set()


def test_missing_independent_check_cannot_pass(tmp_path):
    driver = FakeDriver(result=DriverResult(0, ()))
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = request()
    start_reserved(supervisor, item)
    driver.release.set()
    assert terminal(supervisor, item["id"])["state"] == "failed"


def test_repair_must_follow_latest_failure(tmp_path):
    driver = FakeDriver(result=DriverResult(1, (("independent", "failed"),)))
    driver.release.set()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    first = request()
    start_reserved(supervisor, first)
    first_id = first["id"]
    assert terminal(supervisor, first_id)["state"] == "failed"
    repair = request(content=b"changed", chain_root=first_id, repair_of=first_id, attempt=1)
    start_reserved(supervisor, repair)
    repair_id = repair["id"]
    assert terminal(supervisor, repair_id)["state"] == "failed"
    repeated = request(content=b"changed again", chain_root=first_id,
                       repair_of=repair_id, attempt=2)
    with pytest.raises(Rejected):
        start_reserved(supervisor, repeated)


@pytest.mark.parametrize("clean", [True, False])
def test_failed_worker_start_recovers_admitted_job_without_false_refusal(monkeypatch, tmp_path, clean):
    driver = FakeDriver(clean=clean)
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = request()
    reserve_request(supervisor, item)

    def fail_start(_thread):
        raise RuntimeError("no slot")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(Rejected) as error:
            supervisor.start(item)
    assert not isinstance(error.value, StartRefused)
    assert not driver.entered.is_set() and driver.cleanups == [item["id"]]
    record = supervisor.get(OWNER, item["id"])
    assert record["state"] == ("cancelled" if clean else "quarantined")
    assert record["cleanup_verified"] is clean
    assert reconcile(supervisor, intent(item))[0]["status"] == ("settled" if clean else "unresolved")
    assert not supervisor.threads and not supervisor.events
    supervisor.db.close()


def test_global_fence_releases_only_after_verified_cleanup(tmp_path):
    database = str(tmp_path / "state")
    driver = FakeDriver(clean=False)
    supervisor = Supervisor(database, driver, [PROFILE])
    first = request()
    start_reserved(supervisor, first)
    first_id = first["id"]
    assert driver.entered.wait(1)
    assert supervisor.fence() == {"cleanup_verified": False}
    with pytest.raises(Rejected):
        start_reserved(supervisor, request())
    supervisor.db.close()
    driver.clean = True
    supervisor = Supervisor(database, driver, [PROFILE])
    driver.release.set()
    refused = request(run_id="2" * 32)
    with pytest.raises(StartRefused):
        supervisor.start(refused)
    recovered_item = request()
    start_reserved(supervisor, recovered_item)
    assert terminal(supervisor, recovered_item["id"])["state"] == "completed"
    assert supervisor.fence() == {"cleanup_verified": True}
    final_item = request()
    start_reserved(supervisor, final_item)
    assert terminal(supervisor, final_item["id"])["state"] == "completed"
    assert supervisor.get(OWNER, first_id)["state"] == "cancelled"


def test_owner_history_cap(tmp_path):
    driver = FakeDriver()
    driver.release.set()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    for _ in range(100):
        item = request()
        start_reserved(supervisor, item)
        assert terminal(supervisor, item["id"])["state"] == "completed"
    capped = request()
    reserve_request(supervisor, capped)
    with pytest.raises(StartRefused):
        supervisor.start(capped)
    with pytest.raises(StartRefused):
        supervisor.start(capped)
    assert_no_launch_history(supervisor)
    assert supervisor.db.execute("SELECT count(*) FROM start_permits").fetchone()[0] == 0
    supervisor.db.close()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    with pytest.raises(StartRefused):
        supervisor.start(capped)
    assert_no_launch_history(supervisor)


def test_pending_permit_capacity_and_expiry_recovery(monkeypatch, tmp_path):
    from general_runner import supervisor as supervisor_module

    now = [1_000]
    monkeypatch.setattr(supervisor_module.time, "time", lambda: now[0])
    supervisor = Supervisor(str(tmp_path / "state"), FakeDriver(), [PROFILE])
    owners = [f"{number:064x}" for number in range(MAX_PENDING_STARTS // MAX_OWNER_PENDING_STARTS + 1)]
    expired = request(owner=owners[0])
    reserve_request(supervisor, expired)
    for _ in range(MAX_OWNER_PENDING_STARTS - 1):
        supervisor.reserve(owners[0], PROJECT, "d" * 64)
    with pytest.raises(Rejected):
        supervisor.reserve(owners[0], PROJECT, "d" * 64)
    for n in range(MAX_OWNER_PENDING_STARTS, MAX_PENDING_STARTS):
        supervisor.reserve(owners[n // MAX_OWNER_PENDING_STARTS], PROJECT, "d" * 64)
    assert supervisor.db.execute("SELECT count(*) FROM start_permits").fetchone()[0] == MAX_PENDING_STARTS
    with pytest.raises(Rejected):
        supervisor.reserve(owners[-1], PROJECT, "d" * 64)
    now[0] += START_PERMIT_SECONDS
    with pytest.raises(StartRefused):
        supervisor.start(expired)
    recovered = supervisor.reserve(owners[-1], PROJECT, "d" * 64)
    assert len(recovered) == 32 and all(char in "0123456789abcdef" for char in recovered)
    assert supervisor.db.execute("SELECT count(*) FROM start_permits").fetchone()[0] == 1
    assert_no_launch_history(supervisor)
    supervisor.db.close()
    reopened = Supervisor(str(tmp_path / "state"), FakeDriver(), [PROFILE])
    with pytest.raises(StartRefused):
        reopened.start(request(run_id=recovered, owner=owners[-1]))
    assert reopened.db.execute("SELECT count(*) FROM start_permits").fetchone()[0] == 0
    assert reopened.list(owners[-1], PROJECT) == []
    reopened.db.close()


def intent(item):
    return {key: item[key] for key in ("id", "owner", "project_id", "grant_digest")}


def reconcile(supervisor, *items):
    return dispatch(supervisor, {"version": 1, "operation": "reconcile", "intents": list(items)})


def test_reconcile_unknown_barrier_survives_restart_and_delayed_start(tmp_path):
    database = str(tmp_path / "state")
    driver = FakeDriver()
    supervisor = Supervisor(database, driver, [PROFILE])
    item = request()
    reserve_request(supervisor, item)
    expected = [{"id": item["id"], "owner": OWNER, "project_id": PROJECT, "status": "no_launch"}]
    assert reconcile(supervisor, intent(item)) == expected
    assert reconcile(supervisor, intent(item)) == expected
    assert_no_launch_history(supervisor)
    assert supervisor.db.execute("SELECT count(*) FROM start_permits").fetchone()[0] == 0
    assert supervisor.list(OWNER, PROJECT) == []
    with pytest.raises(StartRefused):
        supervisor.start(item)
    supervisor.db.close()
    supervisor = Supervisor(database, driver, [PROFILE])
    assert reconcile(supervisor, intent(item)) == expected
    with pytest.raises(StartRefused):
        supervisor.start(item)
    assert not driver.entered.is_set()
    assert supervisor.forget_project(OWNER, PROJECT) == {"cleanup_verified": True}
    assert_no_launch_history(supervisor)
    with pytest.raises(StartRefused):
        supervisor.start(item)
    assert reconcile(supervisor, intent(item)) == expected
    assert_no_launch_history(supervisor)
    unknown = intent({**item, "id": "9" * 32})
    for _ in range(5):
        assert reconcile(supervisor, unknown)[0]["status"] == "no_launch"
    assert reconcile(supervisor, {**unknown, "owner": "e" * 64})[0]["status"] == "no_launch"
    assert_no_launch_history(supervisor)


def test_reconcile_live_settled_and_conflicting_identity(tmp_path):
    driver = FakeDriver()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = request()
    start_reserved(supervisor, item)
    assert driver.entered.wait(1)
    assert reconcile(supervisor, intent(item))[0]["status"] == "live"
    assert supervisor.start(item)["id"] == item["id"]
    for field, value in (("owner", "c" * 64), ("project_id", "9" * 32), ("grant_digest", "e" * 64)):
        wrong = {**intent(item), field: value}
        assert reconcile(supervisor, wrong)[0]["status"] == "unresolved"
    driver.release.set()
    assert terminal(supervisor, item["id"])["cleanup_verified"] is True
    assert reconcile(supervisor, intent(item))[0]["status"] == "settled"
    assert reconcile(supervisor, {**intent(item), "grant_digest": "e" * 64})[0]["status"] == "unresolved"


def test_reconcile_batch_preserves_order_and_owners_after_cancel(tmp_path):
    driver = FakeDriver()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    running = request()
    start_reserved(supervisor, running)
    other = request(run_id="9" * 32, owner="e" * 64, project_id="f" * 32)
    assert driver.entered.wait(1)
    assert reconcile(supervisor, intent(other), intent(running)) == [
        {"id": other["id"], "owner": other["owner"], "project_id": other["project_id"], "status": "no_launch"},
        {"id": running["id"], "owner": OWNER, "project_id": PROJECT, "status": "live"},
    ]
    assert supervisor.cancel(OWNER, running["id"])["cleanup_verified"] is True
    assert reconcile(supervisor, intent(running))[0]["status"] == "settled"
    with pytest.raises(StartRefused):
        supervisor.start(other)


def test_reconcile_quarantined_and_conflicting_barrier_are_unresolved(tmp_path):
    driver = FakeDriver(clean=False)
    driver.release.set()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    pending = request(owner="e" * 64, project_id="f" * 32)
    reserve_request(supervisor, pending)
    item = request()
    start_reserved(supervisor, item)
    assert terminal(supervisor, item["id"])["state"] == "quarantined"
    assert reconcile(supervisor, intent(item))[0]["status"] == "unresolved"
    absent = intent(pending)
    with pytest.raises(Rejected) as collision:
        supervisor.start({**pending, "owner": "d" * 64})
    assert not isinstance(collision.value, StartRefused)
    for field, value in (("owner", "c" * 64), ("project_id", "9" * 32), ("grant_digest", "e" * 64)):
        assert reconcile(supervisor, {**absent, field: value})[0]["status"] == "unresolved"
    assert reconcile(supervisor, absent)[0]["status"] == "no_launch"
    assert reconcile(supervisor, {**absent, "owner": "e" * 64})[0]["status"] == "no_launch"
    assert_no_launch_history(supervisor)


def test_reconcile_dispatch_rejects_malformed_batches_without_barriers(tmp_path):
    supervisor = Supervisor(str(tmp_path / "state"), FakeDriver(), [PROFILE])
    item = intent(request(run_id="9" * 32))
    for batch in ([], [item, item], [item] * 101, [item, {**item, "id": "bad"}],
                  [{**item, "extra": True}], [{**item, "grant_digest": None}]):
        with pytest.raises(Rejected):
            dispatch(supervisor, {"version": 1, "operation": "reconcile", "intents": batch})
    with pytest.raises(Rejected):
        dispatch(supervisor, {"version": 1, "operation": "reconcile", "intents": [item], "extra": 1})
    assert_no_launch_history(supervisor)


def test_reserve_dispatch_requires_exact_permit_fields(tmp_path):
    supervisor = Supervisor(str(tmp_path / "state"), FakeDriver(), [PROFILE])
    valid = {"version": 1, "operation": "reserve", "owner": OWNER,
             "project_id": PROJECT, "grant_digest": "d" * 64}
    run_id = dispatch(supervisor, valid)
    assert len(run_id) == 32 and all(char in "0123456789abcdef" for char in run_id)
    malformed = (
        {**valid, "extra": True},
        {key: value for key, value in valid.items() if key != "grant_digest"},
        {**valid, "owner": "invalid"},
        {**valid, "project_id": "bad"},
        {**valid, "grant_digest": None},
    )
    for request_body in malformed:
        with pytest.raises(Rejected):
            dispatch(supervisor, request_body)
    assert supervisor.db.execute("SELECT count(*) FROM start_permits").fetchone()[0] == 1


def test_invalid_paths_refused_without_certifying_existing_id(tmp_path):
    driver = FakeDriver()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    invalid = request()
    invalid["files"] = [{**invalid["files"][0], "path": "a"}, {**invalid["files"][0], "path": "a/b"}]
    invalid_id = reserve_request(supervisor, invalid)
    with pytest.raises(StartRefused):
        supervisor.start(invalid)
    assert reconcile(supervisor, intent(invalid))[0]["status"] == "no_launch"
    with pytest.raises(StartRefused):
        supervisor.start(request(run_id="8" * 32))
    live = request()
    start_reserved(supervisor, live)
    assert driver.entered.wait(1)
    collision = {**invalid, "id": live["id"], "chain_root": live["id"]}
    with pytest.raises(Rejected) as error:
        supervisor.start(collision)
    assert not isinstance(error.value, StartRefused)
    busy = request()
    reserve_request(supervisor, busy)
    with pytest.raises(StartBusy):
        supervisor.start(busy)
    with pytest.raises(StartRefused):
        supervisor.start(busy)
    assert reconcile(supervisor, intent(busy))[0]["status"] == "no_launch"
    assert_no_launch_history(supervisor)
    assert invalid_id != live["id"]
    driver.release.set()
    assert terminal(supervisor, live["id"])["cleanup_verified"] is True


def test_invalid_identity_cannot_create_no_launch_barrier(tmp_path):
    supervisor = Supervisor(str(tmp_path / "state"), FakeDriver(), [PROFILE])
    with pytest.raises(Rejected) as error:
        supervisor.reserve("invalid", PROJECT, "d" * 64)
    assert not isinstance(error.value, StartRefused)
    assert_no_launch_history(supervisor)
