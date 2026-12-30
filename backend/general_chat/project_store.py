"""Owner-scoped projects and immutable, complete workspace revisions."""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from contextlib import closing
from pathlib import PurePosixPath
from typing import Any

from . import run_store
from .store import ChatLimitError, GeneralStore

MAX_PROJECTS = 20
MAX_FILES = 100
MAX_BYTES = 20 * 1024 * 1024
MAX_REVISIONS = 100


class RevisionConflict(ValueError):
    """A stale head or reused request key cannot be committed."""


class AttachmentNotFound(ValueError):
    """The requested attachment does not belong to the owner."""


def ensure_schema(conn: Any) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS gc_projects (id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, head TEXT NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_gc_projects_owner ON gc_projects(owner)")
    conn.execute("CREATE TABLE IF NOT EXISTS gc_revisions (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES gc_projects(id) ON DELETE CASCADE, parent TEXT, manifest TEXT NOT NULL, digest TEXT NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS gc_revision_requests (project_id TEXT NOT NULL REFERENCES gc_projects(id) ON DELETE CASCADE, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL, revision_id TEXT NOT NULL, PRIMARY KEY(project_id, request_key))")


def _path(value: str) -> str:
    if (not value or len(value) > 512 or "\\" in value or ":" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("invalid path")
    p = PurePosixPath(value)
    if p.is_absolute() or any(part in {".", ".."} for part in value.split("/")) or str(p) != value:
        raise ValueError("invalid path")
    reserved = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
    if value.casefold() == "__meridian_manifest__.json" or any(
        part.endswith((" ", ".")) or part.split(".", 1)[0].casefold() in reserved for part in p.parts
    ):
        raise ValueError("invalid path")
    return value


def _encode_manifest(instructions: str, files: list[dict[str, Any]], selected_paths: list[str] | None = None) -> tuple[str, str]:
    if len(instructions) > 100_000 or len(files) > MAX_FILES:
        raise ChatLimitError("project limit reached")
    result = []
    names: set[str] = set()
    total = 0
    for item in files:
        name = _path(item["path"])
        if name.casefold() in {existing.casefold() for existing in names}:
            raise ValueError("duplicate path")
        names.add(name)
        content = item["content"]
        if not isinstance(content, bytes):
            raise ValueError("file content must be bytes")
        total += len(content)
        if total > MAX_BYTES:
            raise ChatLimitError("project byte limit reached")
        media_type = item.get("media_type", "application/octet-stream")
        if not isinstance(media_type, str) or len(media_type) > 255:
            raise ValueError("invalid media type")
        result.append({"path": name, "media_type": media_type, "size": len(content),
                       "sha256": hashlib.sha256(content).hexdigest(),
                       "content_base64": base64.b64encode(content).decode("ascii")})
    selected = selected_paths or []
    if len(selected) != len(set(selected)) or any(path not in names for path in selected):
        raise ValueError("selected path not found")
    manifest = json.dumps({"instructions": instructions, "selected_paths": sorted(selected), "files": sorted(result, key=lambda x: x["path"])},
                          ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return manifest, hashlib.sha256(manifest.encode("utf-8")).hexdigest()


class ProjectStore:
    def __init__(self, store: GeneralStore) -> None:
        if store._temporary_session is not None:
            raise ValueError("projects are unavailable in temporary sessions")
        self.store = store

    def create(self, owner: str, name: str) -> dict[str, Any]:
        if not name.strip() or len(name) > 200:
            raise ValueError("invalid project name")
        project_id, revision_id = uuid.uuid4().hex, uuid.uuid4().hex
        manifest, digest = _encode_manifest("", [])
        now = int(time.time())
        with self.store._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_schema(conn)
            if conn.execute("SELECT count(*) FROM gc_projects WHERE owner = ?", (owner,)).fetchone()[0] >= MAX_PROJECTS:
                raise ChatLimitError("project limit reached")
            conn.execute("INSERT INTO gc_projects VALUES (?, ?, ?, ?, ?)", (project_id, owner, name.strip(), revision_id, now))
            conn.execute("INSERT INTO gc_revisions VALUES (?, ?, NULL, ?, ?, ?)", (revision_id, project_id, manifest, digest, now))
        return {"id": project_id, "name": name.strip(), "head": revision_id}

    def list(self, owner: str) -> list[dict[str, Any]]:
        with self.store._connection() as conn:
            ensure_schema(conn)
            rows = conn.execute(
                "SELECT id, name, head, created_at FROM gc_projects WHERE owner = ? ORDER BY created_at DESC, id",
                (owner,),
            ).fetchall()
            with closing(self.store._ledger()) as ledger:
                return [dict(row) for row in rows if not self.store._project_deleted(ledger, owner, row["id"])]

    def revisions(self, owner: str, project_id: str) -> list[dict[str, Any]] | None:
        with self.store._connection() as conn:
            ensure_schema(conn)
            if self.store._project_head(conn, owner, project_id) is None:
                return None
            return [dict(row) for row in conn.execute("SELECT id, parent, digest, created_at FROM gc_revisions WHERE project_id = ? ORDER BY rowid DESC", (project_id,))]

    def run_metadata(
        self, owner: str, project_id: str, revisions: set[str],
    ) -> dict[str, tuple[str, set[str]]] | None:
        """Read paths once per revision without decoding project files for every poll."""
        with self.store._connection() as conn:
            ensure_schema(conn)
            if self.store._project_head(conn, owner, project_id) is None:
                return None
            rows = conn.execute(
                """SELECT r.id, r.digest,
                          (SELECT json_group_array(json_extract(file.value, '$.path'))
                           FROM json_each(r.manifest, '$.files') AS file) AS paths
                   FROM gc_revisions r JOIN gc_projects p ON p.id = r.project_id
                   WHERE p.owner=? AND p.id=? AND r.id IN (SELECT value FROM json_each(?))""",
                (owner, project_id, json.dumps(sorted(revisions))),
            )
            return {row["id"]: (row["digest"], set(json.loads(row["paths"]))) for row in rows}

    def get_project_revision(
        self, owner: str, project_id: str, revision_id: str | None = None, *, include_name: bool = False,
    ) -> dict[str, Any] | None:
        with self.store._connection() as conn:
            ensure_schema(conn)
            row = conn.execute(
                """SELECT p.id AS project_id, p.head, p.name, r.id, r.parent, r.manifest, r.digest
                   FROM gc_projects p JOIN gc_revisions r ON r.project_id = p.id
                   WHERE p.owner = ? AND p.id = ? AND r.id = COALESCE(?, p.head)""",
                (owner, project_id, revision_id),
            ).fetchone()
            if row is None or self.store._project_head(conn, owner, project_id) is None:
                return None
            manifest = json.loads(row["manifest"])
            if include_name:
                manifest["_project_name"] = row["name"]
            for item in manifest["files"]:
                item["content"] = base64.b64decode(item.pop("content_base64"), validate=True)
            return {"owner": owner, "project_id": row["project_id"], "revision_id": row["id"],
                    "parent": row["parent"], "head": row["head"], "manifest_digest": row["digest"], **manifest}

    def commit(self, owner: str, project_id: str, expected_head: str, request_key: str,
               instructions: str, files: list[dict[str, Any]], selected_paths: list[str] | None = None) -> str | None:
        if not request_key or len(request_key) > 200:
            raise ValueError("invalid request key")
        manifest, digest = _encode_manifest(instructions, files, selected_paths)
        fingerprint = hashlib.sha256((expected_head + "\0" + digest).encode()).hexdigest()
        with self.store._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_schema(conn)
            project = self.store._project_head(conn, owner, project_id)
            if project is None:
                return None
            prior = conn.execute("SELECT fingerprint, revision_id FROM gc_revision_requests WHERE project_id = ? AND request_key = ?", (project_id, request_key)).fetchone()
            if prior is not None:
                if prior["fingerprint"] != fingerprint:
                    raise RevisionConflict("request key already used")
                return prior["revision_id"]
            if project["head"] != expected_head:
                raise RevisionConflict("project head changed")
            if conn.execute("SELECT count(*) FROM gc_revisions WHERE project_id = ?", (project_id,)).fetchone()[0] >= MAX_REVISIONS:
                raise ChatLimitError("revision limit reached")
            stored = conn.execute("SELECT COALESCE(sum(length(manifest)), 0) FROM gc_revisions WHERE project_id = ?", (project_id,)).fetchone()[0]
            if stored + len(manifest.encode("utf-8")) > 100 * 1024 * 1024:
                raise ChatLimitError("project history byte limit reached")
            owner_stored = conn.execute("SELECT COALESCE(sum(length(r.manifest)), 0) FROM gc_revisions r JOIN gc_projects p ON p.id = r.project_id WHERE p.owner = ?", (owner,)).fetchone()[0]
            if owner_stored + len(manifest.encode("utf-8")) > 500 * 1024 * 1024:
                raise ChatLimitError("owner project storage limit reached")
            revision_id = uuid.uuid4().hex
            conn.execute("INSERT INTO gc_revisions VALUES (?, ?, ?, ?, ?, ?)", (revision_id, project_id, expected_head, manifest, digest, int(time.time())))
            conn.execute("INSERT INTO gc_revision_requests VALUES (?, ?, ?, ?)", (project_id, request_key, fingerprint, revision_id))
            conn.execute("UPDATE gc_projects SET head = ? WHERE owner = ? AND id = ?", (revision_id, owner, project_id))
            return revision_id

    def project_thread_ids(self, owner: str, project_id: str) -> list[str]:
        with self.store._connection() as conn:
            ensure_schema(conn)
            if self.store._project_head(conn, owner, project_id) is None:
                return []
            return [row[0] for row in conn.execute("SELECT id FROM threads WHERE owner = ? AND project_id = ?", (owner, project_id))]

    def import_attachment(self, owner: str, project_id: str, expected_head: str, request_key: str,
                          thread_id: str, file_id: int, path: str, selected: bool = False) -> str | None:
        path = _path(path)
        if not request_key or len(request_key) > 200:
            raise ValueError("invalid request key")
        intent = json.dumps(["import", expected_head, thread_id, file_id, path, selected], separators=(",", ":"))
        fingerprint = hashlib.sha256(intent.encode()).hexdigest()
        with self.store._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_schema(conn)
            self.store._expire_threads(conn, int(time.time()))
            project = self.store._project_head(conn, owner, project_id)
            if project is None:
                return None
            prior = conn.execute("SELECT fingerprint, revision_id FROM gc_revision_requests WHERE project_id = ? AND request_key = ?", (project_id, request_key)).fetchone()
            if prior:
                if prior["fingerprint"] != fingerprint:
                    raise RevisionConflict("request key already used")
                return prior["revision_id"]
            if project["head"] != expected_head:
                raise RevisionConflict("project head changed")
            file = conn.execute("SELECT original, media_type FROM files WHERE owner = ? AND thread_id = ? AND id = ?", (owner, thread_id, file_id)).fetchone()
            if file is None:
                raise AttachmentNotFound("attachment not found")
            if file["original"] is None:
                raise RevisionConflict("original attachment bytes are unavailable")
            old = conn.execute("SELECT manifest FROM gc_revisions WHERE project_id = ? AND id = ?", (project_id, expected_head)).fetchone()
            manifest = json.loads(old["manifest"])
            files = [{"path": f["path"], "media_type": f["media_type"], "content": base64.b64decode(f["content_base64"], validate=True)} for f in manifest["files"]]
            files.append({"path": path, "media_type": file["media_type"] or "application/octet-stream", "content": bytes(file["original"])})
            selected_paths = manifest.get("selected_paths", []) + ([path] if selected else [])
            encoded, digest = _encode_manifest(manifest["instructions"], files, selected_paths)
            count, stored = conn.execute("SELECT count(*), COALESCE(sum(length(manifest)), 0) FROM gc_revisions WHERE project_id = ?", (project_id,)).fetchone()
            owner_stored = conn.execute("SELECT COALESCE(sum(length(r.manifest)), 0) FROM gc_revisions r JOIN gc_projects p ON p.id = r.project_id WHERE p.owner = ?", (owner,)).fetchone()[0]
            if count >= MAX_REVISIONS or stored + len(encoded.encode()) > 100 * 1024 * 1024 or owner_stored + len(encoded.encode()) > 500 * 1024 * 1024:
                raise ChatLimitError("project history limit reached")
            revision_id = uuid.uuid4().hex
            conn.execute("INSERT INTO gc_revisions VALUES (?, ?, ?, ?, ?, ?)", (revision_id, project_id, expected_head, encoded, digest, int(time.time())))
            conn.execute("INSERT INTO gc_revision_requests VALUES (?, ?, ?, ?)", (project_id, request_key, fingerprint, revision_id))
            conn.execute("UPDATE gc_projects SET head = ? WHERE owner = ? AND id = ?", (revision_id, owner, project_id))
            return revision_id

    def delete(self, owner: str, project_id: str) -> bool:
        with self.store._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ensure_schema(conn)
            result = conn.execute("DELETE FROM gc_projects WHERE owner = ? AND id = ?", (owner, project_id)).rowcount
            if result:
                # A launch can win after cancellation, before this transaction.
                # Roll the DELETE back in that case, before writing the ledger.
                if not run_store.fence_deletion(conn, owner, project_id):
                    raise RevisionConflict("A run started during deletion. Stop the run and retry.")
                conn.execute("UPDATE threads SET project_id = NULL WHERE owner = ? AND project_id = ?", (owner, project_id))
                # Save the durable decision only after local validation and
                # thread updates succeed. Replay completes an interrupted commit.
                self.store._record_deletion(conn, owner, "project", project_id)
            return result == 1
