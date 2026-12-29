"""Contract between the trusted observation harness and the offline driver.

No process, guest, project command, hardware or network access is required.
"""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from general_runner import qemu
from general_runner.driver import InputFile


def _agent():
    path = Path(__file__).resolve().parents[2] / "deployment/general-runner/guest/agent.py"
    spec = importlib.util.spec_from_file_location("offline_guest_observer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _action():
    return qemu._fixture({
        "id": "filter", "qualified": True, "dependencies": "test image", "label": "Text filter",
        "cases": [
            {"id": "one", "stdin_base64": "eA==", "stdout_sha256": hashlib.sha256(b"X").hexdigest()},
            {"id": "empty", "stdin_base64": "", "stdout_sha256": hashlib.sha256(b"").hexdigest()},
        ],
    }, "0" * 64)


def _raw():
    return qemu._message((InputFile("assets/notes.txt", b"\xef\xbb\xbf1\r\n2\x00"),), _action())


def test_observer_preserves_case_order_and_reports_only_measured_results(monkeypatch):
    guest = _agent()
    seen = []
    files = {}
    monkeypatch.setattr(guest, "_action", lambda name: name)
    monkeypatch.setattr(guest, "_install", files.update)

    def observe(action, index, data, left, deadline):
        seen.append((action, index, data, left))
        return 0, data.upper(), left - len(data)

    monkeypatch.setattr(guest, "_observe", observe)
    raw = guest.observe(_raw())
    assert seen == [("filter", 0, b"x", guest.MIB), ("filter", 1, b"", guest.MIB - 1)]
    assert files == {"assets/notes.txt": b"\xef\xbb\xbf1\r\n2\x00"}
    assert b"passed" not in raw
    assert qemu._assess(raw, _action()).checks == (("one", "passed"), ("empty", "passed"))


@pytest.mark.parametrize("name", ["../file", "/file", "a//file", "a/.", "C:/data", "bad\x00", "\\server", ""])
def test_observer_refuses_nonportable_and_noncanonical_inputs(name):
    guest = _agent()
    obj = json.loads(_raw())
    obj["files"][0]["path"] = name
    with pytest.raises(ValueError):
        guest.unpack(json.dumps(obj).encode() + b"\n")


def test_observer_requires_complete_inputs_and_an_operator_action():
    guest = _agent()
    data = json.loads(_raw())
    for payload in [
        {**data, "profile": "../unknown"}, {**data, "cases": []}, {**data, "files": []},
        {**data, "files": data["files"] * 2}, {**data, "cases": data["cases"] * 2},
        {**data, "cases": [{"id": "bad", "stdin_base64": "?"}]},
        {**data, "command": "inert example"},
    ]:
        with pytest.raises(ValueError):
            guest.unpack(json.dumps(payload).encode() + b"\n")
    with pytest.raises(ValueError):
        guest.unpack(_raw().rstrip())
    args = guest._argv(Path("/opt/meridian/fixtures/filter"), "meridian-vector-0.service")
    assert args[-2:] == ["--", "/opt/meridian/fixtures/filter"]
    for prop in ("NoNewPrivileges=yes", "PrivateDevices=yes", "PrivateNetwork=yes", "TasksMax=64",
                 "KillMode=control-group", "ProtectSystem=strict", "User=meridian-task"):
        assert "--property=" + prop in args
