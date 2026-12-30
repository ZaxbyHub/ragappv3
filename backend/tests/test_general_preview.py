"""Preview supervisor contract with an inert driver; no guest or browser is run."""

import base64
import hashlib
import threading
import time

import pytest

from general_runner.driver import DriverResult
from general_runner.supervisor import Rejected, Supervisor

OWNER = "a" * 64
PROFILE = {"id": "preview", "label": "Preview", "platform": "test", "image": "pinned",
           "fixture": "fixture", "dependencies": "offline", "required_checks": ["not-a-test"]}
PNG = b"\x89PNG\r\n\x1a\nfixture"


def request(run_id=None):
    content = b"data"
    return {"version": 1, "operation": "start", "owner": OWNER, "grant_digest": "d" * 64,
            "id": run_id, "project_id": "b" * 32, "revision_id": "c" * 32,
            "manifest_digest": hashlib.sha256(content).hexdigest(), "profile": PROFILE,
            "files": [{"path": "index.html", "size": len(content),
                       "sha256": hashlib.sha256(content).hexdigest(),
                       "content_base64": base64.b64encode(content).decode()}],
            "chain_root": run_id, "repair_of": None, "attempt": 0}


def start_reserved(supervisor, item=None):
    item = request() if item is None else item
    previous_id = item["id"]
    item["id"] = supervisor.reserve(item["owner"], item["project_id"], item["grant_digest"])
    if item["chain_root"] == previous_id:
        item["chain_root"] = item["id"]
    supervisor.start(item)
    return item


class PreviewFake:
    def __init__(self, clean=True):
        self.clean = clean
        self.started = threading.Event()
        self.release = threading.Event()
        self.image = PNG
        self.result = True
        self.inputs = []
        self.cleanups = []

    def is_preview(self, profile):
        return profile == PROFILE

    def run_preview(self, run_id, files, profile, cancelled, ready):
        ready()
        self.started.set()
        while not cancelled.is_set() and not self.release.wait(0.01):
            pass
        return self.result

    def run(self, *args):
        raise AssertionError("preview entered CLI driver")

    def frame(self, run_id):
        return self.image

    def input(self, run_id, event):
        self.inputs.append((run_id, event))

    def cleanup(self, run_id):
        self.cleanups.append(run_id)
        return self.clean


def terminal(supervisor, run_id):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        record = supervisor.get(OWNER, run_id)
        if record["state"] not in ("queued", "running", "preview"):
            return record
        time.sleep(0.01)
    pytest.fail("preview did not finish")


def test_preview_owner_validation_cancellation_and_no_pass(tmp_path):
    driver = PreviewFake()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    assert supervisor.get(OWNER, run_id)["state"] == "preview"
    other = request()
    with pytest.raises(Rejected):
        start_reserved(supervisor, other)
    assert base64.b64decode(supervisor.frame(OWNER, run_id)) == PNG
    assert supervisor.input(OWNER, run_id, {"kind": "click", "x": 0, "y": 4096}) == {"accepted": True}
    assert driver.inputs == [(run_id, {"kind": "click", "x": 0, "y": 4096})]
    for operation in (lambda: supervisor.frame("e" * 64, run_id),
                      lambda: supervisor.input("e" * 64, run_id, {"kind": "keydown", "key": "Enter"})):
        with pytest.raises(Rejected):
            operation()
    result = supervisor.cancel(OWNER, run_id)
    assert result["state"] == "cancelled" and result["cleanup_verified"]
    assert result["checks"] == [] and result["exit_code"] is None
    with pytest.raises(Rejected):
        supervisor.frame(OWNER, run_id)


@pytest.mark.parametrize("event", [
    {"kind": "click", "x": True, "y": 1}, {"kind": "click", "x": 4097, "y": 0},
    {"kind": "click", "x": 1}, {"kind": "keydown", "key": []},
    {"kind": "keydown", "key": "a"}, {"kind": "keyup", "key": "Enter", "x": 1},
])
def test_rejects_bad_input_before_driver(tmp_path, event):
    driver = PreviewFake()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    with pytest.raises(Rejected):
        supervisor.input(OWNER, run_id, event)
    assert driver.inputs == []
    supervisor.cancel(OWNER, run_id)


