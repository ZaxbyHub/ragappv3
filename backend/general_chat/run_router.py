"""Owner-scoped run endpoints backed only by a qualified external supervisor."""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from . import context, run_client, run_store
from .auth import current_user, read_grant
from .config import settings
from .inference_client import InferenceUnauthorized, InferenceUnavailable
from .project_store import ProjectStore, RevisionConflict
from .repair import propose_repair
from .run_store import owner_digest as _owner
from .store import ChatLimitError

ID = re.compile(r"^[0-9a-f]{32}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
LIVE_STATES = {"queued", "running", "preview"}
# One chat worker owns admission. A periodic sweep must not fence a request
# while that worker is still sending it. Shutdown and deletion take priority.
_starting: set[str] = set()


def _clean(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {"cleanup_verified"} and value["cleanup_verified"] is True


def _settled(record: dict, run_id: str, project_id: str) -> bool:
    return (record["id"] == run_id and record["project_id"] == project_id
            and record["state"] not in LIVE_STATES and record["state"] != "quarantined"
            and record["cleanup_verified"] is True)


class Launch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    profile: str = Field(min_length=1, max_length=100)
    paths: list[str] = Field(min_length=1, max_length=100)
    repair_of: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class Repair(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: str = Field(min_length=1, max_length=256)
    path: str = Field(min_length=1, max_length=512)
    revision_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: str
    key: str | None = None
    x: int | None = Field(default=None, ge=0, le=4096)
    y: int | None = Field(default=None, ge=0, le=4096)


async def run_profiles() -> list[dict[str, Any]]:
    try:
        return await run_client.profiles()
    except run_client.RunnerUnavailable:
        return []


async def cancel_project_runs(owner: str, project_id: str) -> None:
    """Stop individual jobs. Only a committed deletion may fence the project."""
    if not ID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    await _reconcile(context.saved_store(), stop=True, scope=(_owner(owner), project_id))


async def purge_deleted_runs() -> None:
    """Retry deletion receipts after a crash or supervisor outage."""
    store = context.saved_store()
    failed = False
    for row in await asyncio.to_thread(run_store.pending_purges, store):
        try:
            result = await _call("forget_project", owner=row["owner"], project_id=row["project_id"])
        except HTTPException:
            failed = True
            continue
        if _clean(result):
            await asyncio.to_thread(run_store.purged, store, row["owner"], row["project_id"])
        else:
            failed = True
    if failed:
        raise HTTPException(503, "Run history cleanup could not be verified")


async def cancel_all_runs() -> None:
    """Fence admission and cancel all owned jobs on application shutdown."""
    store = context.saved_store()
    if not await asyncio.to_thread(run_store.stop, store):
        return
    result = await _call("cancel_all")
    if not _clean(result):
        raise HTTPException(503, "Run cleanup could not be verified")
    # A clean bulk stop cannot rule out a start still in transit.
    await _reconcile(store, stop=True)


async def resume_runs() -> None:
    """Reopen admission after startup has reconciled all prior intents."""
    if not await asyncio.to_thread(run_store.resume, context.saved_store()):
        raise HTTPException(503, "Run cleanup could not be verified")


async def cancel_expired_runs() -> None:
    """Recover lost start replies as well as cancelling revoked grants."""
    await _reconcile(context.saved_store(), stop=False)


def _valid_intent(row: dict) -> bool:
    return all(isinstance(row.get(key), str) and pattern.fullmatch(row[key])
               for key, pattern in (("id", ID), ("project_id", ID),
                                    ("owner", DIGEST), ("grant_digest", DIGEST)))


async def _reconcile(store, *, stop: bool, scope: tuple[str, str] | None = None) -> None:
    """Reconcile every page independently. Never infer absence from an RPC error."""
    failed = False
    cursor = ""
    while page := await asyncio.to_thread(run_store.active, store, cursor, scope):
        cursor = page[-1]["id"]
        intents = []
        for row in page:
            if not _valid_intent(row):
                failed = True
            elif stop or row["id"] not in _starting:
                intents.append(row)
        if not intents:
            continue
        try:
            results = await _call("reconcile", intents=intents)
        except HTTPException:
            failed = True
            continue
        if not isinstance(results, list) or len(results) != len(intents):
            failed = True
            continue
        done = []
        for item, result in zip(intents, results, strict=True):
            if (not isinstance(result, dict) or set(result) != {"id", "owner", "project_id", "status"}
                    or any(result[key] != item[key] for key in ("id", "owner", "project_id"))):
                failed = True
                continue
            if result["status"] == "live":
                if not stop and await _grant_valid(item["grant_digest"], item["owner"]):
                    continue
                try:
                    receipt = _record(await _call("cancel", owner=item["owner"], id=item["id"]))
                except HTTPException:
                    failed = True
                    continue
                if not _settled(receipt, item["id"], item["project_id"]):
                    failed = True
                    continue
            elif result["status"] not in ("settled", "no_launch"):
                failed = True
                continue
            done.append(item)
        if done:
            await asyncio.to_thread(run_store.settle, store, done)
    if failed:
        raise HTTPException(503, "Run cleanup could not be verified")


async def _grant_valid(digest: str, owner: str) -> bool:
    try:
        grant = await asyncio.to_thread(read_grant, bytes.fromhex(digest))
        return (isinstance(grant, list) and len(grant) in (2, 4)
                and isinstance(grant[0], str) and _owner(grant[0]) == owner)
    except (OSError, ValueError):
        return False


async def _call(operation: str, **kwargs: Any) -> Any:
    try:
        return await run_client.call(operation, **kwargs)
    except run_client.RunnerNotStarted:
        raise
    except run_client.RunnerUnavailable as exc:
        raise HTTPException(503, "Isolated runner unavailable") from exc


def _private(value: Any) -> JSONResponse:
    return JSONResponse(value, headers={"Cache-Control": "no-store"})


def _record(value: Any) -> dict[str, Any]:
    """Validate a supervisor receipt; guest output cannot establish a pass."""
    if not isinstance(value, dict):
        raise HTTPException(503, "Invalid runner receipt")
    for key in ("id", "project_id", "revision_id"):
        if not isinstance(value.get(key), str) or not ID.fullmatch(value[key]):
            raise HTTPException(503, "Invalid runner receipt")
    if not isinstance(value.get("manifest_digest"), str) or not DIGEST.fullmatch(value["manifest_digest"]):
        raise HTTPException(503, "Invalid runner receipt")
    state = value.get("state")
    if not isinstance(state, str) or state not in {
        "queued", "running", "preview", "preview_finished", "completed", "failed", "cancelled", "quarantined",
    }:
        raise HTTPException(503, "Invalid runner receipt")
    profile = value.get("profile")
    checks = value.get("checks")
    root = value.get("chain_root")
    previous = value.get("repair_of")
    attempt = value.get("attempt")
    if (not isinstance(root, str) or not ID.fullmatch(root) or type(attempt) is not int
            or attempt not in (0, 1, 2) or (attempt == 0 and (previous is not None or root != value["id"]))
            or (attempt > 0 and (not isinstance(previous, str) or not ID.fullmatch(previous)))):
        raise HTTPException(503, "Invalid run chain")
    paths = value.get("paths")
    if (not isinstance(paths, list) or not paths or len(paths) > 100
            or any(not isinstance(path, str) or not 0 < len(path) <= 512 for path in paths)
            or len(set(paths)) != len(paths)):
        raise HTTPException(503, "Invalid runner receipt")
    if not isinstance(profile, dict) or not isinstance(checks, list) or len(checks) > 500:
        raise HTTPException(503, "Invalid runner receipt")
    required = profile.get("required_checks")
    if (not isinstance(required, list) or not required or len(required) > 500
            or any(not isinstance(x, str) or not run_client.IDENTIFIER.fullmatch(x) for x in required)
            or len(set(required)) != len(required)):
        raise HTTPException(503, "Invalid runner receipt")
    if any(not isinstance(c, dict) or not isinstance(c.get("id"), str)
           or not run_client.IDENTIFIER.fullmatch(c["id"])
           or c.get("outcome") not in ("passed", "failed", "skipped") for c in checks):
        raise HTTPException(503, "Invalid runner receipt")
    ids = [c["id"] for c in checks]
    if len(ids) != len(set(ids)):
        raise HTTPException(503, "Invalid runner receipt")
    for key in ("id", "label", "platform", "image", "fixture", "dependencies"):
        if not isinstance(profile.get(key), str) or not 0 < len(profile[key]) <= 200:
            raise HTTPException(503, "Invalid runner receipt")
    created = value.get("created_at")
    finished = value.get("finished_at")
    duration = value.get("duration_ms")
    timed = (type(created) is int and 0 < created < 2**63
             and type(finished) is int and created <= finished < 2**63
             and type(duration) is int and 0 <= duration <= 86_400_000)
    preview = profile["id"] == "browser-preview-v1" or "manual-preview" in required
    if state == "preview_finished" and (not timed or value.get("cleanup_verified") is not True
                                        or checks or value.get("exit_code") is not None):
        raise HTTPException(503, "Invalid preview receipt")
    passed = (not preview and state == "completed" and type(value.get("exit_code")) is int and value["exit_code"] == 0
              and value.get("cleanup_verified") is True and timed
              and set(required) <= set(ids) and all(c["outcome"] == "passed" for c in checks))
    return {"id": value["id"], "project_id": value["project_id"],
            "revision_id": value["revision_id"], "manifest_digest": value["manifest_digest"],
            "state": state, "verified": passed, "profile": {k: profile[k] for k in
                ("id", "label", "platform", "image", "fixture", "dependencies", "required_checks")},
            "paths": paths, "chain_root": root, "repair_of": previous, "attempt": attempt,
            "checks": [{"id": c["id"], "outcome": c["outcome"]} for c in checks],
            "created_at": created if type(created) is int and 0 < created < 2**63 else None,
            "finished_at": finished if timed else None, "duration_ms": duration if timed else None,
            "cleanup_verified": value.get("cleanup_verified") is True,
            "exit_code": value.get("exit_code") if type(value.get("exit_code")) is int else None}


async def _check_repair_chain(owner: str, parent: dict[str, Any]) -> None:
    history = await _call("list", owner=_owner(owner), project_id=parent["project_id"])
    if not isinstance(history, list) or len(history) > 100:
        raise HTTPException(503, "Invalid runner history")
    chain = [_record(item) for item in history if isinstance(item, dict) and item.get("chain_root") == parent["chain_root"]]
    ordered = sorted(chain, key=lambda row: row["attempt"])
    if (not ordered or ordered[-1] != parent
            or [row["attempt"] for row in ordered] != list(range(parent["attempt"] + 1))
            or any(item["project_id"] != parent["project_id"] or item["profile"] != parent["profile"]
                   or set(item["paths"]) != set(parent["paths"]) for item in ordered)
            or any(current["repair_of"] != previous["id"] for previous, current in zip(ordered, ordered[1:]))):
        raise HTTPException(409, "Repair is not based on the latest run")

    def failure(record):
        return sorted((c["id"], c["outcome"]) for c in record["checks"] if c["outcome"] != "passed")

    if any(failure(item) == failure(parent) for item in ordered[:-1]):
        raise HTTPException(409, "Repair stopped after a repeated failure")


def run_router(*, validate_model: Callable[[str], Awaitable[str]] | None = None) -> APIRouter:
    router = APIRouter()
    repairs: set[str] = set()

    async def snapshot(request: Request, owner: str, project: str, revision: str | None = None):
        try:
            store = ProjectStore(context.request_store(request))
            result = await asyncio.to_thread(store.get_project_revision, owner, project, revision)
        except ValueError as exc:
            raise HTTPException(404, "Project unavailable") from exc
        if result is None:
            raise HTTPException(404, "Project unavailable")
        return result

    async def metadata(request: Request, owner: str, project: str, revisions: set[str]):
        try:
            projects = ProjectStore(context.request_store(request))
            data = await asyncio.to_thread(projects.run_metadata, owner, project, revisions)
        except ValueError as exc:
            raise HTTPException(404, "Project unavailable") from exc
        if data is None:
            raise HTTPException(404, "Project unavailable")
        return data

    def validate_revision(record: dict, revisions: dict) -> None:
        revision = revisions.get(record["revision_id"])
        if (revision is None or revision[0] != record["manifest_digest"]
                or not set(record["paths"]) <= revision[1]):
            raise HTTPException(503, "Invalid runner receipt")

    async def get(request: Request, owner: str, run_id: str) -> dict[str, Any]:
        if not ID.fullmatch(run_id):
            raise HTTPException(404, "Run unavailable")
        record = _record(await _call("get", owner=_owner(owner), id=run_id))
        if record["id"] != run_id:
            raise HTTPException(503, "Invalid runner receipt")
        store = context.saved_store()
        intent = await asyncio.to_thread(run_store.find, store, run_id, _owner(owner))
        if intent is not None and intent["project_id"] != record["project_id"]:
            raise HTTPException(503, "Invalid runner receipt")
        if record["state"] in LIVE_STATES:
            if intent is None:
                raise HTTPException(503, "Run admission could not be verified")
            if not await _grant_valid(intent["grant_digest"], intent["owner"]):
                result = _record(await _call("cancel", owner=_owner(owner), id=run_id))
                if _settled(result, run_id, intent["project_id"]):
                    await asyncio.to_thread(run_store.finish, store, run_id, _owner(owner), intent["project_id"])
                raise HTTPException(401, "Run authorization expired")
        revisions = await metadata(request, owner, record["project_id"], {record["revision_id"]})
        validate_revision(record, revisions)
        await context.reauthorize(request, owner)
        if intent is not None and _settled(record, run_id, intent["project_id"]):
            await asyncio.to_thread(run_store.finish, store, run_id, _owner(owner), intent["project_id"])
        return record

    @router.post("/runs")
    async def launch(body: Launch, request: Request, owner: str = Depends(current_user)):
        await context.reauthorize(request, owner)
        grant_digest = getattr(request.state, "general_session", "")
        if not isinstance(grant_digest, str) or not DIGEST.fullmatch(grant_digest):
            raise HTTPException(401, "Reopen General Chat from Meridian")
        saved = await snapshot(request, owner, body.project_id, body.revision_id)
        if saved["head"] != body.revision_id:
            raise HTTPException(409, "Project changed; select the current revision")
        profiles = await run_profiles()
        profile = next((p for p in profiles if p["id"] == body.profile), None)
        if profile is None:
            raise HTTPException(503, "Selected isolated profile unavailable")
        if len(set(body.paths)) != len(body.paths):
            raise HTTPException(400, "Duplicate path")
        selected = set(body.paths)
        if profile["id"] == "browser-preview-v1" and "index.html" not in selected:
            raise HTTPException(400, "Select index.html and the files used by this preview")
        files = [item for item in saved["files"] if item["path"] in selected]
        if len(files) != len(selected):
            raise HTTPException(400, "File unavailable")
        parent_root, attempt = None, 0
        if body.repair_of:
            parent = await get(request, owner, body.repair_of)
            if (parent["project_id"] != body.project_id or parent["state"] not in {"failed", "completed"}
                    or parent["verified"] or parent["manifest_digest"] == saved["manifest_digest"]
                    or parent["profile"] != profile or set(parent["paths"]) != selected or parent["attempt"] >= 2):
                raise HTTPException(409, "Repair requires a changed revision after a failed run")
            await _check_repair_chain(owner, parent)
            parent_root, attempt = parent["chain_root"], parent["attempt"] + 1
        payload = [{**{k: f[k] for k in ("path", "size", "sha256")},
                    "content_base64": base64.b64encode(f["content"]).decode("ascii")} for f in files]
        # A reservation is short-lived and cannot launch a job by itself. Only
        # send the snapshot after reauthorization and durable local admission.
        run_id = await _call("reserve", owner=_owner(owner), project_id=body.project_id, grant_digest=grant_digest)
        if not isinstance(run_id, str) or not ID.fullmatch(run_id) or run_id in _starting:
            raise HTTPException(503, "Invalid run reservation")
        root = parent_root or run_id
        await context.reauthorize(request, owner)
        store = context.saved_store()
        _starting.add(run_id)
        try:
            if not await asyncio.to_thread(run_store.admit, store, run_id, _owner(owner), body.project_id, grant_digest):
                raise HTTPException(409, "Run admission is paused or the project has been deleted")
            raw_result = await _call("start", owner=_owner(owner), id=run_id,
                                     project_id=body.project_id, revision_id=body.revision_id,
                                     manifest_digest=saved["manifest_digest"], profile=profile, files=payload,
                                     grant_digest=grant_digest, chain_root=root, repair_of=body.repair_of,
                                     attempt=attempt)
        except run_client.RunnerNotStarted as exc:
            removed = await asyncio.to_thread(
                run_store.reject_start, store, run_id, _owner(owner), body.project_id, grant_digest
            )
            if not removed:
                raise HTTPException(503, "Run admission could not be reconciled") from exc
            if isinstance(exc, run_client.RunnerBusy):
                raise HTTPException(409, "Another isolated run is already in progress") from exc
            raise HTTPException(409, "Run declined. Check the current project, profile and run limits.") from exc
        finally:
            _starting.discard(run_id)
        result = _record(raw_result)
        if (result["id"] != run_id or result["project_id"] != body.project_id
                or result["revision_id"] != body.revision_id or result["manifest_digest"] != saved["manifest_digest"]
                or result["profile"] != profile or set(result["paths"]) != selected
                or result["chain_root"] != root or result["repair_of"] != body.repair_of or result["attempt"] != attempt):
            raise HTTPException(503, "Invalid runner receipt")
        try:
            await context.reauthorize(request, owner)
        except HTTPException:
            cancelled = _record(await _call("cancel", owner=_owner(owner), id=run_id))
            if _settled(cancelled, run_id, body.project_id):
                await asyncio.to_thread(run_store.finish, store, run_id, _owner(owner), body.project_id)
            raise
        if _settled(result, run_id, body.project_id):
            await asyncio.to_thread(run_store.finish, store, run_id, _owner(owner), body.project_id)
        return _private(result)

    @router.post("/runs/{run_id}/repair")
    async def repair_run(run_id: str, body: Repair, request: Request, owner: str = Depends(current_user)):
        if validate_model is None:
            raise HTTPException(503, "Local repair unavailable")
        if run_id in repairs:
            raise HTTPException(409, "A repair is already running")
        repairs.add(run_id)
        try:
            return await repair_once(run_id, body, request, owner)
        finally:
            repairs.discard(run_id)

    async def repair_once(run_id: str, body: Repair, request: Request, owner: str):
        # Each deliberate request authorizes one narrow edit and one matching
        # rerun. Neither the model nor the project can choose paths or tools.
        parent = await get(request, owner, run_id)
        profile = parent["profile"]
        if (parent["revision_id"] != body.revision_id or body.path not in parent["paths"]
                or parent["state"] != "failed" or not parent["cleanup_verified"]
                or parent["duration_ms"] is None or parent["attempt"] >= 2
                or profile["id"] == "browser-preview-v1" or "manual-preview" in profile["required_checks"]
                or not any(c["outcome"] == "failed" for c in parent["checks"])):
            raise HTTPException(409, "Select a failed check on the current revision")
        project = parent["project_id"]
        saved = await snapshot(request, owner, project, body.revision_id)
        if saved["head"] != body.revision_id:
            raise HTTPException(409, "Project changed. Compare or reload before repairing.")
        if profile not in await run_profiles():
            raise HTTPException(503, "The original isolated profile is unavailable")
        await _check_repair_chain(owner, parent)
        model = await validate_model(body.model)
        digest = getattr(request.state, "general_session", "")
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise HTTPException(401, "Reopen General Chat from Meridian")
        selected = set(parent["paths"])
        inputs = [item for item in saved["files"] if item["path"] in selected]
        original = next(item["content"] for item in inputs if item["path"] == body.path)
        await context.reauthorize(request, owner)
        try:
            async with asyncio.timeout(150):
                content = await propose_repair(
                    model=model, model_url=settings.model_url, grant_digest=digest,
                    path=body.path, files=inputs, record=parent,
                )
        except InferenceUnauthorized as exc:
            raise HTTPException(401, "Reopen General Chat from Meridian") from exc
        except (InferenceUnavailable, httpx.HTTPError, TimeoutError) as exc:
            raise HTTPException(503, "Local repair unavailable") from exc
        except ValueError as exc:
            raise HTTPException(422, "No applicable narrow repair was found") from exc
        if not isinstance(content, bytes) or content == original:
            raise HTTPException(409, "Repair did not change the selected file")
        if await request.is_disconnected():
            raise HTTPException(409, "Repair stopped")
        await context.reauthorize(request, owner)
        files = [
            {
                "path": item["path"],
                "media_type": item["media_type"],
                "content": content if item["path"] == body.path else item["content"],
            }
            for item in saved["files"]
        ]
        try:
            revision = await asyncio.to_thread(
                ProjectStore(context.request_store(request)).commit, owner, project, body.revision_id,
                "repair-" + run_id, saved["instructions"], files, saved["selected_paths"],
            )
        except RevisionConflict as exc:
            raise HTTPException(409, "Project changed. Compare or reload before repairing.") from exc
        except ChatLimitError as exc:
            raise HTTPException(413, "No space for another project version") from exc
        except ValueError as exc:
            raise HTTPException(422, "Cannot save this repair") from exc
        if revision is None:
            raise HTTPException(404, "Project unavailable")
        if await request.is_disconnected():
            raise HTTPException(409, "Repair saved without a run. Reload the project to review it.")
        return await launch(Launch(
            project_id=project, revision_id=revision, profile=profile["id"],
            paths=parent["paths"], repair_of=run_id,
        ), request, owner)

    @router.get("/projects/{project_id}/runs")
    async def history(project_id: str, request: Request, owner: str = Depends(current_user)):
        await metadata(request, owner, project_id, set())
        result = await _call("list", owner=_owner(owner), project_id=project_id)
        if not isinstance(result, list) or len(result) > 100:
            raise HTTPException(503, "Invalid runner history")
        records = [_record(item) for item in result]
        if (any(item["project_id"] != project_id for item in records)
                or len({item["id"] for item in records}) != len(records)):
            raise HTTPException(503, "Invalid runner history")
        revisions = await metadata(request, owner, project_id, {item["revision_id"] for item in records})
        settled = []
        for index, item in enumerate(records):
            validate_revision(item, revisions)
            if item["state"] in LIVE_STATES:
                current = await get(request, owner, item["id"])
                if current["project_id"] != project_id or current["revision_id"] != item["revision_id"]:
                    raise HTTPException(503, "Invalid runner history")
                records[index] = current
            elif _settled(item, item["id"], project_id):
                settled.append(item["id"])
        await context.reauthorize(request, owner)
        await asyncio.to_thread(run_store.finish_many, context.saved_store(), _owner(owner), project_id, settled)
        return _private(records)

    @router.get("/runs/{run_id}")
    async def status(run_id: str, request: Request, owner: str = Depends(current_user)):
        return _private(await get(request, owner, run_id))

    @router.post("/runs/{run_id}/cancel")
    async def cancel(run_id: str, request: Request, owner: str = Depends(current_user)):
        await get(request, owner, run_id)
        await _call("cancel", owner=_owner(owner), id=run_id)
        return _private(await get(request, owner, run_id))

    @router.get("/runs/{run_id}/frame")
    async def frame(run_id: str, request: Request, owner: str = Depends(current_user)):
        record = await get(request, owner, run_id)
        if record["state"] != "preview":
            raise HTTPException(409, "Preview unavailable")
        data = await _call("frame", owner=_owner(owner), id=run_id)
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError, binascii.Error) as exc:
            raise HTTPException(503, "Invalid preview frame") from exc
        if len(raw) > 1024 * 1024 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(503, "Invalid preview frame")
        if (await get(request, owner, run_id))["state"] != "preview":
            raise HTTPException(409, "Preview unavailable")
        return Response(raw, media_type="application/octet-stream", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.post("/runs/{run_id}/input")
    async def input_event(run_id: str, body: Input, request: Request, owner: str = Depends(current_user)):
        record = await get(request, owner, run_id)
        if record["state"] != "preview":
            raise HTTPException(409, "Preview unavailable")
        if not ((body.kind in {"keydown", "keyup"} and body.key in {"ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Enter", "Escape", " "} and body.x is None and body.y is None)
                or (body.kind == "click" and body.key is None and body.x is not None and body.y is not None)):
            raise HTTPException(400, "Unsupported input")
        await _call("input", owner=_owner(owner), id=run_id, event=body.model_dump(exclude_none=True))
        await context.reauthorize(request, owner)
        return _private({"accepted": True})

    return router
