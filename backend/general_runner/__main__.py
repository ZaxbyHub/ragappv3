"""Operator-only Unix socket service. Run on Linux, outside Meridian."""

from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import struct
import threading
import time
from pathlib import Path

from .qemu import QemuDriver
from .supervisor import Rejected, StartBusy, StartRefused, Supervisor

MAX_REQUEST = 29 * 1024 * 1024
MAX_RESPONSE = 2 * 1024 * 1024


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def dispatch(supervisor, request):
    if not isinstance(request, dict) or type(request.get("version")) is not int or request["version"] != 1:
        raise Rejected()
    op = request.get("operation")
    fields = {
        "profiles": set(), "get": {"owner", "id"}, "list": {"owner", "project_id"},
        "cancel": {"owner", "id"}, "cancel_project": {"owner", "project_id"}, "cancel_all": set(),
        "forget_project": {"owner", "project_id"},
        "reserve": {"owner", "project_id", "grant_digest"},
        "reconcile": {"intents"},
        "frame": {"owner", "id"}, "input": {"owner", "id", "event"},
        "start": {"owner", "grant_digest", "id", "project_id", "revision_id", "manifest_digest",
                  "profile", "files", "chain_root", "repair_of", "attempt"},
    }
    if op not in fields or set(request) != fields[op] | {"version", "operation"}:
        raise Rejected()
    if op == "profiles":
        return supervisor.profiles()
    if op == "reserve":
        return supervisor.reserve(request["owner"], request["project_id"], request["grant_digest"])
    if op == "start":
        return supervisor.start(request)
    if op == "reconcile":
        return supervisor.reconcile(request["intents"])
    if op == "get":
        return supervisor.get(request.get("owner"), request.get("id"))
    if op == "list":
        return supervisor.list(request.get("owner"), request.get("project_id"))
    if op == "cancel":
        return supervisor.cancel(request.get("owner"), request.get("id"))
    if op == "frame":
        return supervisor.frame(request.get("owner"), request.get("id"))
    if op == "input":
        return supervisor.input(request.get("owner"), request.get("id"), request.get("event"))
    if op == "cancel_project":
        if request.get("owner") is None or request.get("project_id") is None:
            raise Rejected()
        return supervisor.fence(request.get("owner"), request.get("project_id"))
    if op == "cancel_all":
        return supervisor.fence()
    if op == "forget_project":
        return supervisor.forget_project(request["owner"], request["project_id"])
    raise Rejected()


def _handle(conn, supervisor, client_uid):
    try:
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != client_uid:
            return
        deadline = time.monotonic() + 3
        chunks, size = [], 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            conn.settimeout(remaining)
            chunk = conn.recv(min(65536, MAX_REQUEST + 1 - size))
            if not chunk:
                return
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_REQUEST:
                return
            if b"\n" in chunk:
                break
        raw = b"".join(chunks)
        if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
            return
        request = json.loads(raw, object_pairs_hook=_object, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        result = dispatch(supervisor, request)
        response = {"version": 1, "ok": True, "result": result}
    except StartRefused as exc:
        error = "busy" if isinstance(exc, StartBusy) else "not_admitted"
        response = {"version": 1, "ok": False, "error": error, "no_launch": True}
    except (ValueError, TypeError, UnicodeError, RecursionError, OSError, Rejected):
        response = {"version": 1, "ok": False}
    except Exception:
        response = {"version": 1, "ok": False}
    try:
        payload = json.dumps(response, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
        if len(payload) <= MAX_RESPONSE:
            conn.settimeout(1)
            conn.sendall(payload)
    except OSError:
        pass


def _protected_directory(path):
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
        raise RuntimeError("untrusted service directory")


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--client-uid", required=True, type=int)
    args = parser.parse_args()
    if args.client_uid < 0:
        raise RuntimeError("invalid client UID")
    os.umask(0o077)
    _protected_directory(args.state_dir)
    _protected_directory(args.socket.parent)
    database = args.state_dir / "runs.sqlite3"
    for path in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise RuntimeError("untrusted state file")
    lock_fd = os.open(args.state_dir / "supervisor.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    lock_info = os.fstat(lock_fd)
    if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.geteuid() or lock_info.st_mode & 0o077:
        raise RuntimeError("untrusted lock")
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    driver = QemuDriver.from_file(args.config)
    catalog = [{k: v for k, v in profile.items() if k != "qualified"}
               for profile in driver.profiles if profile.get("qualified") is True]
    supervisor = Supervisor(str(database), driver, catalog)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # Never unlink an existing socket: an operator must reconcile a stale instance.
    listener.bind(str(args.socket))
    os.chmod(args.socket, 0o600 if args.client_uid == os.geteuid() else 0o660)
    socket_info = os.lstat(args.socket)
    listener.listen(8)
    slots = threading.BoundedSemaphore(4)

    def handle(conn):
        try:
            with conn:
                _handle(conn, supervisor, args.client_uid)
        finally:
            slots.release()

    try:
        while True:
            conn, _ = listener.accept()
            if not slots.acquire(blocking=False):
                conn.close()
                continue
            threading.Thread(target=handle, args=(conn,), daemon=True).start()
    finally:
        listener.close()
        current = os.lstat(args.socket)
        if (current.st_dev, current.st_ino) == (socket_info.st_dev, socket_info.st_ino):
            args.socket.unlink()
        os.close(lock_fd)


if __name__ == "__main__":
    main()
