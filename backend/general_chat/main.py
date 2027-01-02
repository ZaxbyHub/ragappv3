"""Standalone FastAPI entry point for the General Chat service."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import readiness as _readiness
from .auth import AuthorizationUnavailable, current_user, read_grant
from .boundary import ChatBoundary
from .config import settings
from .context import (
    attach_project,
    reauthorize,
    reauthorize_sync,
    request_store,
    saved_store,
    web_preference,
)
from .engine import InvalidPlan, NoPublicQuery, make_plan, preview_plan, run_turn
from .files import MAX_FILE_BYTES, MAX_FILES_PER_THREAD, save_attachment
from .inference_client import (
    InferenceUnauthorized,
    InferenceUnavailable,
    PlanLimitReached,
)
from .media_router import router as media_router
from .project_store import (
    MAX_BYTES,
    MAX_FILES,
    MAX_PROJECTS,
    MAX_REVISIONS,
    ProjectStore,
)
from .readiness import chat_ready, embedded, web_ready
from .run_router import (
    cancel_all_runs,
    cancel_expired_runs,
    cancel_project_runs,
    purge_deleted_runs,
    resume_runs,
    run_router,
)
from .segments import build_message_segments, stable_source_id
from .service_owner import service_owner
from .store import (
    MAX_MESSAGES_PER_THREAD,
    MAX_THREADS_PER_OWNER,
    ChatLimitError,
    GeneralStore,
)
from .turns import (
    TurnTrace,
    claim_failed_retry,
    continuation_context,
    failed_retry_scope,
    mark_turn_failed,
    prior_turn,
    recover_interrupted_turns,
    turn_fingerprint,
)
from .workspace_router import workspace_router

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 50_000
MAX_ANSWER_CHARS = 200_000
EXPIRY_SWEEP_SECONDS = 300
STREAM_BACKPRESSURE_SECONDS = 30

router = APIRouter(prefix="/api/general")


@dataclass
class _TurnSession:
    task: asyncio.Task[Any] | None = None
    cancelled: bool = False
    public: bool = False
    project_id: str | None = None
    awaiting_start: bool = False

    def cancel(self) -> None:
        if self.cancelled:
            return
        self.cancelled = True
        # Cancelling a task before its first instruction skips every finally
        # block. Let that producer release the accepted prompt without running
        # the model. A second stop must not cancel an in-progress rollback.
        if self.task is not None and not self.awaiting_start and not self.task.done():
            self.task.cancel()


_active_turns: dict[tuple[str, str], _TurnSession] = {}
_active_turns_lock = asyncio.Lock()
_deleting: set[tuple[str, str]] = set()
_pending_writes: dict[tuple[str, str], set[asyncio.Task]] = {}
_deleting_projects: set[tuple[str, str]] = set()
_blocking_web: set[str] = set()


async def _append(store: GeneralStore, owner: str, thread_id: str, *args,
                  publication: bool = False, publication_request: Request | None = None, **kwargs):
    # A cancelled asyncio waiter does not stop SQLite in the executor. Keep the
    # write independently visible until the actual thread has returned.
    key = (owner, thread_id)
    if key in _deleting:
        return False
    cancelled = threading.Event()
    if publication:
        def before_commit():
            if publication_request is not None:
                reauthorize_sync(publication_request, owner)
            # This check is the publication decision. A cancellation observed
            # before it rolls back the transaction; a later one cannot undo it.
            if cancelled.is_set():
                raise _PublicationCancelled()

        kwargs["before_commit"] = before_commit
    writes = _pending_writes.setdefault(key, set())
    task = asyncio.create_task(
        asyncio.to_thread(store.append_message, owner, thread_id, *args, **kwargs)
    )
    writes.add(task)

    def finished(done):
        writes.discard(done)
        if not writes:
            _pending_writes.pop(key, None)
        if not done.cancelled() and done.exception() is not None and not isinstance(
            done.exception(), (ChatLimitError, _PublicationCancelled, HTTPException, AuthorizationUnavailable)
        ):
            logger.error("General Chat message persistence failed")

    task.add_done_callback(finished)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not publication:
            # Other writes stay in the deletion drain after caller cancellation.
            raise
        cancelled.set()
        # The writer owns the transaction even after its waiter is cancelled.
        # Do not mark the turn failed until that transaction has rolled back.
        await _drain_cancelled_write(task)
        raise
    except ChatLimitError as exc:
        raise HTTPException(409, str(exc)) from exc


async def _drain_cancelled_write(task: asyncio.Task[Any]) -> None:
    """Keep the thread reservation until the pending transaction settles."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if not task.cancelled():
        # The caller will propagate its original cancellation, including if
        # the write raised before we reached the drain.
        task.exception()


class _PublicationCancelled(Exception):
    pass


