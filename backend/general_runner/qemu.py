"""Optional fixed Linux/KVM profile. No host shell, project mounts or guest network.

The catalog and the two boot artifacts are installed by an operator, outside
the app. Nothing supplied by a caller becomes a host argument or path.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import selectors
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .driver import DriverResult, InputFile
from .preview import PROFILE as PREVIEW_PROFILE
from .preview import Preview

QEMU = Path("/usr/bin/qemu-system-x86_64")
BOOT = Path("/var/lib/meridian-guest-images")
SERVICE = "meridian-general-runner.service"
_LIMIT = 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}")
_FAILED = DriverResult(None, ())


def _checked(path: Path, maximum: int) -> os.stat_result:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("an absolute operator-owned path is required")
    for directory in path.parents:
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("untrusted operator directory")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or not 0 < info.st_size <= maximum):
        raise ValueError("untrusted operator file")
    return info


def _read(path: Path, limit: int = 4096) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("operator record too long")
    return raw


def _object(pairs: list[tuple[str, Any]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate record field")
        obj[key] = value
    return obj


def _fields(value: Any, keys: str) -> None:
    if not isinstance(value, dict) or set(value) != set(keys.split()):
        raise ValueError("invalid record shape")


def _hex(value: Any) -> str:
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise ValueError("invalid artifact digest")
    return value


@dataclass(frozen=True)
class Case:
    name: str
    stdin: str
    expected: str


@dataclass(frozen=True)
class Fixture:
    profile: dict
    cases: tuple[Case, ...]


@dataclass(frozen=True)
class BootArtifact:
    path: Path
    identity: tuple[int, ...]

    @staticmethod
    def _identity(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns

    @classmethod
    def verify(cls, path: Path, expected: str) -> BootArtifact:
        before = cls._identity(_checked(path, 1024**3))
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        artifact = cls(path, before)
        if digest != _hex(expected) or not artifact.current():
            raise ValueError("unverified runtime image")
        return artifact

    def current(self) -> bool:
        return self.identity == self._identity(_checked(self.path, 1024**3))


def _fixture(data: Any, image: str) -> Fixture:
    _fields(data, "id label dependencies qualified cases")
    ident = data["id"]
    if (data["qualified"] is not True or not isinstance(ident, str) or not _NAME.fullmatch(ident)
            or any(not isinstance(data[k], str) or not 0 < len(data[k]) <= 200 for k in ("label", "dependencies"))
            or not isinstance(data["cases"], list)
            or (data["cases"] != [] if ident == PREVIEW_PROFILE else not 1 <= len(data["cases"]) <= 32)):
        raise ValueError("invalid qualification")
    vectors: dict[str, Case] = {}
    for item in data["cases"]:
        _fields(item, "id stdin_base64 stdout_sha256")
        case, encoded = item["id"], item["stdin_base64"]
        if (not isinstance(case, str) or not _NAME.fullmatch(case) or case in vectors
                or not isinstance(encoded, str) or len(encoded) > 10924
                or len(base64.b64decode(encoded, validate=True)) > 8192):
            raise ValueError("invalid fixture")
        vectors[case] = Case(case, encoded, _hex(item["stdout_sha256"]))
    receipt = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return Fixture({
        "id": ident, "label": data["label"], "platform": "Linux x86_64 / KVM",
        "dependencies": data["dependencies"], "image": "sha256:" + image,
        "fixture": "sha256:" + receipt, "required_checks": list(vectors) or ["manual-preview"],
    }, tuple(vectors.values()))


def _message(files: tuple[InputFile, ...], action: Fixture) -> bytes:
    payload = {
        "version": 1,
        "profile": action.profile["id"],
        "files": [{"path": f.path, "content_base64": base64.b64encode(f.content).decode("ascii")} for f in files],
        "cases": [{"id": c.name, "stdin_base64": c.stdin} for c in action.cases],
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("ascii") + b"\n"
    if len(raw) > 29 * _LIMIT:
        raise ValueError("guest input too large")
    return raw


def _assess(raw: bytes, fixture: Fixture) -> DriverResult:
    """Compare observable CLI behavior to the external oracle, never to a reported verdict."""
    if len(raw) > 2 * _LIMIT or raw.count(b"\n") != 1 or not raw.endswith(b"\n"):
        raise ValueError("incomplete observation")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    _fields(data, "version observations")
    if type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("unknown observation version")
    rows = data["observations"]
    if not isinstance(rows, list) or len(rows) != len(fixture.cases):
        raise ValueError("incomplete observation")
    left = _LIMIT
    checks = []
    code = 0
    for row, case in zip(rows, fixture.cases, strict=True):
        _fields(row, "id exit_code stdout_base64")
        status, value = row["exit_code"], row["stdout_base64"]
        if (row["id"] != case.name or type(status) is not int or not -255 <= status <= 255
                or not isinstance(value, str)):
            raise ValueError("invalid observation")
        output = base64.b64decode(value, validate=True)
        left -= len(output)
        if left < 0:
            raise ValueError("output limit exceeded")
        ok = status == 0 and hashlib.sha256(output).hexdigest() == case.expected
        checks.append((case.name, "passed" if ok else "failed"))
        code = code or status
    return DriverResult(code, tuple(checks))


def _service_group() -> Path:
    if os.geteuid() == 0 or os.uname().machine != "x86_64":
        raise ValueError("requires the dedicated unprivileged Linux worker")
    value = _read(Path("/proc/self/cgroup")).decode().strip()
    if value != "0::/system.slice/" + SERVICE:
        raise ValueError("requires a dedicated systemd cgroup")
    group = Path("/sys/fs/cgroup/system.slice") / SERVICE
    cpu, period = _read(group / "cpu.max").split()
    if not (0 < int(cpu) <= 2 * int(period)
            and 0 < int(_read(group / "memory.max")) <= 3 * 1024**3
            and int(_read(group / "memory.swap.max")) == 0
            and 0 < int(_read(group / "pids.max")) <= 96):
        raise ValueError("worker cgroup exceeds the deployment policy")
    return group


def _empty() -> bool:
    """No daemonization or delegate tree. Only this service may remain in the unit."""
    try:
        group = _service_group()
        procs = {int(p) for p in _read(group / "cgroup.procs").splitlines()}
        return procs == {os.getpid()} and not any(p.is_dir() for p in group.iterdir())
    except (ValueError, OSError):
        return False


def _argv() -> list[str]:
    # These arguments always describe the Linux runner, including when its
    # command is inspected from a different operating system.
    return [
        QEMU.as_posix(), "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "2048",
        "-no-user-config", "-nodefaults", "-no-reboot", "-display", "none", "-monitor", "none",
        "-serial", "none", "-parallel", "none", "-nic", "none",
        "-sandbox", "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
        "-device", "virtio-serial-pci",
        "-chardev", "stdio,id=wire,signal=off,mux=off",
        "-device", "virtserialport,chardev=wire,name=org.meridian.run.1",
        "-kernel", (BOOT / "vmlinuz").as_posix(), "-initrd", (BOOT / "initramfs").as_posix(),
        "-append", "rdinit=/init quiet panic=1",
    ]


def _exchange(process: subprocess.Popen, payload: bytes, cancelled: threading.Event, deadline: float) -> bytes:
    """One ready marker, a bounded request, and one observation before guest poweroff."""
    assert process.stdin is not None and process.stdout is not None
    output = bytearray()
    sent = 0
    ready = False
    marker = b"READY\n"
    with selectors.DefaultSelector() as selector:
        os.set_blocking(process.stdout.fileno(), False)
        os.set_blocking(process.stdin.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ)
        while not cancelled.is_set() and time.monotonic() < deadline:
            for event, mode in selector.select(timeout=0.1):
                if mode == selectors.EVENT_WRITE:
                    sent += os.write(event.fd, payload[sent:sent + 65536])
                    if sent == len(payload):
                        selector.unregister(process.stdin)
                    continue
                block = os.read(event.fd, 65536)
                if not block:
                    if (sent != len(payload) or cancelled.is_set()
                            or process.wait(timeout=max(0, min(1, deadline - time.monotonic()))) != 0):
                        raise ValueError("guest did not complete")
                    return bytes(output)
                output.extend(block)
                if not ready:
                    if not marker.startswith(output):
                        raise ValueError("invalid guest preamble")
                    if output == marker:
                        ready = True
                        output.clear()
                        selector.register(process.stdin, selectors.EVENT_WRITE)
                elif sent < len(payload) or len(output) > 2 * _LIMIT:
                    raise ValueError("unexpected guest output")
    raise TimeoutError("guest interrupted")


class QemuDriver:
    """The only host child is the VM. All project bytes and scratch die with that VM."""

    def __init__(self, artifacts: tuple[BootArtifact, ...], fixtures: list[Fixture]):
        self._artifacts = artifacts
        self._catalog = {f.profile["id"]: f for f in fixtures}
        if len(self._catalog) != len(fixtures):
            raise ValueError("duplicate profile")
        self._lock = threading.Lock()
        self._preview: Preview | None = None
        self._active: tuple[str, subprocess.Popen, threading.Event] | None = None

    @classmethod
    def from_file(cls, path: Path) -> QemuDriver:
        _checked(path, 512 * 1024)
        cfg = json.loads(_read(path, 512 * 1024), object_pairs_hook=_object)
        _fields(cfg, "version runtime_sha256 kernel_sha256 initramfs_sha256 profiles")
        if (type(cfg["version"]) is not int or cfg["version"] != 1
                or not isinstance(cfg["profiles"], list) or len(cfg["profiles"]) > 32):
            raise ValueError("invalid worker configuration")
        if not cfg["profiles"]:
            return cls((), [])
        runtime, kernel, init = (_hex(cfg[k]) for k in ("runtime_sha256", "kernel_sha256", "initramfs_sha256"))
        image = hashlib.sha256((runtime + kernel + init).encode("ascii")).hexdigest()
        artifacts = (
            BootArtifact.verify(QEMU, runtime),
            BootArtifact.verify(BOOT / "vmlinuz", kernel),
            BootArtifact.verify(BOOT / "initramfs", init),
        )
        if not _empty() or not os.access("/dev/kvm", os.R_OK | os.W_OK):
            raise ValueError("unavailable or unreconciled worker")
        return cls(artifacts, [_fixture(item, image) for item in cfg["profiles"]])

    @property
    def profiles(self) -> list[dict]:
        return [{**action.profile, "qualified": True} for action in self._catalog.values()]

    def _start(
        self, run_id: str, cancelled: threading.Event, deadline: float, preview: Preview | None = None,
    ) -> subprocess.Popen | None:
        with self._lock:
            if (self._active is not None or not _empty() or len(self._artifacts) != 3
                    or not all(asset.current() for asset in self._artifacts)
                    or cancelled.is_set() or time.monotonic() >= deadline):
                return None
            process = subprocess.Popen(
                _argv(), shell=False, close_fds=True, cwd="/", env={"LANG": "C"},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, start_new_session=True,
            )
            self._active = (run_id, process, cancelled)
            self._preview = preview
            return process

    def is_preview(self, profile: dict) -> bool:
        return profile.get("id") == PREVIEW_PROFILE

    def _session(self, run_id: str) -> Preview:
        with self._lock:
            if self._preview is None or self._preview.run_id != run_id:
                raise ValueError("no active preview")
            return self._preview

    def frame(self, run_id: str) -> bytes:
        return self._session(run_id).frame()

    def input(self, run_id: str, event: dict) -> None:
        self._session(run_id).input(event)

    def run_preview(
        self, run_id: str, files: tuple[InputFile, ...], profile: dict, cancelled: threading.Event,
        ready: Callable[[], None],
    ) -> bool:
        deadline = time.monotonic() + 60
        action = self._catalog.get(PREVIEW_PROFILE)
        if (action is None or action.profile != profile or cancelled.is_set()
                or not any(file.path == "index.html" for file in files)):
            return False
        payload = _message(files, action)
        session = Preview(run_id, cancelled)
        process = self._start(run_id, cancelled, deadline, session)
        if process is None:
            return False
        try:
            if process.stdout is None or process.stdin is None:
                return False
            return session.exchange(process.stdout, process.stdin, payload, deadline, ready)
        except (OSError, ValueError):
            return False
        finally:
            self._reap(run_id)

    def run(self, run_id: str, files: tuple[InputFile, ...], profile: dict, cancelled: threading.Event) -> DriverResult:
        deadline = time.monotonic() + 60
        action = self._catalog.get(profile["id"])
        if action is None or action.profile != profile or self.is_preview(profile) or cancelled.is_set():
            return _FAILED
        payload = _message(files, action)
        process = self._start(run_id, cancelled, deadline)
        if process is None:
            return _FAILED
        try:
            raw = _exchange(process, payload, cancelled, deadline)
            if cancelled.is_set() or time.monotonic() >= deadline:
                return _FAILED
            return _assess(raw, action)
        except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
            return _FAILED
        finally:
            self._reap(run_id)

    def _reap(self, run_id: str, *, cancel: bool = False) -> bool:
        with self._lock:
            if self._active is None:
                return _empty()
            current_id, process, event = self._active
            if current_id != run_id:
                return False
            self._preview = None
            if cancel:
                event.set()
            try:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=2)
                for stream in (process.stdin, process.stdout):
                    if stream is not None:
                        stream.close()
                if not _empty():
                    return False
            except (OSError, subprocess.TimeoutExpired):
                return False
            self._active = None
            return True

    def cleanup(self, run_id: str) -> bool:
        return self._reap(run_id, cancel=True)
