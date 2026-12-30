"""Private workspace endpoints. Identity comes only from the scoped grant."""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import zipfile
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .context import request_store
from .project_store import MAX_BYTES, AttachmentNotFound, ProjectStore, RevisionConflict
from .store import ChatLimitError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectCreate(StrictModel):
    name: str = Field(min_length=1, max_length=200)


class FileInput(StrictModel):
    path: str = Field(min_length=1, max_length=512)
    media_type: str = Field(default="application/octet-stream", max_length=255)
    content_base64: str = Field(max_length=MAX_BYTES * 2)


class RevisionInput(StrictModel):
    expected_head: str = Field(min_length=1, max_length=64)
    request_key: str = Field(min_length=1, max_length=200)
    instructions: str = Field(default="", max_length=100_000)
    files: list[FileInput] = Field(default_factory=list, max_length=100)
    selected_paths: list[str] = Field(default_factory=list, max_length=100)


class RestoreInput(StrictModel):
    expected_head: str = Field(min_length=1, max_length=64)
    request_key: str = Field(min_length=1, max_length=200)
    revision_id: str = Field(min_length=1, max_length=64)


class ThreadDetails(StrictModel):
    title: str | None = Field(default=None, max_length=200)
    pinned: bool | None = None


class BranchInput(StrictModel):
    through_message_id: int | None = Field(default=None, ge=0)
    request_key: str | None = Field(default=None, min_length=1, max_length=200)


class ProjectLink(StrictModel):
    project_id: str | None = Field(default=None, max_length=64)


class AttachmentImport(StrictModel):
    expected_head: str = Field(min_length=1, max_length=64)
    request_key: str = Field(min_length=1, max_length=200)
    thread_id: str = Field(min_length=1, max_length=64)
    file_id: int = Field(gt=0)
    path: str = Field(min_length=1, max_length=512)
    selected: bool = False


class ExportSelection(StrictModel):
    paths: list[str] = Field(max_length=100)


@asynccontextmanager
async def _no_guard():
    yield


