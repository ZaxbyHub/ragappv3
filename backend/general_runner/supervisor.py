"""Durable owner-scoped admission and fail-closed run lifecycle."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import PurePosixPath

from .driver import Driver, DriverResult, InputFile

ID = re.compile(r"[0-9a-f]{32}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")
PROFILE_KEYS = ("id", "label", "platform", "image", "fixture", "dependencies", "required_checks")
ACTIVE = ("queued", "running", "preview", "quarantined")
MAX_PENDING_STARTS = 100
MAX_OWNER_PENDING_STARTS = 16
START_PERMIT_SECONDS = 60
PNG = b"\x89PNG\r\n\x1a\n"
KEYS = {"ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Enter", "Escape", " "}


class Rejected(Exception):
    """Request was invalid or the worker is not safe to use."""


class StartRefused(Rejected):
    """A start was refused before a supervisor job for this ID was created."""


class StartBusy(StartRefused):
    """Another run holds the execution slot."""


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _intent_binding(run_id, owner, project, grant):
    value = json.dumps([run_id, owner, project, grant], separators=(",", ":"))
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _profile(value):
    if not isinstance(value, dict) or set(value) != set(PROFILE_KEYS):
        raise Rejected()
    if not _matches(NAME, value["id"]):
        raise Rejected()
    if any(not isinstance(value[k], str) or not 0 < len(value[k]) <= 200 for k in PROFILE_KEYS[1:6]):
        raise Rejected()
    checks = value["required_checks"]
    if (not isinstance(checks, list) or not 0 < len(checks) <= 500
            or any(not _matches(NAME, c) for c in checks) or len(set(checks)) != len(checks)):
        raise Rejected()
    return json.loads(json.dumps(value))


def _files(value):
    if not isinstance(value, list) or not 0 < len(value) <= 100:
        raise Rejected()
    result, paths, total = [], set(), 0
    for item in value:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256", "content_base64"}:
            raise Rejected()
        path = item["path"]
        if (not isinstance(path, str) or not 0 < len(path) <= 512 or "\\" in path
                or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or path.startswith("/") or ":" in path or any(p in ("", ".", "..") for p in path.split("/"))
                or str(PurePosixPath(path)) != path or path in paths):
            raise Rejected()
        if type(item["size"]) is not int or not 0 <= item["size"] <= 20 * 1024 * 1024:
            raise Rejected()
        if not _matches(DIGEST, item["sha256"]) or not isinstance(item["content_base64"], str):
            raise Rejected()
        try:
            data = base64.b64decode(item["content_base64"], validate=True)
        except (ValueError, TypeError):
            raise Rejected() from None
        total += len(data)
        if total > 20 * 1024 * 1024 or len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise Rejected()
        if any(path.startswith(old + "/") or old.startswith(path + "/") for old in paths):
            raise Rejected()
        paths.add(path)
        result.append(InputFile(path, data))
    return tuple(sorted(result, key=lambda x: x.path))


class Supervisor:
    """One process owns the database and at most one guest at a time."""

    def __init__(self, database: str, driver: Driver, catalog=()):
        self.driver = driver
        self.catalog = {}
        for profile in catalog:
            item = _profile(profile)
            if item["id"] in self.catalog:
                raise ValueError("duplicate profile")
            self.catalog[item["id"]] = item
        if len(self.catalog) > 32:
            raise ValueError("too many profiles")
        self.lock = threading.RLock()
        self.events = {}
        self.threads = {}
        self.db = sqlite3.connect(database, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                project TEXT NOT NULL, grant_digest TEXT NOT NULL, fingerprint TEXT NOT NULL,
                receipt TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS fences (owner TEXT NOT NULL, project TEXT NOT NULL,
                PRIMARY KEY(owner, project));
            CREATE TABLE IF NOT EXISTS start_permits (id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                project TEXT NOT NULL, binding TEXT NOT NULL, expires_at INTEGER NOT NULL);
            DELETE FROM start_permits;
            CREATE TABLE IF NOT EXISTS control (id INTEGER PRIMARY KEY CHECK(id=1), stopped INTEGER NOT NULL);
            INSERT OR IGNORE INTO control VALUES (1, 0);
        """)
        self._recover()
        # A new service generation may accept work only after crash recovery.
        if not any(record["state"] in ACTIVE for _, record in self._all()):
            self.db.execute("UPDATE control SET stopped=0 WHERE id=1")

    def _all(self):
        rows = self.db.execute("SELECT owner, receipt FROM runs LIMIT 1001").fetchall()
        if len(rows) > 1000:
            raise RuntimeError("run history exceeds storage limit")
        return [(owner, json.loads(receipt)) for owner, receipt in rows]

    def _save(self, receipt):
        self.db.execute("UPDATE runs SET receipt=? WHERE id=?", (json.dumps(receipt, separators=(",", ":")), receipt["id"]))

    def _cleanup(self, run_id):
        try:
            return self.driver.cleanup(run_id) is True
        except Exception:
            return False

    def _recover(self):
        for _, record in self._all():
            if record["state"] in ACTIVE:
                self._recover_job(record)

    def _recover_job(self, record):
        clean = self._cleanup(record["id"])
        record.update(state="cancelled" if clean else "quarantined", cleanup_verified=clean,
                      finished_at=max(int(time.time()), record["created_at"]), duration_ms=0,
                      checks=[], exit_code=None)
        self._save(record)

    def profiles(self):
        return [{**p, "qualified": True} for p in self.catalog.values()]

    def reserve(self, owner, project_id, grant_digest):
        """Only the supervisor can issue a fresh one-use ID. No guest starts here."""
        if (not _matches(DIGEST, owner) or not _matches(ID, project_id)
                or not _matches(DIGEST, grant_digest)):
            raise Rejected()
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                now = int(time.time())
                self.db.execute("DELETE FROM start_permits WHERE expires_at <= ?", (now,))
                total, owned = self.db.execute(
                    "SELECT count(*), count(CASE WHEN owner=? THEN 1 END) FROM start_permits", (owner,)
                ).fetchone()
                if (total >= MAX_PENDING_STARTS or owned >= MAX_OWNER_PENDING_STARTS
                        or self.db.execute("SELECT stopped FROM control WHERE id=1").fetchone()[0]
                        or self.db.execute("SELECT 1 FROM fences WHERE owner=? AND project=?",
                                           (owner, project_id)).fetchone()):
                    raise Rejected()
                run_id = uuid.uuid4().hex
                if self.db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
                    raise Rejected()
                binding = _intent_binding(run_id, owner, project_id, grant_digest)
                self.db.execute("INSERT INTO start_permits VALUES (?,?,?,?,?)",
                                (run_id, owner, project_id, binding, now + START_PERMIT_SECONDS))
                self.db.execute("COMMIT")
                return run_id
            except Exception:
                self.db.execute("ROLLBACK")
                raise

    def start(self, request):
        for field, pattern in (("owner", DIGEST), ("grant_digest", DIGEST), ("id", ID),
                               ("project_id", ID)):
            if not _matches(pattern, request.get(field)):
                raise Rejected()
        fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        binding = _intent_binding(request["id"], request["owner"], request["project_id"], request["grant_digest"])
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                existing = self.db.execute("SELECT owner, fingerprint, receipt FROM runs WHERE id=?", (request["id"],)).fetchone()
                if existing:
                    if existing[0] != request["owner"] or existing[1] != fingerprint:
                        raise Rejected()
                    self.db.execute("COMMIT")
                    return json.loads(existing[2])
                permit = self.db.execute("SELECT binding, expires_at FROM start_permits WHERE id=?",
                                         (request["id"],)).fetchone()
                if permit is None:
                    raise StartRefused()
                if permit[0] != binding:
                    raise Rejected()
                # Commit consumption with either the job or an explicit refusal.
                # Never reissue an ID supplied by the controller.
                self.db.execute("DELETE FROM start_permits WHERE id=?", (request["id"],))
                if (permit[1] <= int(time.time()) or self.db.execute(
                    "SELECT 1 FROM fences WHERE owner=? AND project=?", (request["owner"], request["project_id"])
                ).fetchone()):
                    raise StartRefused()
                try:
                    for field, pattern in (("revision_id", ID), ("manifest_digest", DIGEST), ("chain_root", ID)):
                        if not _matches(pattern, request.get(field)):
                            raise Rejected()
                    profile = _profile(request.get("profile"))
                    files = _files(request.get("files"))
                    attempt, previous = request.get("attempt"), request.get("repair_of")
                    if type(attempt) is not int or attempt not in (0, 1, 2):
                        raise Rejected()
                    if (attempt == 0 and (previous is not None or request["chain_root"] != request["id"])) or (
                            attempt > 0 and not _matches(ID, previous)):
                        raise Rejected()
                except Rejected as exc:
                    raise StartRefused() from exc
                if (self.db.execute("SELECT stopped FROM control WHERE id=1").fetchone()[0]
                        or self.catalog.get(profile["id"]) != profile):
                    raise StartRefused()
                all_runs = self._all()
                if any(r["state"] in ACTIVE for _, r in all_runs):
                    raise StartBusy()
                if len(all_runs) >= 1000 or sum(o == request["owner"] for o, _ in all_runs) >= 100:
                    raise StartRefused()
                paths = [f.path for f in files]
                if attempt:
                    chain = [r for o, r in all_runs if o == request["owner"] and r["chain_root"] == request["chain_root"]]
                    parent = next((r for r in chain if r["id"] == previous), None)
                    if (not parent or parent["project_id"] != request["project_id"] or parent["state"] != "failed"
                            or parent["attempt"] != attempt - 1 or max(r["attempt"] for r in chain) != parent["attempt"]
                            or any(r["attempt"] == attempt for r in chain) or parent["profile"] != profile
                            or parent["paths"] != paths or parent["manifest_digest"] == request["manifest_digest"]):
                        raise StartRefused()
                    failure = sorted((c["id"], c["outcome"]) for c in parent["checks"] if c["outcome"] != "passed")
                    if any(sorted((c["id"], c["outcome"]) for c in r["checks"] if c["outcome"] != "passed") == failure for r in chain if r["id"] != previous):
                        raise StartRefused()
                record = {k: request[k] for k in ("id", "project_id", "revision_id", "manifest_digest", "chain_root", "repair_of", "attempt")}
                record.update(paths=paths, profile=profile, state="queued", checks=[], exit_code=None,
                              cleanup_verified=False, created_at=int(time.time()), finished_at=None, duration_ms=None)
                self.db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", (request["id"], request["owner"], request["project_id"], request["grant_digest"], fingerprint, json.dumps(record)))
                self.db.execute("COMMIT")
            except StartRefused:
                try:
                    self.db.execute("COMMIT")
                except Exception:
                    self.db.execute("ROLLBACK")
                    raise
                raise
            except Exception:
                self.db.execute("ROLLBACK")
                raise
            event = threading.Event()
            thread = threading.Thread(target=self._run, args=(record["id"], files, profile, event), daemon=True)
            self.events[record["id"]] = event
            self.threads[record["id"]] = thread
            try:
                thread.start()
            except RuntimeError as exc:
                # The queued row has already committed. No guest can run before
                # the worker acquires this lock. Recover it as an admitted job.
                event.set()
                if thread.ident is None:
                    self.threads.pop(record["id"], None)
                    self.events.pop(record["id"], None)
                    self._recover_job(record)
                raise Rejected() from exc
            return record

    def reconcile(self, intents):
        """Resolve admissions while preventing an absent ID from starting later."""
        if not isinstance(intents, list) or not 1 <= len(intents) <= 100:
            raise Rejected()
        seen = set()
        for item in intents:
            if (not isinstance(item, dict) or set(item) != {"id", "owner", "project_id", "grant_digest"}
                    or not _matches(ID, item["id"]) or not _matches(DIGEST, item["owner"])
                    or not _matches(ID, item["project_id"]) or not _matches(DIGEST, item["grant_digest"])
                    or item["id"] in seen):
                raise Rejected()
            seen.add(item["id"])
        results = []
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for item in intents:
                    identity = (item["owner"], item["project_id"], item["grant_digest"])
                    row = self.db.execute("SELECT owner, project, grant_digest, receipt FROM runs WHERE id=?", (item["id"],)).fetchone()
                    if row:
                        status = "unresolved"
                        if row[:3] == identity:
                            record = json.loads(row[3])
                            if record["state"] in ("queued", "running", "preview"):
                                status = "live"
                            elif (record["state"] in ("preview_finished", "completed", "failed", "cancelled")
                                  and record["cleanup_verified"] is True):
                                status = "settled"
                    else:
                        binding = _intent_binding(item["id"], *identity)
                        permit = self.db.execute("SELECT binding FROM start_permits WHERE id=?", (item["id"],)).fetchone()
                        if permit is not None and permit[0] != binding:
                            status = "unresolved"
                        else:
                            # Revoke even an in-transit start before certifying absence.
                            self.db.execute("DELETE FROM start_permits WHERE id=?", (item["id"],))
                            status = "no_launch"
                    results.append({"id": item["id"], "owner": item["owner"],
                                    "project_id": item["project_id"], "status": status})
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise
        return results

    def _run(self, run_id, files, profile, event):
        started = time.monotonic()
        with self.lock:
            record = self._get_any(run_id)
            if record["state"] == "queued":
                record["state"] = "running"
                self._save(record)
        result = None
        preview = False
        preview_finished = False
        preview_ready = threading.Event()
        lease_closed = threading.Event()

        def ready():
            # Drivers call this only after a frame is available and without
            # holding a driver lock. Cancellation always wins over readiness.
            with self.lock:
                record = self._get_any(run_id)
                if not event.is_set() and not lease_closed.is_set() and record["state"] == "running":
                    frame = self.driver.frame(run_id)
                    if not isinstance(frame, bytes) or len(frame) > 1024 * 1024 or not frame.startswith(PNG):
                        raise Rejected()
                    record["state"] = "preview"
                    self._save(record)
                    preview_ready.set()

        try:
            if not event.is_set():
                preview = getattr(self.driver, "is_preview", lambda _profile: False)(profile) is True
                if preview:
                    preview_finished = self.driver.run_preview(
                        run_id, files, json.loads(json.dumps(profile)), event, ready
                    ) is True
                else:
                    result = self.driver.run(run_id, files, json.loads(json.dumps(profile)), event)
        except Exception:
            pass
        lease_closed.set()
        # Close access before cleanup starts; the lease no longer serves data.
        if preview:
            with self.lock:
                record = self._get_any(run_id)
                if record["state"] == "preview":
                    record["state"] = "running"
                    self._save(record)
        clean = self._cleanup(run_id)
        with self.lock:
            record = self._get_any(run_id)
            checks, exit_code = [], None
            if isinstance(result, DriverResult) and (result.exit_code is None or type(result.exit_code) is int):
                pairs = result.checks
                if (isinstance(pairs, tuple) and len(pairs) <= 500
                        and all(isinstance(c, tuple) and len(c) == 2 and _matches(NAME, c[0]) and c[1] in ("passed", "failed", "skipped") for c in pairs)
                        and len({c[0] for c in pairs}) == len(pairs)):
                    checks = [{"id": key, "outcome": outcome} for key, outcome in pairs]
                    exit_code = result.exit_code
            passed = (exit_code == 0 and bool(checks) and set(profile["required_checks"]) <= {c["id"] for c in checks}
                      and all(c["outcome"] == "passed" for c in checks))
            state = ("quarantined" if not clean else "cancelled" if event.is_set()
                     else "preview_finished" if preview and preview_ready.is_set() and preview_finished
                     else "completed" if passed else "failed")
            record.update(state=state,
                          cleanup_verified=clean, checks=[] if event.is_set() or not clean else checks,
                          exit_code=None if event.is_set() or not clean else exit_code,
                          finished_at=max(int(time.time()), record["created_at"]),
                          duration_ms=min(int((time.monotonic() - started) * 1000), 86_400_000))
            self._save(record)
            self.events.pop(run_id, None)
            self.threads.pop(run_id, None)

    def _get_any(self, run_id):
        row = self.db.execute("SELECT receipt FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise Rejected()
        return json.loads(row[0])

    def get(self, owner, run_id):
        if not _matches(DIGEST, owner) or not _matches(ID, run_id):
            raise Rejected()
        with self.lock:
            row = self.db.execute("SELECT receipt FROM runs WHERE id=? AND owner=?", (run_id, owner)).fetchone()
            if not row:
                raise Rejected()
            return json.loads(row[0])

    def list(self, owner, project):
        if not _matches(DIGEST, owner) or not _matches(ID, project):
            raise Rejected()
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute("SELECT receipt FROM runs WHERE owner=? AND project=? ORDER BY rowid DESC LIMIT 100", (owner, project))]

    def frame(self, owner, run_id):
        with self.lock:
            record = self.get(owner, run_id)
            event = self.events.get(run_id)
            if record["state"] != "preview" or event is None or event.is_set():
                raise Rejected()
            try:
                frame = self.driver.frame(run_id)
            except Exception:
                event.set()
                raise Rejected() from None
            if not isinstance(frame, bytes) or len(frame) > 1024 * 1024 or not frame.startswith(PNG):
                event.set()
                raise Rejected()
            return base64.b64encode(frame).decode("ascii")

    def input(self, owner, run_id, event):
        if not isinstance(event, dict):
            raise Rejected()
        kind = event.get("kind")
        if kind in ("keydown", "keyup"):
            valid = (set(event) == {"kind", "key"} and isinstance(event["key"], str)
                     and event["key"] in KEYS)
        elif kind == "click":
            valid = (set(event) == {"kind", "x", "y"}
                     and all(type(event[k]) is int and 0 <= event[k] <= 4096 for k in ("x", "y")))
        else:
            valid = False
        if not valid:
            raise Rejected()
        with self.lock:
            record = self.get(owner, run_id)
            cancelled = self.events.get(run_id)
            if record["state"] != "preview" or cancelled is None or cancelled.is_set():
                raise Rejected()
            try:
                self.driver.input(run_id, dict(event))
            except Exception:
                raise Rejected() from None
            return {"accepted": True}

    def cancel(self, owner, run_id):
        with self.lock:
            self.get(owner, run_id)  # Check ownership before signalling a running guest.
            event = self.events.get(run_id)
            thread = self.threads.get(run_id)
            if event:
                event.set()
        if thread:
            thread.join(timeout=3)
        return self.get(owner, run_id)

    def fence(self, owner=None, project=None):
        with self.lock:
            if owner is None:
                self.db.execute("UPDATE control SET stopped=1 WHERE id=1")
                self.db.execute("DELETE FROM start_permits")
                targets = [(o, r["id"]) for o, r in self._all() if r["state"] in ACTIVE]
            else:
                if not _matches(DIGEST, owner) or not _matches(ID, project):
                    raise Rejected()
                self.db.execute("INSERT OR IGNORE INTO fences VALUES (?,?)", (owner, project))
                self.db.execute("DELETE FROM start_permits WHERE owner=? AND project=?", (owner, project))
                targets = [(o, r["id"]) for o, r in self._all() if o == owner and r["project_id"] == project and r["state"] in ACTIVE]
            for _, run_id in targets:
                if run_id in self.events:
                    self.events[run_id].set()
        for target_owner, run_id in targets:
            self.cancel(target_owner, run_id)
        with self.lock:
            clean = all(self.get(o, run_id)["cleanup_verified"] for o, run_id in targets)
            if owner is None and clean:
                self.db.execute("UPDATE control SET stopped=0 WHERE id=1")
            return {"cleanup_verified": clean}

    def forget_project(self, owner, project):
        """Purge only verified receipts. The durable project fence survives."""
        if not _matches(DIGEST, owner) or not _matches(ID, project):
            raise Rejected()
        if not self.fence(owner, project)["cleanup_verified"]:
            return {"cleanup_verified": False}
        with self.lock:
            if any(not record["cleanup_verified"] or record["state"] in ACTIVE
                   for record in self.list(owner, project)):
                return {"cleanup_verified": False}
            self.db.execute("DELETE FROM runs WHERE owner=? AND project=?", (owner, project))
            return {"cleanup_verified": True}