@asynccontextmanager
async def _deletion(owner: str, thread_id: str):
    """Block new context reads for generation until cancellation and deletion finish."""
    key = (owner, thread_id)
    async with _active_turns_lock:
        if key in _deleting:
            raise HTTPException(409, "Deletion already in progress")
        _deleting.add(key)
    try:
        await _cancel_thread_turn(owner, thread_id)
        pending = tuple(_pending_writes.get(key, ()))
        if pending:
            await asyncio.gather(*(asyncio.shield(t) for t in pending), return_exceptions=True)
        yield
    finally:
        _deleting.discard(key)


async def _delete_record(operation, owner: str, thread_id: str, *args):
    async def delete():
        async with _deletion(owner, thread_id):
            return await asyncio.to_thread(operation, owner, thread_id, *args)

    # The same task owns exclusion from turn cancellation through the write
    # drain and SQLite commit, even if the requesting client disconnects.
    work = asyncio.create_task(delete())
    cancelled = False
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            cancelled = True
    result = work.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class ThreadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1, max_length=512)
    start_line: int = Field(alias="startLine", ge=1, le=1_000_000)
    end_line: int = Field(alias="endLine", ge=1, le=1_000_000)
    text: str = Field(min_length=1, max_length=50_000)


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    model: str = Field(min_length=1, max_length=200)
    project_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    selected_paths: list[str] | None = Field(default=None, max_length=100)
    selection: Selection | None = None
    timezone: str | None = Field(default=None, max_length=80)
    as_of: str | None = Field(default=None, max_length=40)

    def append_selection(self, context: list[dict[str, Any]], project_id: str | None) -> None:
        item = self.selection
        if item is None:
            return
        if not project_id or not self.project_revision or item.start_line > item.end_line:
            raise HTTPException(409, "Review your selection and linked project before sending.")
        # A draft selection is private input, separate from both the public
        # question and the committed project files. Never label it as saved.
        context.append({
            "name": f"Draft selection in {item.path}, lines {item.start_line}–{item.end_line}",
            "path": item.path, "source": "project_code", "text": item.text,
        })


class PlanRequest(ChatInput):
    mode: Literal["deep"]


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["auto", "off", "deep"]


class PreferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    web_off: bool


class TurnRequest(ChatInput):
    model: str | None = Field(default=None, min_length=1, max_length=200)
    mode: Literal["auto", "off", "deep"] | None = None
    plan: str = Field(default="", max_length=20_000)
    request_key: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{16,100}$")
    after_event: int = Field(default=0, ge=0, le=300_000)
    continue_from: int | None = Field(default=None, ge=1, le=9_223_372_036_854_775_807, strict=True)


def _store() -> GeneralStore:
    return saved_store()


def _validated_model(model: str) -> str:
    if model not in settings.models:
        raise HTTPException(status_code=400, detail="unsupported model")
    return model


async def _validated_request_model(model: str) -> str:
    if not embedded():
        return _validated_model(model)
    try:
        models = await _readiness.list_embedded_models()
    except InferenceUnauthorized as exc:
        raise HTTPException(status_code=401, detail="Reopen General Chat from Meridian") from exc
    except InferenceUnavailable as exc:
        raise HTTPException(status_code=503, detail="Chat unavailable") from exc
    if model not in models:
        raise HTTPException(status_code=400, detail="unsupported model")
    return model


def _grant_digest(request: Request) -> str:
    digest = getattr(request.state, "grant_digest", "")
    if not isinstance(digest, str):
        return ""
    return digest


def _donsetch_url(request: Request) -> str:
    return str(getattr(request.state, "donsetch_url", settings.donsetch_url) or "")


def _thread_or_404(
    store: GeneralStore, owner: str, thread_id: str
) -> dict[str, Any]:
    thread = store.get_thread(owner, thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="thread not found")
    return thread


def _nonblank_message(message: str) -> str:
    if not message.strip():
        raise HTTPException(status_code=422, detail="message must not be blank")
    return message


_CONTINUE_MESSAGE = "Continue the interrupted answer."


def _evidence_fingerprint(project_name: str, files: list[dict[str, str]]) -> str:
    digest = hashlib.sha256()
    for item in (project_name, *files):
        encoded = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return digest.hexdigest()


def _turn_scope(
    *, mode: str, model: str, project_revision: str | None,
    selected_paths: list[str] | None, timezone: str | None, as_of: str | None,
    has_selection: bool, project_name: str, files: list[dict[str, str]],
) -> dict[str, Any]:
    fields = {
        "mode": mode, "model": model, "project_revision": project_revision,
        "selected_paths": selected_paths, "timezone": timezone, "as_of": as_of,
    }
    return {
        **fields,
        "policy": turn_fingerprint(fields),
        "evidence": _evidence_fingerprint(project_name, files),
        "has_selection": has_selection,
    }


