"""The operator driver can validate observations without booting a VM in CI."""

import base64
import hashlib
import json
import threading
from types import SimpleNamespace

import pytest

from general_chat import run_client
from general_runner import qemu
from general_runner.driver import InputFile


def _fixture():
    return qemu._fixture({
        "id": "ascii-filter", "qualified": True, "label": "CLI case conversion",
        "dependencies": "Offline runtime 1",
        "cases": [{"id": "mixed", "stdin_base64": "QWIK", "stdout_sha256": hashlib.sha256(b"AB\n").hexdigest()}],
    }, "0" * 64)


def _observation(data=b"AB\n", **extra):
    item = {"id": "mixed", "exit_code": 0, "stdout_base64": base64.b64encode(data).decode(), **extra}
    return json.dumps({"version": 1, "observations": [item]}).encode() + b"\n"


def test_only_external_input_vectors_and_selected_bytes_reach_the_guest():
    action = _fixture()
    raw = qemu._message((InputFile("src/\u03bb.data", b"\0\r\n"),), action)
    assert json.loads(raw) == {
        "version": 1, "profile": "ascii-filter",
        "files": [{"path": "src/\u03bb.data", "content_base64": "AA0K"}],
        "cases": [{"id": "mixed", "stdin_base64": "QWIK"}],
    }
    assert action.cases[0].expected.encode() not in raw
    assert qemu._assess(_observation(), action).checks == (("mixed", "passed"),)
    assert qemu._assess(_observation(b"AB\r\n"), action).checks == (("mixed", "failed"),)
    assert qemu._assess(_observation(b"passed"), action).checks == (("mixed", "failed"),)
    assert qemu._assess(_observation(exit_code=1), action).checks == (("mixed", "failed"),)


@pytest.mark.parametrize("raw", [
    b'{"version":1,"observations":[]}\n', _observation(id="substitute"),
    _observation(exit_code=True), _observation(outcome="passed"), _observation().rstrip(),
    _observation() + _observation(), _observation(stdout_base64="malformed"),
    _observation().replace(b'"version": 1', b'"version": 1, "version": 1'),
    _observation(b"x" * (1024 * 1024 + 1)),
], ids=["empty", "id", "boolean", "forged", "truncated", "multiple", "base64", "duplicate", "oversize"])
def test_never_accept_incomplete_or_self_reported_success(raw):
    with pytest.raises(ValueError):
        qemu._assess(raw, _fixture())


def test_host_command_has_no_dynamic_paths_or_network_and_no_inherited_handles():
    argv = qemu._argv()
    assert argv[0] == "/usr/bin/qemu-system-x86_64"
    assert argv[argv.index("-kernel") + 1] == "/var/lib/meridian-guest-images/vmlinuz"
    assert argv[argv.index("-initrd") + 1] == "/var/lib/meridian-guest-images/initramfs"
    assert "-nodefaults" in argv and "-no-user-config" in argv and "-no-reboot" in argv
    assert argv[argv.index("-nic") + 1] == "none"
    assert "spawn=deny" in argv[argv.index("-sandbox") + 1]
    assert all(arg not in argv for arg in ("-drive", "-fsdev", "-virtfs", "-netdev", "-incoming"))


def test_cancel_and_unreconciled_worker_prevent_admission(monkeypatch):
    def unexpectedly_called(*args, **kwargs):
        pytest.fail("invalid profile started a process")

    monkeypatch.setattr(qemu.subprocess, "Popen", unexpectedly_called)
    action = _fixture()
    driver = qemu.QemuDriver((), [action])
    event = threading.Event()
    event.set()
    files = (InputFile("a", b"data"),)
    assert driver.run("a" * 32, files, action.profile, event).exit_code is None
    event.clear()
    monkeypatch.setattr(qemu, "_empty", lambda: False)
    assert driver.run("a" * 32, files, action.profile, event).exit_code is None
    assert driver.cleanup("a" * 32) is False
    monkeypatch.setattr(qemu, "_empty", lambda: True)
    assert driver.cleanup("a" * 32) is True
    assert driver.run("a" * 32, files, {**action.profile, "label": "changed"}, event).checks == ()


def test_service_drains_its_owned_process_and_quarantines_uncertain_cleanup(monkeypatch):
    driver = qemu.QemuDriver((), [])
    cancelled = threading.Event()
    actions = []
    process = SimpleNamespace(
        poll=lambda: None,
        kill=lambda: actions.append("kill"),
        wait=lambda timeout: actions.append(("wait", timeout)),
        stdin=SimpleNamespace(close=lambda: actions.append("closed input")),
        stdout=SimpleNamespace(close=lambda: actions.append("closed output")),
    )
    driver._active = ("a", process, cancelled)
    monkeypatch.setattr(qemu, "_empty", lambda: False)
    assert not driver.cleanup("b") and not actions and not cancelled.is_set()
    assert not driver.cleanup("a") and cancelled.is_set()
    assert actions == ["kill", ("wait", 2), "closed input", "closed output"]
    assert driver._active is not None


def test_separate_service_identity_requires_operator_owned_binding(monkeypatch):
    peer = SimpleNamespace(st_uid=740, st_gid=741, st_mode=0o140660)
    trust = SimpleNamespace(st_mode=0o100644, st_uid=0, st_size=22)
    parent = SimpleNamespace(st_mode=0o040750, st_uid=740)
    from io import BytesIO

    monkeypatch.setattr(run_client, "PEER_FILE", SimpleNamespace(
        lstat=lambda: trust, open=lambda mode: BytesIO(b'{"uid":740,"gid":741}'),
    ))
    fake_os = SimpleNamespace(lstat=lambda path: parent)
    monkeypatch.setattr(run_client, "os", fake_os)
    assert run_client._trusted_socket(peer)
    trust.st_uid = 740
    assert not run_client._trusted_socket(peer)
    trust.st_uid = 0
    peer.st_gid = 742
    assert not run_client._trusted_socket(peer)
    peer.st_gid = 741
    parent.st_mode = 0o040770
    assert not run_client._trusted_socket(peer)