async def _blocking(function, *args, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Keep surrounding leases held until the worker has stopped writing.
        await task
        raise


def _archive(snapshot: dict[str, Any], paths: list[str] | None = None) -> bytes:
    available = {item["path"] for item in snapshot["files"]}
    if paths is not None and (len(paths) != len(set(paths)) or not set(paths) <= available):
        raise ValueError("export path not found")
    selected = available if paths is None else set(paths)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in snapshot["files"]:
            if item["path"] in selected:
                archive.writestr(item["path"], item["content"])
        metadata = {key: snapshot[key] for key in ("project_id", "revision_id", "parent", "manifest_digest")}
        metadata["files"] = [
            {key: item[key] for key in ("path", "media_type", "size", "sha256")}
            for item in snapshot["files"] if item["path"] in selected
        ]
        metadata["exported_paths"] = sorted(selected)
        archive.writestr("__meridian_manifest__.json", json.dumps(metadata, ensure_ascii=False, sort_keys=True))
    return output.getvalue()


def _snapshot_json(snapshot: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in snapshot.items() if key != "owner"}
    result["files"] = [
        {**{key: value for key, value in item.items() if key != "content"},
         "content_base64": base64.b64encode(item["content"]).decode("ascii")}
        for item in snapshot["files"]
    ]
    return result


def _decode_files(files: list[FileInput]) -> list[dict[str, Any]]:
    return [{"path": item.path, "media_type": item.media_type,
             "content": base64.b64decode(item.content_base64, validate=True)} for item in files]


def _private(content: Any) -> JSONResponse:
    return JSONResponse(content, headers={"Cache-Control": "no-store"})


def _fail(exc: ValueError) -> HTTPException:
    if isinstance(exc, RevisionConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ChatLimitError):
        return HTTPException(status_code=413, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def workspace_router(get_store, current_user, reauthorize, delete_record, before_delete=None) -> APIRouter:
    router = APIRouter()

    @router.get("/projects")
    async def list_projects(owner: str = Depends(current_user)):
        return _private(await _blocking(ProjectStore(get_store()).list, owner))

    @router.post("/projects")
    async def create_project(body: ProjectCreate, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        try:
            return _private(await _blocking(ProjectStore(get_store()).create, owner, body.name))
        except ValueError as exc:
            raise _fail(exc) from exc

    @router.get("/projects/{project_id}")
    async def get_project(project_id: str, request: Request, owner: str = Depends(current_user)):
        snapshot = await _blocking(ProjectStore(get_store()).get_project_revision, owner, project_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="project not found")
        result = await _blocking(_private, await _blocking(_snapshot_json, snapshot))
        await reauthorize(request, owner)
        return result

    @router.get("/projects/{project_id}/revisions/{revision_id}")
    async def get_revision(project_id: str, revision_id: str, request: Request, owner: str = Depends(current_user)):
        snapshot = await _blocking(ProjectStore(get_store()).get_project_revision, owner, project_id, revision_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="revision not found")
        result = await _blocking(_private, await _blocking(_snapshot_json, snapshot))
        await reauthorize(request, owner)
        return result

    @router.get("/projects/{project_id}/revisions")
    async def list_revisions(project_id: str, owner: str = Depends(current_user)):
        revisions = await _blocking(ProjectStore(get_store()).revisions, owner, project_id)
        if revisions is None:
            raise HTTPException(status_code=404, detail="project not found")
        return _private(revisions)

    @router.get("/projects/{project_id}/export")
    async def export_project(project_id: str, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        snapshot = await _blocking(ProjectStore(get_store()).get_project_revision, owner, project_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="project not found")
        content = await _blocking(_archive, snapshot)
        await reauthorize(request, owner)
        return Response(content, media_type="application/zip", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "attachment; filename=project.zip"})

    @router.post("/projects/{project_id}/export")
    async def export_selected(project_id: str, body: ExportSelection, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        snapshot = await _blocking(ProjectStore(get_store()).get_project_revision, owner, project_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="project not found")
        try:
            content = await _blocking(_archive, snapshot, body.paths)
        except ValueError as exc:
            raise _fail(exc) from exc
        await reauthorize(request, owner)
        return Response(content, media_type="application/zip", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "attachment; filename=project.zip"})

    @router.post("/projects/{project_id}/revisions")
    async def commit(project_id: str, body: RevisionInput, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        try:
            files = await _blocking(_decode_files, body.files)
            await reauthorize(request, owner)
            revision = await _blocking(ProjectStore(get_store()).commit, owner, project_id, body.expected_head, body.request_key, body.instructions, files, body.selected_paths)
        except (ValueError, binascii.Error) as exc:
            raise _fail(exc) from exc
        if revision is None:
            raise HTTPException(status_code=404, detail="project not found")
        return _private({"revision_id": revision})

    @router.post("/projects/{project_id}/restore")
    async def restore(project_id: str, body: RestoreInput, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        projects = ProjectStore(get_store())
        snapshot = await _blocking(projects.get_project_revision, owner, project_id, body.revision_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="revision not found")
        try:
            await reauthorize(request, owner)
            revision = await _blocking(projects.commit, owner, project_id, body.expected_head, body.request_key, snapshot["instructions"], snapshot["files"], snapshot["selected_paths"])
        except ValueError as exc:
            raise _fail(exc) from exc
        if revision is None:
            raise HTTPException(status_code=404, detail="project not found")
        return _private({"revision_id": revision})

    @router.post("/projects/{project_id}/import-attachment")
    async def import_attachment(project_id: str, body: AttachmentImport, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        try:
            revision = await _blocking(ProjectStore(get_store()).import_attachment, owner, project_id, body.expected_head, body.request_key, body.thread_id, body.file_id, body.path, body.selected)
        except AttachmentNotFound as exc:
            raise HTTPException(status_code=404, detail="attachment not found") from exc
        except ValueError as exc:
            raise _fail(exc) from exc
        if revision is None:
            raise HTTPException(status_code=404, detail="project not found")
        return _private({"revision_id": revision})

    @router.delete("/projects/{project_id}")
    async def delete_project(project_id: str, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        projects = ProjectStore(get_store())
        if await _blocking(projects.get_project_revision, owner, project_id) is None:
            raise HTTPException(status_code=404, detail="project not found")
        async with before_delete(owner, project_id) if before_delete is not None else _no_guard():
            await reauthorize(request, owner)
            try:
                if not await _blocking(projects.delete, owner, project_id):
                    raise HTTPException(status_code=404, detail="project not found")
            except ValueError as exc:
                raise _fail(exc) from exc
        return _private({"deleted": True})

    @router.post("/threads/{thread_id}/save")
    async def save_thread(thread_id: str, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        if not await _blocking(get_store().update_thread, owner, thread_id, save=True):
            raise HTTPException(status_code=404, detail="thread not found")
        return _private({"saved": True})

    @router.post("/threads/{thread_id}/details")
    async def update_thread(thread_id: str, body: ThreadDetails, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        try:
            found = await _blocking(get_store().update_thread, owner, thread_id, title=body.title, pinned=body.pinned)
        except ValueError as exc:
            raise _fail(exc) from exc
        if not found:
            raise HTTPException(status_code=404, detail="thread not found")
        return _private({"updated": True})

    @router.post("/threads/{thread_id}/branch")
    async def branch_thread(thread_id: str, body: BranchInput, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        try:
            thread = await _blocking(get_store().branch_thread, owner, thread_id, through_message_id=body.through_message_id, request_key=body.request_key)
        except ValueError as exc:
            raise _fail(exc) from exc
        if thread is None:
            raise HTTPException(status_code=404, detail="thread not found")
        return _private(thread)

    @router.post("/threads/{thread_id}/project")
    async def link_project(thread_id: str, body: ProjectLink, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        if not await _blocking(get_store().link_project, owner, thread_id, body.project_id):
            raise HTTPException(status_code=404, detail="thread or project not found")
        return _private({"updated": True})

    @router.get("/threads/{thread_id}/export")
    async def export_thread(thread_id: str, request: Request, owner: str = Depends(current_user)):
        thread = await _blocking(request_store(request).get_thread, owner, thread_id, include_ids=True)
        if thread is None:
            raise HTTPException(status_code=404, detail="thread not found")
        thread.pop("_file_context", None)
        await reauthorize(request, owner)
        return _private(thread)

    @router.get("/threads/{thread_id}/attachments/{file_id}/download")
    async def download(thread_id: str, file_id: int, request: Request, owner: str = Depends(current_user)):
        await reauthorize(request, owner)
        result = await _blocking(request_store(request).get_original_file, owner, thread_id, file_id)
        if result is None:
            raise HTTPException(status_code=404, detail="file not found")
        await reauthorize(request, owner)
        name, _, content = result
        return Response(content, media_type="application/octet-stream", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe="")})

    return router
