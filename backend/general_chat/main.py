"""Standalone FastAPI entry point for the General Chat service."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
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
from .auth import AuthorizationUnavailable, current_user
from .boundary import ChatBoundary
from .config import settings
from .engine import make_plan, run_turn
from .files import save_attachment
from .inference_client import InferenceUnauthorized, InferenceUnavailable
from .readiness import chat_ready, embedded, web_ready
from .store import ChatLimitError, GeneralStore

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


_active_turns: dict[tuple[str, str], _TurnSession] = {}
_active_turns_lock = asyncio.Lock()
_deleting: set[tuple[str, str]] = set()
_pending_writes: dict[tuple[str, str], set[asyncio.Task]] = {}


async def _append(store: GeneralStore, owner: str, thread_id: str, *args, **kwargs):
    # A cancelled asyncio waiter does not stop SQLite in the executor. Keep the
    # write independently visible until the actual thread has returned.
    key = (owner, thread_id)
    if key in _deleting:
        return False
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
            done.exception(), ChatLimitError
        ):
            logger.error("General Chat message persistence failed")

    task.add_done_callback(finished)
    try:
        return await asyncio.shield(task)
    except ChatLimitError as exc:
        raise HTTPException(409, str(exc)) from exc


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


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    model: str = Field(min_length=1, max_length=200)
    mode: Literal["deep"]


class ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["auto", "off", "deep"]


class TurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    model: str = Field(min_length=1, max_length=200)
    mode: Literal["auto", "off", "deep"]
    plan: str = Field(default="", max_length=20_000)


def _store() -> GeneralStore:
    return GeneralStore(Path(settings.data_dir))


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


@router.get("/config")
async def get_config(
    request: Request,
    _owner: str = Depends(current_user),
) -> dict[str, Any]:
    endpoint = _donsetch_url(request)
    try:
        models = await _readiness.list_embedded_models() if embedded() else list(settings.models)
    except (InferenceUnauthorized, InferenceUnavailable) as exc:
        raise HTTPException(status_code=503, detail="Chat unavailable") from exc
    return {
        "models": models,
        "web_available": bool(endpoint) and (not embedded() or await web_ready(endpoint)),
        "preference_key": hashlib.sha256(f"general-mode:{_owner}".encode()).hexdigest(),
    }


@router.get("/threads")
async def list_threads(
    owner: str = Depends(current_user),
) -> list[dict[str, Any]]:
    return await asyncio.to_thread(_store().list_threads, owner)


@router.post("/threads")
async def create_thread(
    owner: str = Depends(current_user),
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_store().create_thread, owner)
    except ChatLimitError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    owner: str = Depends(current_user),
) -> dict[str, Any]:
    thread = await asyncio.to_thread(_store().get_thread, owner, thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="thread not found")
    thread.pop("_file_context", None)
    return thread


@router.post("/threads/{thread_id}/mode")
async def update_mode(
    thread_id: str, body: ModeRequest, owner: str = Depends(current_user),
) -> dict[str, str]:
    if not await asyncio.to_thread(_store().set_mode, owner, thread_id, body.mode):
        raise HTTPException(404, "thread not found")
    return {"mode": body.mode}


@router.delete("/threads/{thread_id}")
async def delete_thread(
    thread_id: str,
    owner: str = Depends(current_user),
) -> dict[str, bool]:
    deleted = await _delete_record(_store().delete_thread, owner, thread_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="thread not found")
    return {"deleted": True}


@router.post("/threads/{thread_id}/files")
async def upload_file(
    thread_id: str,
    file: UploadFile,
    owner: str = Depends(current_user),
) -> dict[str, int | str]:
    store = _store()
    await asyncio.to_thread(_thread_or_404, store, owner, thread_id)
    return await save_attachment(
        store,
        owner,
        thread_id,
        file,
        parser_url=str(getattr(settings, "parser_url", None) or ""),
    )


@router.delete("/threads/{thread_id}/files/{file_id}")
async def delete_file(
    thread_id: str,
    file_id: int,
    owner: str = Depends(current_user),
) -> dict[str, bool]:
    store = _store()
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
) -> dict[str, str]:
    message = _nonblank_message(body.message)
    model = await _validated_request_model(body.model)
    grant_digest = _grant_digest(request)
    key = (owner, thread_id)

    async def generate():
        thread = await asyncio.to_thread(_thread_or_404, _store(), owner, thread_id)
        return await make_plan(
            deep=True,
            message=message,
            history=thread["messages"],
            files=thread["_file_context"],
            model=model,
            model_url=settings.model_url,
            grant_digest=grant_digest,
        )

    async with _active_turns_lock:
        if key in _active_turns or key in _deleting:
            raise HTTPException(409, "Thread is busy")
        task = asyncio.create_task(generate())
        session = _TurnSession(task=task)
        _active_turns[key] = session
    try:
        plan = await task
        if session.cancelled:
            raise HTTPException(409, "Plan cancelled")
        return {"plan": str(plan)}
    except InferenceUnauthorized as exc:
        raise HTTPException(status_code=401, detail="Reopen General Chat from Meridian") from exc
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
        session.cancelled = True
        task = session.task
        if task is not None and not task.done():
            task.cancel()
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


async def _produce_turn(
    key: tuple[str, str],
    session: _TurnSession,
    queue: asyncio.Queue[bytes],
    kwargs: dict[str, Any],
) -> None:
    try:
        async with aclosing(_turn_events(**kwargs)) as events:
            async for event in events:
                # A disconnected ASGI consumer might never start iterating.
                # Don't leave the producer holding this thread indefinitely.
                async with asyncio.timeout(STREAM_BACKPRESSURE_SECONDS):
                    await queue.put(event)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.error("general chat turn stream failed")
        with suppress(asyncio.QueueFull):
            queue.put_nowait(
                _event_line({"type": "error", "text": "The response could not be completed."})
            )
    finally:
        async with _active_turns_lock:
            if _active_turns.get(key) is session:
                _active_turns.pop(key, None)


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
    grant_digest: str = "",
) -> AsyncIterator[bytes]:
    answer_parts: list[str] = []
    sources: list[dict[str, Any]] = []
    queries: list[str] = []
    answer_size = 0
    iterator = run_turn(
        message=message,
        history=history,
        files=files,
        mode=mode,
        model=model,
        model_url=settings.model_url,
        donsetch_url="" if mode == "off" else donsetch_url,
        grant_digest=grant_digest,
        plan=plan,
    )
    try:
        async for raw in iterator:
            if not isinstance(raw, dict):
                continue
            event_type = raw.get("type")
            text = str(raw.get("text", ""))
            if event_type == "error":
                yield _event_line({"type": "error", "text": "The response could not be completed."})
                return
            if event_type in {"progress", "warning"}:
                yield _event_line({"type": event_type, "text": text[:2_000]})
            elif event_type == "query":
                if len(queries) < 24:
                    queries.append(text[:1_000])
                yield _event_line({"type": "query", "text": text[:1_000]})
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
                except (KeyError, TypeError, ValueError):
                    continue
                if len(sources) < 64 and source not in sources:
                    sources.append(source)
                    yield _event_line({"type": "source", **source})
            elif event_type == "delta":
                if not text:
                    continue
                if answer_size + len(text) > MAX_ANSWER_CHARS:
                    yield _event_line(
                        {"type": "error", "text": "The response exceeded its size limit."}
                    )
                    return
                answer_parts.append(text)
                answer_size += len(text)
                yield _event_line({"type": "delta", "text": text})
        answer = "".join(answer_parts)
        if not answer.strip():
            yield _event_line({"type": "error", "text": "No answer was returned. Please retry."})
            return
        saved = await _append(
            store,
            owner,
            thread_id,
            "assistant",
            answer,
            sources=sources,
            queries=queries,
        )
        if not saved:
            yield _event_line({"type": "error", "text": "Thread is no longer available."})
            return
        yield _event_line({"type": "done"})
    except asyncio.CancelledError:
        raise
    except InferenceUnauthorized:
        yield _event_line({"type": "error", "code": "access_revoked", "text": "Sign-in required."})
    except Exception:
        logger.error("general chat turn failed")
        yield _event_line({"type": "error", "text": "The response could not be completed."})
    finally:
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
            # A blocked response.start can be cancelled before the first
            # iteration. Closing an unstarted generator runs no finally block.
            if not self._producer.done():
                self._producer.cancel()
            await asyncio.gather(self._producer, return_exceptions=True)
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
    model = await _validated_request_model(body.model)
    store = _store()
    thread = await asyncio.to_thread(_store().get_thread, owner, thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="thread not found")
    key = (owner, thread_id)
    session = _TurnSession()
    async with _active_turns_lock:
        if key in _active_turns or key in _deleting:
            raise HTTPException(status_code=409, detail="thread already has an active turn")
        _active_turns[key] = session
    try:
        added = await _append(
            store,
            owner,
            thread_id,
            "user",
            message,
            mode=body.mode,
        )
        if not added or session.cancelled:
            raise HTTPException(status_code=404, detail="thread not found")

        updated = await asyncio.to_thread(store.get_thread, owner, thread_id)
        if updated is None or session.cancelled:
            raise HTTPException(status_code=404, detail="thread not found")
        files = updated.pop("_file_context", [])
        messages = updated.get("messages", [])
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
        kwargs = {
            "store": store,
            "owner": owner,
            "thread_id": thread_id,
            "message": message,
            "model": model,
            "mode": body.mode,
            "plan": body.plan,
            "history": messages[:-1],
            "files": files,
            "donsetch_url": _donsetch_url(request),
            "grant_digest": _grant_digest(request),
        }
        task = asyncio.create_task(_produce_turn(key, session, queue, kwargs))
        session.task = task
    except BaseException:
        async with _active_turns_lock:
            if _active_turns.get(key) is session:
                _active_turns.pop(key, None)
        raise
    return _TurnResponse(key, session, queue, task)


async def _expire_threads_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_store().purge_expired)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("general chat expiry sweep failed")
        await asyncio.sleep(EXPIRY_SWEEP_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    expiry_task = asyncio.create_task(_expire_threads_loop())
    try:
        yield
    finally:
        expiry_task.cancel()
        with suppress(asyncio.CancelledError):
            await expiry_task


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