@router.get("/config")
async def get_config(
    request: Request,
    _owner: str = Depends(current_user),
) -> dict[str, Any]:
    endpoint = _donsetch_url(request)
    await _adopt_identity(request, _owner)
    try:
        models = await _readiness.list_embedded_models() if embedded() else list(settings.models)
    except (InferenceUnauthorized, InferenceUnavailable) as exc:
        raise HTTPException(status_code=503, detail="Chat unavailable") from exc
    result = {
        "models": models,
        "web_available": bool(endpoint) and (not embedded() or await web_ready(endpoint)),
        "preference_key": hashlib.sha256(f"general-mode:{_owner}".encode()).hexdigest(),
        "limits": {
            "threads": MAX_THREADS_PER_OWNER, "messages": MAX_MESSAGES_PER_THREAD,
            "attachments": MAX_FILES_PER_THREAD, "attachment_bytes": MAX_FILE_BYTES,
            "projects": MAX_PROJECTS, "files_per_project": MAX_FILES,
            "project_bytes": MAX_BYTES, "revisions_per_project": MAX_REVISIONS,
        },
    }
    remaining = getattr(request.state, "grant_remaining", None)
    if remaining is not None:
        result["grant_expires_in_seconds"] = remaining
    if await asyncio.to_thread(web_preference, _store(), _owner):
        result["web_off"] = True
    return result


async def _adopt_identity(request: Request, owner: str) -> None:
    if "." in owner:
        legacy_id, since = getattr(request.state, "legacy_identity", ("", 0))
        await asyncio.to_thread(_store().adopt_legacy, owner, legacy_id, since)


@router.post("/preferences")
async def change_web_preference(
    request: Request, body: PreferenceRequest, owner: str = Depends(current_user),
) -> dict[str, bool]:
    if owner in _blocking_web:
        raise HTTPException(409, "Web preference is being updated")
    _blocking_web.add(owner)
    try:
        if body.web_off:
            keys = [key for key, session in _active_turns.items() if key[0] == owner and session.public]
            await asyncio.gather(*(_cancel_thread_turn(*key) for key in keys))
        await reauthorize(request, owner)
        value = await asyncio.to_thread(web_preference, _store(), owner, body.web_off)
        return {"web_off": value}
    finally:
        _blocking_web.discard(owner)


@router.get("/threads")
async def list_threads(
    request: Request,
    owner: str = Depends(current_user),
) -> list[dict[str, Any]]:
    await _adopt_identity(request, owner)
    return await asyncio.to_thread(_store().list_threads, owner)


@router.post("/threads")
async def create_thread(
    request: Request,
    body: ThreadCreate | None = None,
    owner: str = Depends(current_user),
) -> dict[str, Any]:
    store = request_store(request)
    temporary = request.headers.get("x-general-temporary") == "1"
    try:
        row = await asyncio.to_thread(
            store.create_thread, owner, saved=not temporary,
            project_id=body.project_id if body else None,
        )
        return {**row, "saved": not temporary, "temporary": temporary,
                "project_id": body.project_id if body else None}
    except ChatLimitError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(404, "Project or session unavailable") from exc


@router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    request: Request,
    owner: str = Depends(current_user),
) -> dict[str, Any]:
    thread = await asyncio.to_thread(
        request_store(request).get_thread, owner, thread_id, include_ids=True,
        reconcile_key=request.headers.get("x-general-reconcile"),
    )
    if thread is None:
        raise HTTPException(status_code=404, detail="thread not found")
    thread.pop("_file_context", None)
    thread["temporary"] = request.headers.get("x-general-temporary") == "1"
    return thread


@router.post("/threads/{thread_id}/mode")
async def update_mode(
    thread_id: str, body: ModeRequest, request: Request, owner: str = Depends(current_user),
) -> dict[str, str]:
    store = request_store(request)
    if body.mode == "off":
        await _cancel_thread_turn(owner, thread_id)
    if not await asyncio.to_thread(store.set_mode, owner, thread_id, body.mode):
        raise HTTPException(404, "thread not found")
    return {"mode": body.mode}


@router.delete("/threads/{thread_id}")
async def delete_thread(
    thread_id: str,
    request: Request,
    owner: str = Depends(current_user),
) -> dict[str, bool]:
    deleted = await _delete_record(request_store(request).delete_thread, owner, thread_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="thread not found")
    return {"deleted": True}


@router.post("/threads/{thread_id}/files")
async def upload_file(
    thread_id: str,
    file: UploadFile,
    request: Request,
    owner: str = Depends(current_user),
) -> dict[str, int | str]:
    store = request_store(request)
    await asyncio.to_thread(_thread_or_404, store, owner, thread_id)
    return await save_attachment(
        store,
        owner,
        thread_id,
        file,
        parser_url=str(getattr(settings, "parser_url", None) or ""),
        check_access=lambda: reauthorize(request, owner),
    )


@router.delete("/threads/{thread_id}/files/{file_id}")
async def delete_file(
    thread_id: str,
    file_id: int,
    request: Request,
    owner: str = Depends(current_user),
) -> dict[str, bool]:
    store = request_store(request)
    await asyncio.to_thread(_thread_or_404, store, owner, thread_id)
    deleted = await _delete_record(store.delete_file, owner, thread_id, file_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="file not found")
    return {"deleted": True}


