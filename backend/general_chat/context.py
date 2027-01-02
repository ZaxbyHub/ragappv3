"""Choose the authorized inputs for one General Chat operation."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request

from .auth import current_user
from .config import settings
from .project_store import ProjectStore
from .store import GeneralStore

MAX_PROJECT_CONTEXT = 120_000


def saved_store() -> GeneralStore:
    return GeneralStore(Path(settings.data_dir), deletion_ledger_path=settings.deletion_ledger_path)


def request_store(request: Request) -> GeneralStore:
    store = saved_store()
    if request.headers.get("x-general-temporary") == "1":
        session = getattr(request.state, "general_session", None)
        if not session:
            raise HTTPException(401, "Reopen General Chat from Meridian")
        return store.temporary(session)
    return store


def reauthorize_sync(request: Request, owner: str) -> None:
    if current_user(request) != owner:
        raise HTTPException(401, "Reopen General Chat from Meridian")


async def reauthorize(request: Request, owner: str) -> None:
    await asyncio.to_thread(reauthorize_sync, request, owner)


def attach_project(
    store: GeneralStore, owner: str, thread: dict[str, Any], expected: str | None,
    selected: list[str] | None,
) -> tuple[list[dict[str, Any]], str]:
    """Keep the query exclusion separate from any files selected for the model."""
    project_id = thread.get("project_id")
    if not project_id:
        if expected or selected:
            raise HTTPException(409, "This conversation is no longer linked to that project.")
        return [], ""
    snapshot = ProjectStore(store).get_project_revision(owner, project_id, include_name=True)
    if not snapshot:
        raise HTTPException(404, "Project unavailable")
    if expected and snapshot["head"] != expected:
        raise HTTPException(409, "Project changed. Compare or reload before sending.")
    revision = snapshot["revision_id"]
    paths = snapshot["selected_paths"] if selected is None else selected
    context: list[dict[str, Any]] = []
    instructions = snapshot.get("instructions")
    if instructions:
        context.append({"name": "Project instructions", "text": instructions, "source": "project",
                        "revision": revision})
    budget = MAX_PROJECT_CONTEXT - len(instructions or "")
    by_path = {file["path"]: file for file in snapshot["files"]}
    if len(set(paths)) != len(paths) or any(path not in by_path for path in paths):
        raise HTTPException(409, "Selected files changed. Review the project and try again.")
    for path in paths:
        item = by_path[path]
        content = item["content"]
        if len(content) > budget * 4:
            raise HTTPException(413, "Select a smaller file or paste the relevant range.")
        try:
            text = content.decode("utf-8")
            if "\x00" in text:
                raise ValueError
        except ValueError:
            raise HTTPException(415, "Attach this binary file to the conversation for analysis.") from None
        budget -= len(text)
        if budget < 0:
            raise HTTPException(413, "Select fewer files or paste the relevant range.")
        context.append({"name": path, "path": path, "revision": revision,
                        "text": text, "source": "project_code", "sha256": item["sha256"]})
    return context, snapshot["_project_name"]


def web_preference(store: GeneralStore, owner: str, off: bool | None = None) -> bool:
    with store._connection() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS gc_web_preferences (owner TEXT PRIMARY KEY, off INTEGER NOT NULL)"
        )
        if off is not None:
            conn.execute(
                "INSERT INTO gc_web_preferences(owner,off) VALUES(?,?) "
                "ON CONFLICT(owner) DO UPDATE SET off=excluded.off", (owner, int(off)),
            )
        row = conn.execute("SELECT off FROM gc_web_preferences WHERE owner=?", (owner,)).fetchone()
        return bool(row and row[0])
