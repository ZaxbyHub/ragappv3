"""Read-only image component. Runs only in a disposable Linux/KVM guest."""

from __future__ import annotations

import base64
import json
import os
import re
import selectors
import stat
import subprocess
import time
from pathlib import Path, PurePosixPath

MIB = 1024 * 1024
PORT = "org.meridian.run.1"
PREVIEW_PROFILE = "browser-preview-v1"
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}")
INPUT = Path("/run/meridian-input")
ACTIONS = Path("/opt/meridian/fixtures")
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "SYSTEMD_COLORS": "0"}


def _require(valid: object) -> None:
    if not valid:
        raise ValueError("invalid guest request")


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


def _name(value: object) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("invalid fixture identifier")
    return value


def _decode(value: object, maximum: int) -> bytes:
    if not isinstance(value, str) or len(value) > 4 * ((maximum + 2) // 3):
        raise ValueError("invalid fixture data")
    raw = base64.b64decode(value, validate=True)
    _require(len(raw) <= maximum)
    return raw


def unpack(raw: bytes) -> tuple[str, dict[str, bytes], dict[str, bytes]]:
    _require(len(raw) <= 29 * MIB and raw.endswith(b"\n") and raw.count(b"\n") == 1)
    record = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    _require(isinstance(record, dict) and set(record) == {"version", "profile", "files", "cases"})
    _require(type(record["version"]) is int and record["version"] == 1)
    ident = _name(record["profile"])
    files, cases = {}, {}
    _require(isinstance(record["files"], list) and 1 <= len(record["files"]) <= 100)
    _require(isinstance(record["cases"], list))
    if ident == PREVIEW_PROFILE:
        _require(record["cases"] == [])
    else:
        _require(1 <= len(record["cases"]) <= 32)
    remaining = 20 * MIB
    for item in record["files"]:
        _require(isinstance(item, dict) and set(item) == {"path", "content_base64"})
        name = item["path"]
        _require(isinstance(name, str) and 0 < len(name) <= 512 and "\\" not in name and ":" not in name)
        path = PurePosixPath(name)
        _require(not path.is_absolute() and str(path) == name and path.parts and ".." not in path.parts)
        _require(all(32 <= ord(c) != 127 for c in name) and name not in files)
        _require(not any(k.startswith(name + "/") or name.startswith(k + "/") for k in files))
        files[name] = _decode(item["content_base64"], remaining)
        remaining -= len(files[name])
    for case in record["cases"]:
        _require(isinstance(case, dict) and set(case) == {"id", "stdin_base64"})
        label = _name(case["id"])
        _require(label not in cases)
        cases[label] = _decode(case["stdin_base64"], 8192)
    return ident, files, cases


def _install(files: dict[str, bytes]) -> None:
    # The VM is fresh. The project cannot supply symlinks, executable bits,
    # special files or archive metadata. All paths and bytes were validated.
    INPUT.mkdir(mode=0o755, exist_ok=False)
    for name, data in files.items():
        path = INPUT / name
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(data)
        path.chmod(0o444)


def _action(ident: str) -> Path:
    action = ACTIONS / _name(ident)
    _require(action.resolve(strict=True) == action and action.parent == ACTIONS)
    for path in (action, *action.parents):
        info = path.lstat()
        _require(info.st_uid == 0 and not info.st_mode & 0o022)
    _require(action.is_file() and os.access(action, os.X_OK))
    return action


def _argv(action: Path, unit: str) -> list[str]:
    # The only selectable executable is a root-owned, preinstalled fixture.
    # The unprivileged process sees the project read-only and gets a new
    # scratch mount for each test input. It has no device for the result port.
    properties = [
        "User=meridian-task", "Group=meridian-task", "WorkingDirectory=/run/meridian-input",
        "NoNewPrivileges=yes", "CapabilityBoundingSet=", "ProtectSystem=strict", "ProtectHome=yes",
        "PrivateDevices=yes", "DevicePolicy=closed", "PrivateNetwork=yes", "ProtectProc=invisible",
        "PrivateIPC=yes", "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes", "ProtectClock=yes",
        "RestrictRealtime=yes", "RestrictSUIDSGID=yes", "LockPersonality=yes", "UMask=0077",
        "ReadOnlyPaths=/run/meridian-input", "InaccessiblePaths=/run/systemd -/dev/shm -/run/dbus",
        "TemporaryFileSystem=/tmp:rw,nodev,nosuid,size=256M,nr_inodes=16384,mode=1777",
        "SystemCallArchitectures=native",
        "CPUQuota=200%", "MemoryMax=1300M", "MemorySwapMax=0",
        "LimitCORE=0", "LimitFSIZE=268435456", "LimitCPU=45", "KillMode=control-group",
        "RuntimeMaxSec=45", "TimeoutStopSec=1", "SendSIGKILL=yes", "OOMPolicy=kill",
    ]
    # Only the preinstalled browser uses sandbox namespaces and local IPC.
    if action == ACTIONS / PREVIEW_PROFILE:
        properties.extend([
            "RestrictNamespaces=user pid net mnt ipc", "RestrictAddressFamilies=AF_UNIX",
            "SystemCallFilter=~@module @debug @reboot @raw-io @swap", "TasksMax=160", "LimitNOFILE=1024",
        ])
    else:
        properties.extend([
            "RestrictNamespaces=yes", "SystemCallFilter=~@network-io @mount @module @debug @reboot @raw-io @swap",
            "TasksMax=64", "LimitNOFILE=128",
        ])
    return [
        "/usr/bin/systemd-run", "--quiet", "--no-ask-password", "--wait", "--pipe", "--collect",
        "--service-type=exec", "--unit=" + unit, *("--property=" + p for p in properties), "--", action.as_posix(),
    ]


def _read_exact(stream, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(min(65536, size - len(buf)))
        _require(chunk)
        buf.extend(chunk)
    return bytes(buf)


def _write_all(stream, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = stream.write(view[:65536])
        _require(written)
        view = view[written:]


def _relay(channel, reader, writer, deadline: float) -> None:
    remaining = 96 * MIB
    for _ in range(150):
        _require(time.monotonic() < deadline)
        header = _read_exact(reader, 4)
        size = int.from_bytes(header, "big")
        _require(0 < size <= min(MIB, remaining))
        remaining -= size
        image = _read_exact(reader, size)
        _require(image.startswith(b"\x89PNG\r\n\x1a\n"))
        _write_all(channel, header + image)
        command = bytearray()
        while not command.endswith(b"\n"):
            part = channel.read(4097 - len(command))
            _require(part)
            command.extend(part)
            _require(len(command) <= 4096)
        _require(command.count(b"\n") == 1)
        _write_all(writer, bytes(command))
        if command == b"null\n":
            return
    raise ValueError("preview frame budget exhausted")


def _preview(channel, action: Path) -> None:
    # PID 1 enforces a hard limit on the entire exchange, including a blocked
    # guest pipe. The external VM supervisor owns a separate hard deadline.
    process = subprocess.Popen(
        _argv(action, "meridian-browser.service"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=ENV, cwd="/", close_fds=True, shell=False, bufsize=0,
    )
    try:
        _require(process.stdout is not None and process.stdin is not None)
        _relay(channel, process.stdout, process.stdin, time.monotonic() + 44)
        _require(process.wait(timeout=3) == 0)
        _write_all(channel, bytes(4))
    finally:
        if process.poll() is None:
            process.kill()
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()
        process.wait(timeout=2)


def _observe(action: Path, index: int, data: bytes, left: int, deadline: float) -> tuple[int, bytes, int]:
    unit = f"meridian-vector-{index}.service"
    args = _argv(action, unit)
    process = subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=ENV,
        cwd="/", close_fds=True, shell=False, bufsize=0,
    )
    result = bytearray()
    try:
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise OSError("missing pipes")
        with selectors.DefaultSelector() as poll:
            for pipe in (process.stdin, process.stdout, process.stderr):
                os.set_blocking(pipe.fileno(), False)
            poll.register(process.stdout, selectors.EVENT_READ)
            poll.register(process.stderr, selectors.EVENT_READ)
            if data:
                poll.register(process.stdin, selectors.EVENT_WRITE)
            else:
                process.stdin.close()
            while poll.get_map():
                if time.monotonic() >= deadline:
                    raise TimeoutError("guest time limit")
                for key, mode in poll.select(0.1):
                    if mode == selectors.EVENT_WRITE:
                        data = data[os.write(key.fd, data):]
                        if not data:
                            poll.unregister(process.stdin)
                            process.stdin.close()
                        continue
                    part = os.read(key.fd, min(65536, left + 1))
                    if not part:
                        poll.unregister(key.fileobj)
                        continue
                    left -= len(part)
                    _require(left >= 0)
                    if key.fileobj is process.stdout:
                        result.extend(part)
        code = process.wait(timeout=max(0, deadline - time.monotonic()))
        group = Path("/sys/fs/cgroup/system.slice") / unit
        if group.exists():
            with (group / "cgroup.events").open("rb") as stream:
                _require(b"populated 0" in stream.read(1024).splitlines())
        return code, bytes(result), left
    finally:
        # Any abnormal return also triggers the unit's forced poweroff action.
        # The external supervisor independently enforces its own deadline.
        if process.poll() is None:
            process.kill()
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        process.wait(timeout=2)


def observe(raw: bytes, channel=None) -> bytes:
    deadline = time.monotonic() + 48
    ident, files, cases = unpack(raw)
    action = _action(ident)
    _install(files)
    if ident == PREVIEW_PROFILE:
        _require(channel is not None and "index.html" in files)
        _preview(channel, action)
        return b""
    left = MIB
    rows = []
    for index, (case, data) in enumerate(cases.items()):
        _require(time.monotonic() < deadline)
        code, content, left = _observe(action, index, data, left, deadline)
        rows.append({"id": case, "exit_code": code, "stdout_base64": base64.b64encode(content).decode("ascii")})
    return json.dumps({"version": 1, "observations": rows}, separators=(",", ":")).encode("ascii") + b"\n"


def main() -> None:
    # Only PID 1 in the sealed image launches this unit. No control descriptor
    # passes into systemd-run or the program under test.
    _require(os.geteuid() == 0 and os.getppid() == 1)
    _require(Path("/sys/fs/cgroup/cgroup.controllers").is_file())
    os.umask(0o022)
    port = Path("/dev/vport0p1")
    with Path("/sys/class/virtio-ports/vport0p1/name").open("rb") as stream:
        _require(stream.read(128).strip() == PORT.encode("ascii"))
    info = port.lstat()
    _require(stat.S_ISCHR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o007)
    with port.open("r+b", buffering=0) as channel:
        _require(channel.write(b"READY\n") == 6)
        raw = bytearray()
        while not raw.endswith(b"\n"):
            part = channel.read(min(65536, 29 * MIB + 1 - len(raw)))
            _require(part)
            raw.extend(part)
            _require(len(raw) <= 29 * MIB)
        _write_all(channel, observe(bytes(raw), channel))


if __name__ == "__main__":
    main()