@router.post("/threads/{thread_id}/plan")
async def plan_thread(
    thread_id: str,
    body: PlanRequest,
    request: Request,
    owner: str = Depends(current_user),
) -> dict[str, Any]:
    message = _nonblank_message(body.message)
    model = await _validated_request_model(body.model)
    grant_digest = _grant_digest(request)
    key = (owner, thread_id)

    # Do not read a project snapshot while its thread is being removed.
    # Check again under the registration lock after the asynchronous read.
    async with _active_turns_lock:
        if key in _active_turns or key in _deleting:
            raise HTTPException(409, "Conversation is busy.")
    store = request_store(request)
    thread = await asyncio.to_thread(_thread_or_404, store, owner, thread_id)
    project_id = thread.get("project_id")

    async def generate():
        context, project_name = await asyncio.to_thread(
            attach_project, store, owner, thread, body.project_revision, body.selected_paths,
        )
        body.append_selection(context, project_id)
        files = [*thread["_file_context"], *context]
        result = await make_plan(
            deep=True,
            message=message,
            history=thread["messages"],
            files=files,
            project_name=project_name,
            model=model,
            model_url=settings.model_url,
            grant_digest=grant_digest,
            timezone=body.timezone,
            as_of=body.as_of,
        )
        return preview_plan(result, message, thread["messages"], files, project_name)

    async with _active_turns_lock:
        if key in _active_turns or key in _deleting or (owner, project_id) in _deleting_projects:
            raise HTTPException(409, "Thread is busy")
        if owner in _blocking_web or await asyncio.to_thread(web_preference, _store(), owner):
            raise HTTPException(409, "Web is off. Enable it before starting public research.")
        task = asyncio.create_task(generate())
        session = _TurnSession(task=task, project_id=project_id, public=True)
        _active_turns[key] = session
    try:
        plan = await task
        if session.cancelled:
            raise HTTPException(409, "Plan cancelled")
        return plan
    except InferenceUnauthorized as exc:
        raise HTTPException(status_code=401, detail="Reopen General Chat from Meridian") from exc
    except PlanLimitReached as exc:
        raise HTTPException(502, "The research planner reached its response limit. Try a shorter request.") from exc
    except NoPublicQuery as exc:
        raise HTTPException(
            422, "No search terms survived screening. Remove private details or rephrase the public question.",
        ) from exc
    except InvalidPlan as exc:
        raise HTTPException(502, "The planner did not return a usable research plan.") from exc
    except (ValueError, httpx.HTTPError) as exc:
        raise HTTPException(502, "The planner could not complete the plan") from exc
    except asyncio.CancelledError:
        if session.cancelled:
            raise HTTPException(409, "Plan cancelled") from None
        raise
    finally:
        if _active_turns.get(key) is session:
            _active_turns.pop(key, None)


def _event_line(event: dict[str, Any]) -> bytes:
    return (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )


async def _cancel_thread_turn(owner: str, thread_id: str) -> None:
    key = (owner, thread_id)
    async with _active_turns_lock:
        session = _active_turns.get(key)
        if session is None:
            return
        session.cancel()
        task = session.task
    if task is not None:
        await asyncio.gather(asyncio.shield(task), return_exceptions=True)


async def _produce_turn(
    key: tuple[str, str],
    session: _TurnSession,
    queue: asyncio.Queue[bytes],
    kwargs: dict[str, Any],
) -> None:
    terminal: bytes | None = None
    session.awaiting_start = False
    try:
        if session.cancelled:
            if kwargs.get("turn_key"):
                await asyncio.to_thread(
                    mark_turn_failed, kwargs["store"], *key, kwargs["turn_key"], kwargs["fingerprint"],
                )
            return
        async with aclosing(_turn_events(**kwargs)) as events:
            async for event in events:
                if json.loads(event).get("type") in {"done", "error", "incomplete"}:
                    terminal = event
                    continue
                # A disconnected ASGI consumer might never start iterating.
                # Don't leave the producer holding this thread indefinitely.
                async with asyncio.timeout(STREAM_BACKPRESSURE_SECONDS):
                    await queue.put(event)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.error("general chat turn stream failed")
        terminal = _event_line({"type": "error", "text": "The response could not be completed."})
    finally:
        async with _active_turns_lock:
            if _active_turns.get(key) is session:
                _active_turns.pop(key, None)
    if terminal is not None and not session.cancelled:
        with suppress(TimeoutError):
            async with asyncio.timeout(STREAM_BACKPRESSURE_SECONDS):
                await queue.put(terminal)


