"""Contract tests use an inert driver; no VM or project code is launched."""

import base64
import hashlib
import json
import threading
import time

import pytest

from general_runner.driver import DriverResult
from general_runner.supervisor import Rejected, StartBusy, StartRefused, Supervisor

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


def request(run_id="1" * 32, content=b"data", **overrides):
    result = {"version": 1, "operation": "start", "owner": OWNER, "grant_digest": "d" * 64,
              "id": run_id, "project_id": PROJECT, "revision_id": "c" * 32,
              "manifest_digest": hashlib.sha256(content).hexdigest(), "profile": PROFILE,
              "files": [{"path": "src/file.py", "size": len(content),
                         "sha256": hashlib.sha256(content).hexdigest(),
                         "content_base64": base64.b64encode(content).decode()}],
              "chain_root": run_id, "repair_of": None, "attempt": 0}
    result.update(overrides)
    return result


def terminal(supervisor, run_id):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        record = supervisor.get(OWNER, run_id)
        if record["state"] not in ("queued", "running"):
            return record
        time.sleep(0.01)
    pytest.fail("worker did not finish")


def test_profiles_empty_by_default_and_owner_isolation(tmp_path):
    driver = FakeDriver()
    supervisor = Supervisor(str(tmp_path / "state"), driver)
    assert supervisor.profiles() == []
    with pytest.raises(Rejected):
        supervisor.start(request())
    supervisor = Supervisor(str(tmp_path / "state2"), driver, [PROFILE])
    item = request()
    supervisor.start(item)
    assert driver.entered.wait(1)
    assert supervisor.start(item)["id"] == item["id"]
    with pytest.raises(Rejected) as collision:
        supervisor.start(request(content=b"changed"))
    assert not isinstance(collision.value, StartRefused)
    with pytest.raises(Rejected):
        supervisor.get("e" * 64, item["id"])
    with pytest.raises(StartBusy):
        supervisor.start(request(run_id="2" * 32))
    driver.release.set()
    record = terminal(supervisor, item["id"])
    assert record["state"] == "completed"
    assert record["cleanup_verified"] is True
    assert "grant_digest" not in record


def test_quarantine_blocks_new_work_and_recovery_reconciles(tmp_path):
    database = str(tmp_path / "state")
    driver = FakeDriver(clean=False)
    supervisor = Supervisor(database, driver, [PROFILE])
    supervisor.start(request())
    driver.release.set()
    assert terminal(supervisor, "1" * 32)["state"] == "quarantined"
    with pytest.raises(Rejected):
        supervisor.start(request(run_id="2" * 32))
    supervisor.db.close()
    driver.clean = True
    recovered = Supervisor(database, driver, [PROFILE])
    assert recovered.get(OWNER, "1" * 32)["state"] == "cancelled"
    assert recovered.get(OWNER, "1" * 32)["cleanup_verified"] is True


def test_project_fence_persists_and_cancellation_wins(tmp_path):
    database = str(tmp_path / "state")
    driver = FakeDriver()
    supervisor = Supervisor(database, driver, [PROFILE])
    supervisor.start(request())
    assert driver.entered.wait(1)
    assert supervisor.fence(OWNER, PROJECT) == {"cleanup_verified": True}
    assert supervisor.get(OWNER, "1" * 32)["state"] == "cancelled"
    assert supervisor.forget_project("e" * 64, PROJECT) == {"cleanup_verified": True}
    assert len(supervisor.list(OWNER, PROJECT)) == 1
    assert supervisor.forget_project(OWNER, PROJECT) == {"cleanup_verified": True}
    assert supervisor.list(OWNER, PROJECT) == []
    with pytest.raises(Rejected):
        supervisor.get(OWNER, "1" * 32)
    supervisor.db.close()
    supervisor = Supervisor(database, driver, [PROFILE])
    with pytest.raises(StartRefused):
        supervisor.start(request(run_id="2" * 32))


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
        supervisor.start(item)
    assert not driver.entered.is_set()


def test_missing_independent_check_cannot_pass(tmp_path):
    driver = FakeDriver(result=DriverResult(0, ()))
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    supervisor.start(request())
    driver.release.set()
    assert terminal(supervisor, "1" * 32)["state"] == "failed"


def test_repair_must_follow_latest_failure(tmp_path):
    driver = FakeDriver(result=DriverResult(1, (("independent", "failed"),)))
    driver.release.set()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    supervisor.start(request())
    assert terminal(supervisor, "1" * 32)["state"] == "failed"
    repair = request(run_id="2" * 32, content=b"changed", chain_root="1" * 32,
                     repair_of="1" * 32, attempt=1)
    supervisor.start(repair)
    assert terminal(supervisor, "2" * 32)["state"] == "failed"
    repeated = request(run_id="3" * 32, content=b"changed again", chain_root="1" * 32,
                       repair_of="2" * 32, attempt=2)
    with pytest.raises(Rejected):
        supervisor.start(repeated)


def test_global_fence_releases_only_after_verified_cleanup(tmp_path):
    database = str(tmp_path / "state")
    driver = FakeDriver(clean=False)
    supervisor = Supervisor(database, driver, [PROFILE])
    supervisor.start(request())
    assert driver.entered.wait(1)
    assert supervisor.fence() == {"cleanup_verified": False}
    with pytest.raises(Rejected):
        supervisor.start(request(run_id="2" * 32))
    supervisor.db.close()
    driver.clean = True
    supervisor = Supervisor(database, driver, [PROFILE])
    driver.release.set()
    supervisor.start(request(run_id="2" * 32))
    assert terminal(supervisor, "2" * 32)["state"] == "completed"
    assert supervisor.fence() == {"cleanup_verified": True}
    supervisor.start(request(run_id="3" * 32))
    assert terminal(supervisor, "3" * 32)["state"] == "completed"


def test_owner_history_cap(tmp_path):
    driver = FakeDriver()
    driver.release.set()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    supervisor.start(request())
    receipt = terminal(supervisor, "1" * 32)
    for number in range(2, 101):
        run_id = f"{number:032x}"
        item = {**receipt, "id": run_id, "chain_root": run_id}
        supervisor.db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)",
                              (run_id, OWNER, PROJECT, "d" * 64, "f" * 64, json.dumps(item)))
    with pytest.raises(Rejected):
        supervisor.start(request(run_id="f" * 32))