@pytest.mark.parametrize("image", [b"", b"not a PNG", PNG + b"x" * (1024 * 1024), "string"])
def test_rejects_bad_frame_and_preview_exit_cannot_pass(tmp_path, image):
    driver = PreviewFake()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    driver.image = image
    with pytest.raises(Rejected):
        supervisor.frame(OWNER, run_id)
    driver.release.set()
    record = terminal(supervisor, run_id)
    assert record["state"] == "cancelled" and record["cleanup_verified"]
    assert record["checks"] == [] and record["exit_code"] is None


def test_preview_completion_never_accepts_driver_pass(tmp_path):
    driver = PreviewFake()
    driver.result = DriverResult(0, (("not-a-test", "passed"),))
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    driver.release.set()
    record = terminal(supervisor, run_id)
    assert record["state"] == "failed" and record["cleanup_verified"]
    assert record["checks"] == [] and record["exit_code"] is None


def test_normal_preview_expiry_is_not_a_test_pass(tmp_path):
    driver = PreviewFake()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    driver.release.set()
    record = terminal(supervisor, run_id)
    assert record["state"] == "preview_finished" and record["cleanup_verified"]
    assert record["checks"] == [] and record["exit_code"] is None


def test_invalid_initial_frame_never_publishes_preview(tmp_path):
    driver = PreviewFake()
    driver.image = b"invalid"
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    record = terminal(supervisor, run_id)
    assert record["state"] == "failed" and record["cleanup_verified"]
    assert not driver.started.is_set()
    with pytest.raises(Rejected):
        supervisor.frame(OWNER, run_id)


def test_preview_quarantine_and_crash_recovery(tmp_path):
    database = str(tmp_path / "state")
    driver = PreviewFake(clean=False)
    supervisor = Supervisor(database, driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    assert supervisor.fence(OWNER, item["project_id"]) == {"cleanup_verified": False}
    assert supervisor.get(OWNER, run_id)["state"] == "quarantined"
    supervisor.db.close()
    driver.clean = True
    recovered = Supervisor(database, driver, [PROFILE])
    assert recovered.get(OWNER, run_id)["state"] == "cancelled"
    assert recovered.get(OWNER, run_id)["cleanup_verified"] is True
    assert driver.cleanups == [run_id, run_id]
    recovered.db.close()


def test_restart_reconciles_persisted_preview(tmp_path):
    database = str(tmp_path / "state")
    driver = PreviewFake()
    supervisor = Supervisor(database, driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    supervisor.cancel(OWNER, run_id)
    # Simulate the durable state left by a process dying during an active lease.
    record = supervisor.get(OWNER, run_id)
    record.update(state="preview", cleanup_verified=False, finished_at=None, duration_ms=None)
    supervisor._save(record)
    supervisor.db.close()
    recovered = Supervisor(database, driver, [PROFILE])
    assert recovered.get(OWNER, run_id)["state"] == "cancelled"
    assert recovered.get(OWNER, run_id)["cleanup_verified"] is True
    assert driver.cleanups == [run_id, run_id]
    recovered.db.close()


def test_dispatch_requires_exact_preview_fields(tmp_path):
    from general_runner.__main__ import dispatch

    driver = PreviewFake()
    supervisor = Supervisor(str(tmp_path / "state"), driver, [PROFILE])
    item = start_reserved(supervisor)
    run_id = item["id"]
    assert driver.started.wait(1)
    frame = dispatch(supervisor, {"version": 1, "operation": "frame", "owner": OWNER, "id": run_id})
    assert base64.b64decode(frame) == PNG
    with pytest.raises(Rejected):
        dispatch(supervisor, {"version": 1, "operation": "frame", "owner": OWNER, "id": run_id, "extra": 1})
    with pytest.raises(Rejected):
        dispatch(supervisor, {"version": 1, "operation": "input", "owner": "e" * 64, "id": run_id,
                              "event": {"kind": "keydown", "key": "Enter"}})
    supervisor.cancel(OWNER, run_id)