async def _queued_events(
    session: _TurnSession,
    queue: asyncio.Queue[bytes],
    task: asyncio.Task[None],
) -> AsyncIterator[bytes]:
    while not session.cancelled:
        if not queue.empty():
            event = queue.get_nowait()
        elif task.done():
            break
        else:
            get_event = asyncio.create_task(queue.get())
            try:
                done, _pending = await asyncio.wait(
                    {get_event, task}, return_when=asyncio.FIRST_COMPLETED
                )
                if get_event in done:
                    event = get_event.result()
                else:
                    continue
            finally:
                if not get_event.done():
                    get_event.cancel()
                await asyncio.gather(get_event, return_exceptions=True)
        if not session.cancelled:
            yield event


async def _turn_events(
    *,
    store: GeneralStore,
    owner: str,
    thread_id: str,
    message: str,
    model: str,
    mode: str,
    plan: str,
    history: list[dict[str, Any]],
    files: list[dict[str, str]],
    donsetch_url: str,
    project_name: str = "",
    grant_digest: str = "",
    request: Request | None = None,
    turn_key: str | None = None,
    fingerprint: str = "",
    timezone: str | None = None,
    as_of: str | None = None,
    continuing: bool = False,
) -> AsyncIterator[bytes]:
    answer_parts: list[str] = []
    sources: list[dict[str, Any]] = []
    queries: list[str] = []
    research_status: dict[str, Any] | None = None
    warnings: list[str] = []
    trace = TurnTrace(turn_key)
    completed = False
    incomplete_reason: str | None = None

    def emit(event: dict[str, Any]) -> bytes:
        return _event_line(trace.add(event))

    answer_size = 0
    iterator = run_turn(
        message=message,
        history=history,
        files=files,
        project_name=project_name,
        mode=mode,
        model=model,
        model_url=settings.model_url,
        donsetch_url="" if mode == "off" else donsetch_url,
        grant_digest=grant_digest,
        plan=plan,
        timezone=timezone,
        as_of=as_of,
        **({"continuing": True} if continuing else {}),
    )
    try:
        async for raw in iterator:
            if incomplete_reason is not None:
                yield emit({"type": "error", "text": "The response could not be completed."})
                return
            if not isinstance(raw, dict):
                continue
            event_type = raw.get("type")
            text = str(raw.get("text", ""))
            if event_type == "error":
                yield emit({"type": "error", "text": "The response could not be completed."})
                return
            if event_type == "incomplete":
                if raw.get("reason") != "length":
                    yield emit({"type": "error", "text": "The response could not be completed."})
                    return
                incomplete_reason = "length"
                continue
            if event_type in {"progress", "warning"}:
                if event_type == "warning" and text and len(warnings) < 8 and text[:2_000] not in warnings:
                    warnings.append(text[:2_000])
                yield emit({"type": event_type, "text": text[:2_000]})
            elif event_type == "research_status":
                status = {
                    "type": "research_status", "code": str(raw.get("code", ""))[:40],
                    "text": text[:500], "retryable": raw.get("retryable") is True,
                }
                for field in ("changed", "dropped"):
                    count = raw.get(field)
                    if type(count) is int and 0 <= count <= 100_000:
                        status[field] = count
                for field in ("since", "until"):
                    if isinstance(raw.get(field), str):
                        status[field] = raw[field][:10]
                research_status = status
                yield emit(status)
            elif event_type == "query":
                if len(queries) >= 24:
                    continue
                queries.append(text[:1_000])
                yield emit({"type": "query", "text": text[:1_000]})
            elif event_type == "source":
                try:
                    url = str(raw.get("url", ""))[:2_000]
                    parsed_url = urlsplit(url)
                    if (
                        parsed_url.scheme not in {"http", "https"}
                        or not parsed_url.hostname
                        or parsed_url.username is not None
                        or parsed_url.password is not None
                    ):
                        continue
                    source = {
                        "id": int(raw["id"]),
                        "title": str(raw.get("title", ""))[:500],
                        "url": url,
                    }
                    if not 1 <= source["id"] <= 64:
                        continue
                    for field in (
                        "publisher", "passage", "location", "content_digest", "retrieved_at",
                        "published_at", "updated_at", "event_date", "source_group",
                    ):
                        if isinstance(raw.get(field), str) and raw[field]:
                            source[field] = raw[field][:(3600 if field == "passage" else 256)]
                except (KeyError, TypeError, ValueError):
                    continue
                stable_id = stable_source_id(source)
                if stable_id is not None:
                    source["stable_id"] = stable_id
                if len(sources) < 64 and all(existing["id"] != source["id"] for existing in sources):
                    sources.append(source)
                    yield emit({"type": "source", **source})
            elif event_type == "delta":
                if not text:
                    continue
                if answer_size + len(text) > MAX_ANSWER_CHARS:
                    yield emit(
                        {"type": "error", "text": "The response exceeded its size limit."}
                    )
                    return
                answer_parts.append(text)
                answer_size += len(text)
                yield emit({"type": "delta", "text": text})
        answer = "".join(answer_parts)
        if not answer.strip():
            yield emit({"type": "error", "text": "No answer was returned. Please retry."})
            return
        if request is not None:
            await reauthorize(request, owner)
        saved_sources, segments = build_message_segments(answer, sources)
        incomplete_event = (
            emit({"type": "incomplete", "reason": "length"})
            if incomplete_reason == "length" else None
        )
        saved = await _append(
            store,
            owner,
            thread_id,
            "assistant",
            answer,
            sources=saved_sources,
            queries=queries,
            segments=segments,
            turn_key=turn_key,
            fingerprint=fingerprint,
            turn_trace=trace.entries,
            research_status=research_status,
            warnings=warnings,
            incomplete=incomplete_reason == "length",
            publication=True,
            publication_request=request,
        )
        if not saved:
            yield emit({"type": "error", "text": "Thread is no longer available."})
            return
        completed = True
        if incomplete_event is not None:
            yield incomplete_event
            return
        # Legacy clients without a replay key expect the bare terminal frame.
        done: dict[str, Any] = {"type": "done"}
        if turn_key and segments is not None:
            done["segments"] = segments
        yield emit(done)
    except asyncio.CancelledError:
        raise
    except AuthorizationUnavailable:
        yield emit({"type": "error", "code": "authorization_unavailable", "text": "Sign-in unavailable."})
    except (InferenceUnauthorized, HTTPException) as exc:
        if isinstance(exc, HTTPException) and exc.status_code not in (401, 403):
            yield emit({"type": "error", "text": "Could not save the response."})
        else:
            yield emit({"type": "error", "code": "access_revoked", "text": "Sign-in required."})
    except Exception:
        logger.error("general chat turn failed")
        yield emit({"type": "error", "text": "The response could not be completed."})
    finally:
        if not completed and turn_key:
            try:
                await asyncio.to_thread(mark_turn_failed, store, owner, thread_id, turn_key, fingerprint)
            except Exception:
                logger.error("General Chat failed-turn state could not be updated")
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()


class _TurnResponse(StreamingResponse):
    def __init__(self, key, session, queue, task):
        self._key = key
        self._session = session
        self._producer = task
        super().__init__(
            _queued_events(session, queue, task),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def __call__(self, scope, receive, send):
        try:
            async with aclosing(self.body_iterator):
                await super().__call__(scope, receive, send)
        finally:
            # A blocked response.start may be cancelled even before the
            # producer's first step. Wait for its ledger cleanup in either case.
            if not self._producer.done():
                self._session.cancel()
            await _drain_cancelled_write(self._producer)
            async with _active_turns_lock:
                if _active_turns.get(self._key) is self._session:
                    _active_turns.pop(self._key, None)


@router.post("/threads/{thread_id}/turn")
async def turn_thread(
    thread_id: str,
    body: TurnRequest,
    request: Request,
    owner: str = Depends(current_user),
) -> StreamingResponse:
    message = _nonblank_message(body.message)
    if body.after_event and not body.request_key:
        raise HTTPException(422, "A response position requires a request key.")
    continuing = body.continue_from is not None
    if continuing:
        if not body.request_key:
            raise HTTPException(422, "A continuation requires a request key.")
        if message != _CONTINUE_MESSAGE:
            raise HTTPException(422, "Use the Continue control to resume an interrupted answer.")
        if body.mode not in (None, "off") or body.model is not None or body.plan:
            raise HTTPException(422, "Continue uses the saved answer scope.")
        if any(value is not None for value in (
            body.project_revision, body.selected_paths, body.timezone, body.as_of,
        )):
            raise HTTPException(422, "Continue uses the saved answer scope.")
    elif body.model is None or body.mode is None:
        raise HTTPException(422, "A model and mode are required.")
    store = request_store(request)
    thread = await asyncio.to_thread(store.get_thread, owner, thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="thread not found")
    key = (owner, thread_id)
    project_id = thread.get("project_id")
    session = _TurnSession(public=bool(body.mode != "off") and not continuing, project_id=project_id)
    async with _active_turns_lock:
        if key in _deleting or (owner, project_id) in _deleting_projects:
            raise HTTPException(status_code=409, detail="Conversation unavailable during deletion.")
        if key in _active_turns:
            raise HTTPException(status_code=409, detail={"code": "turn_active"})
        _active_turns[key] = session
    accepted = False
    try:
        fingerprint_fields = body.model_dump(exclude={"after_event"})
        if body.continue_from is None:
            fingerprint_fields.pop("continue_from", None)
        fingerprint = turn_fingerprint(fingerprint_fields)
        if body.request_key:
            previous = await asyncio.to_thread(
                prior_turn, store, owner, thread_id, body.request_key, fingerprint, body.after_event,
            )
            if previous is not None:
                async def replay():
                    for event in previous:
                        yield _event_line(event)

                await reauthorize(request, owner)
                _active_turns.pop(key, None)
                return StreamingResponse(replay(), media_type="application/x-ndjson",
                                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        if session.public and (
            owner in _blocking_web or await asyncio.to_thread(web_preference, _store(), owner)
        ):
            raise HTTPException(409, "Web is off. Enable it before starting public research.")
        retry_scope = None
        source_scope = None
        if continuing:
            retry_scope = await asyncio.to_thread(
                failed_retry_scope, store, owner, thread_id, body.request_key, fingerprint,
            )
            if retry_scope is not None:
                source_scope = retry_scope
            else:
                source = await asyncio.to_thread(
                    continuation_context, store, owner, thread_id, body.continue_from,
                )
                if source["request_key"] == body.request_key:
                    raise HTTPException(409, "Continue needs a new request key.")
                source_scope = source["scope"]
            if not isinstance(source_scope, dict) or any(
                field not in source_scope
                for field in ("mode", "model", "project_revision", "selected_paths", "timezone", "as_of", "policy", "evidence", "has_selection")
            ):
                raise HTTPException(409, "That interrupted answer has no saved continuation scope.")
            if source_scope["has_selection"] is not (body.selection is not None):
                if source_scope["has_selection"] is True:
                    raise HTTPException(409, "Select the original draft text in the linked project to continue.")
                raise HTTPException(409, "This answer did not use a draft selection.")
            if source_scope["mode"] not in ("auto", "off", "deep") or not isinstance(source_scope["model"], str):
                raise HTTPException(409, "That interrupted answer has invalid continuation settings.")
            mode = source_scope["mode"]
            requested_model = source_scope["model"]
            project_revision = source_scope["project_revision"]
            selected_paths = source_scope["selected_paths"]
            timezone = source_scope["timezone"]
            as_of = source_scope["as_of"]
        else:
            mode = body.mode
            requested_model = body.model
            project_revision = body.project_revision
            selected_paths = body.selected_paths
            timezone = body.timezone
            as_of = body.as_of
        model = await _validated_request_model(requested_model)
        context, project_name = await asyncio.to_thread(
            attach_project, store, owner, thread, project_revision, selected_paths,
        )
        # The user can re-supply a private draft after reload. Never accept
        # a project revision or file list from a continuation. Only the hash
        # of the original evidence (including the exact selection) was saved.
        scoped_input = body.model_copy(update={"project_revision": project_revision}) if continuing else body
        scoped_input.append_selection(context, project_id)
        files = [*thread.get("_file_context", []), *context]
        computed_scope = _turn_scope(
            mode=mode,
            model=model,
            project_revision=project_revision,
            selected_paths=selected_paths,
            timezone=timezone,
            as_of=as_of,
            has_selection=body.selection is not None,
            project_name=project_name,
            files=files,
        )
        scope = computed_scope
        if continuing:
            if source_scope is None or source_scope != computed_scope:
                if body.selection is not None:
                    raise HTTPException(409, "The selection or project changed. Select the original draft text to continue.")
                raise HTTPException(409, "The interrupted answer's evidence or settings changed.")
            scope = source_scope
        if session.cancelled:
            raise HTTPException(409, "Request cancelled")
        await reauthorize(request, owner)

        async def accept_prompt() -> None:
            nonlocal accepted
            if body.request_key:
                retry = await asyncio.to_thread(
                    claim_failed_retry, store, owner, thread_id, body.request_key, fingerprint, scope,
                )
                accepted = retry is not None
            if not accepted and not session.cancelled:
                accepted = await _append(
                    store,
                    owner,
                    thread_id,
                    "user",
                    message,
                    mode=None if continuing else mode,
                    turn_key=body.request_key,
                    fingerprint=fingerprint,
                    turn_scope=scope,
                    continuation_from=body.continue_from,
                    publication=True,
                    publication_request=request,
                )

        # The worker may commit after the request is cancelled. Resolve both
        # a retry claim and a new prompt before deciding whether to mark it failed.
        acceptance = asyncio.create_task(accept_prompt())
        try:
            await asyncio.shield(acceptance)
        except asyncio.CancelledError:
            session.cancelled = True
            await _drain_cancelled_write(acceptance)
            raise
        if session.cancelled:
            raise HTTPException(409, "Request cancelled")
        if not accepted:
            raise HTTPException(status_code=404, detail="thread not found")

        updated = await asyncio.to_thread(store.get_thread, owner, thread_id)
        if updated is None or session.cancelled:
            raise HTTPException(status_code=404, detail="thread not found")
        if project_id != updated.get("project_id"):
            raise HTTPException(409, "Project link changed. Review the selection and retry.")
        messages = updated.get("messages", [])
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
        kwargs = {
            "request": request,
            "turn_key": body.request_key,
            "fingerprint": fingerprint,
            "timezone": timezone,
            "as_of": as_of,
            "store": store,
            "owner": owner,
            "thread_id": thread_id,
            "message": message,
            "model": model,
            "mode": "off" if continuing else mode,
            "plan": "" if continuing else body.plan,
            "continuing": continuing,
            "history": messages[:-1],
            "files": files,
            "project_name": project_name,
            "donsetch_url": _donsetch_url(request),
            "grant_digest": _grant_digest(request),
        }
        session.awaiting_start = True
        task = asyncio.create_task(_produce_turn(key, session, queue, kwargs))
        session.task = task
    except BaseException:
        async def release_prompt() -> None:
            try:
                if accepted and body.request_key:
                    await asyncio.to_thread(mark_turn_failed, store, owner, thread_id, body.request_key, fingerprint)
            except Exception:
                logger.error("General Chat failed-turn state could not be updated")
            finally:
                async with _active_turns_lock:
                    if _active_turns.get(key) is session:
                        _active_turns.pop(key, None)

        # Disconnect and Web off can arrive independently, even during cleanup.
        await _drain_cancelled_write(asyncio.create_task(release_prompt()))
        raise
    return _TurnResponse(key, session, queue, task)


async def _expire_threads_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_store().purge_expired)
            await asyncio.to_thread(_expire_temporary_sessions)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("general chat expiry sweep failed")
        await asyncio.sleep(EXPIRY_SWEEP_SECONDS)


def _expire_temporary_sessions() -> None:
    for session in GeneralStore.list_temporary_sessions():
        try:
            valid = read_grant(bytes.fromhex(session)) is not None
        except (ValueError, OSError):
            valid = False
        if not valid:
            GeneralStore.expire_session(session)


@asynccontextmanager
async def _before_project_delete(owner: str, project_id: str):
    key = (owner, project_id)
    if key in _deleting_projects:
        raise HTTPException(409, "Project deletion is in progress")
    _deleting_projects.add(key)
    try:
        async with AsyncExitStack() as stack:
            await cancel_project_runs(owner, project_id)
            threads = await asyncio.to_thread(ProjectStore(_store()).project_thread_ids, owner, project_id)
            for thread_id in threads:
                await stack.enter_async_context(_deletion(owner, thread_id))
            yield
    finally:
        _deleting_projects.discard(key)


async def _recover_runs() -> bool:
    try:
        await cancel_all_runs()
        await resume_runs()
    except HTTPException:
        logger.error("General Chat execution disabled until previous job cleanup is verified")
        return False
    return True


RUN_GRANT_REVIEW_SECONDS = 5


async def _review_run_grants(*, recovering: bool = False) -> None:
    while True:
        try:
            if recovering:
                recovering = not await _recover_runs()
            else:
                await cancel_expired_runs()
        except Exception:
            logger.error("General Chat job cancellation awaiting verified cleanup")
        try:
            await purge_deleted_runs()
        except Exception:
            logger.error("General Chat job history deletion awaiting verified cleanup")
        await asyncio.sleep(RUN_GRANT_REVIEW_SECONDS)


def _recover_saved_work(store: GeneralStore) -> None:
    store.replay_deletions()
    recover_interrupted_turns(store)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    store = _store()
    # Temporary sessions and in-flight admissions belong to one worker. Never
    # run restart recovery against another worker's active requests.
    with service_owner(store):
        recovery = asyncio.create_task(asyncio.to_thread(_recover_saved_work, store))
        try:
            await asyncio.shield(recovery)
        except asyncio.CancelledError:
            await _drain_cancelled_write(recovery)
            raise
        async with _running_service():
            yield


@asynccontextmanager
async def _running_service() -> AsyncIterator[None]:
    recovered = await _recover_runs()
    expiry_task = asyncio.create_task(_expire_threads_loop())
    run_task = asyncio.create_task(_review_run_grants(recovering=not recovered))
    try:
        yield
    finally:
        expiry_task.cancel()
        run_task.cancel()
        await asyncio.gather(run_task, return_exceptions=True)
        with suppress(asyncio.CancelledError):
            await expiry_task
        for session in GeneralStore.list_temporary_sessions():
            GeneralStore.expire_session(session)
        await cancel_all_runs()


app = FastAPI(
    title="General Chat",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.add_middleware(ChatBoundary)


@app.exception_handler(AuthorizationUnavailable)
async def authorization_unavailable(_request: Request, _exc: AuthorizationUnavailable):
    return JSONResponse({"detail": "Sign-in unavailable", "code": "authorization_unavailable"}, 503)


router.include_router(workspace_router(
    _store, current_user, reauthorize, _delete_record, _before_project_delete,
))
router.include_router(media_router)
router.include_router(run_router(validate_model=_validated_request_model))
app.include_router(router)
app.mount(
    "/assets",
    StaticFiles(directory=Path(settings.static_dir) / "assets", check_dir=False),
    name="general-assets",
)


@app.get("/ready", include_in_schema=False)
async def readiness():
    from fastapi.responses import PlainTextResponse

    if not embedded() or not await chat_ready():
        raise HTTPException(503, "Chat unavailable")
    return PlainTextResponse("1" if await web_ready() else "0")


@app.get("/", include_in_schema=False)
async def general_chat_frontend() -> FileResponse:
    path = Path(settings.static_dir) / "general.html"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="General Chat bundle not found")
    return FileResponse(path, media_type="text/html")
