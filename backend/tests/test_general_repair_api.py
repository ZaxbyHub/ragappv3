"""An approved repair can write only one file before replaying the same external checks."""
from __future__ import annotations

import base64
import hashlib

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from general_chat import context, protocol, run_client, run_router
from general_chat.auth import current_user
from general_chat.project_store import ProjectStore
from general_chat.store import GeneralStore

PROFILE = {"id": "rules", "label": "Rules", "platform": "linux", "image": "image-v1",
           "fixture": "fixture-v1", "dependencies": "catalog-v1", "required_checks": ["red", "blue"]}
KEY = "a" * 32
ROUTE = f"/runs/{KEY}/repair"


@pytest.fixture
def operations(monkeypatch, tmp_path):
    store = GeneralStore(tmp_path)
    project_store = ProjectStore(store)
    project = project_store.create("alice", "Example")
    files = [
        {"path": "rules.rs", "content": b"old\r\n", "media_type": "text/x-rust"},
        {"path": "inputs.txt", "content": b"test input"},
        {"path": "notes.txt", "content": b"never selected", "media_type": "text/plain"},
    ]
    revision = project_store.commit("alice", project["id"], project["head"], "create",
                                    "project instructions", files, ["rules.rs"])
    saved = project_store.get_project_revision("alice", project["id"])
    record = {
        "id": KEY, "project_id": project["id"], "revision_id": revision,
        "manifest_digest": saved["manifest_digest"], "state": "failed", "exit_code": 1,
        "cleanup_verified": True, "profile": PROFILE, "paths": ["inputs.txt", "rules.rs"],
        "checks": [{"id": "red", "outcome": "failed"}, {"id": "blue", "outcome": "passed"}],
        "chain_root": KEY, "repair_of": None, "attempt": 0,
        "created_at": 1, "finished_at": 2, "duration_ms": 1000,
    }
    owner = hashlib.sha256(b"alice").hexdigest()
    history = [record]
    proposals, starts = [], []
    state = {"body": {"model": "Instant", "revision_id": revision, "path": "rules.rs"},
             "files": files, "record": record, "history": history, "proposals": proposals,
             "starts": starts, "owner": "alice", "active": True, "replacement": b"fixed\r\n",
             "snapshot": lambda: project_store.get_project_revision("alice", project["id"])}

    async def runner(operation, **fields):
        if operation == "profiles":
            return [{**PROFILE, "qualified": True}]
        if fields["owner"] != owner:
            raise run_client.RunnerUnavailable()
        if operation == "reserve":
            return f"{len(starts) + 1:032x}"
        if operation == "get":
            return next(item for item in history if item["id"] == fields["id"])
        if operation == "list":
            return history
        if operation == "start":
            starts.append(fields)
            return {
                **record, "id": fields["id"], "revision_id": fields["revision_id"],
                "manifest_digest": fields["manifest_digest"], "checks": [], "state": "queued",
                "exit_code": None, "cleanup_verified": False, "attempt": fields["attempt"],
                "repair_of": fields["repair_of"], "finished_at": None, "duration_ms": None,
            }
        raise AssertionError(operation)

    async def propose(**kwargs):
        proposals.append(kwargs)
        if state.get("revoke"):
            state["active"] = False
        return state["replacement"]

    async def validate(name):
        if name != "Instant":
            raise HTTPException(400, "unsupported model")
        return name

    async def reauthorize(request, owner):
        if not state["active"] or owner != state["owner"]:
            raise HTTPException(401, "session expired")

    monkeypatch.setattr(run_client, "call", runner)
    monkeypatch.setattr(run_router, "propose_repair", propose)
    monkeypatch.setattr(context, "request_store", lambda request: store)
    monkeypatch.setattr(context, "saved_store", lambda: store)
    monkeypatch.setattr(context, "reauthorize", reauthorize)
    app = FastAPI()

    def authorize(request: Request):
        request.state.general_session = "e" * 64
        return state["owner"]

    app.dependency_overrides[current_user] = authorize
    app.include_router(run_router.run_router(validate_model=validate))
    with TestClient(app) as client:
        state["client"] = client
        yield state


def test_one_opted_in_path_preserves_other_files_and_independent_checks(operations):
    ctx = operations
    assert protocol.supported("POST", ROUTE[1:])
    assert not protocol.supported("GET", ROUTE[1:])
    response = ctx["client"].post(ROUTE, json=ctx["body"])
    assert response.status_code == 200, response.text[:160]
    assert response.json()["attempt"] == 1
    assert not response.json()["verified"]
    assert len(ctx["proposals"]) == len(ctx["starts"]) == 1
    call, run = ctx["proposals"][0], ctx["starts"][0]
    assert call["model"] == "Instant" and call["path"] == "rules.rs"
    assert {item["path"] for item in call["files"]} == {"rules.rs", "inputs.txt"}
    assert run["repair_of"] == run["chain_root"] == KEY
    assert run["profile"] == PROFILE
    assert run["revision_id"] != ctx["body"]["revision_id"]
    assert {item["path"]: base64.b64decode(item["content_base64"]) for item in run["files"]} == {
        "rules.rs": b"fixed\r\n", "inputs.txt": b"test input",
    }
    saved = ctx["snapshot"]()
    assert saved["parent"] == ctx["body"]["revision_id"]
    assert saved["instructions"] == "project instructions" and saved["selected_paths"] == ["rules.rs"]
    assert {item["path"]: item["media_type"] for item in saved["files"]} == {
        "rules.rs": "text/x-rust", "inputs.txt": "application/octet-stream", "notes.txt": "text/plain",
    }
    assert {item["path"]: item["content"] for item in saved["files"]} == {
        "rules.rs": b"fixed\r\n", "inputs.txt": b"test input", "notes.txt": b"never selected",
    }
    # A duplicate request for the superseded head cannot trigger another write or run.
    assert ctx["client"].post(ROUTE, json=ctx["body"]).status_code == 409
    assert len(ctx["proposals"]) == len(ctx["starts"]) == 1


@pytest.mark.parametrize("case", [
    "other-owner", "unknown-model", "changed-revision", "unselected", "cancelled", "quarantined",
    "budget", "repeated-failure", "no-failures", "unclean", "unchanged", "revoked", "extra-field",
])
def test_repair_refuses_stale_unauthorized_or_inconclusive_inputs(operations, case):
    ctx = operations
    item = ctx["record"]
    before = ctx["snapshot"]()["revision_id"]
    if case == "other-owner":
        ctx["owner"] = "bob"
    elif case == "unknown-model":
        ctx["body"]["model"] = "removed"
    elif case == "changed-revision":
        ctx["body"]["revision_id"] = "a" * 32
    elif case == "unselected":
        ctx["body"]["path"] = "notes.txt"
    elif case in ("cancelled", "quarantined"):
        item["state"] = case
    elif case == "unclean":
        item["cleanup_verified"] = False
    elif case == "no-failures":
        item["checks"] = []
    elif case == "unchanged":
        ctx["replacement"] = b"old\r\n"
    elif case == "revoked":
        ctx["revoke"] = True
    elif case in ("budget", "repeated-failure"):
        root = "b" * 32
        ctx["history"].append({**item, "id": root, "chain_root": root})
        item.update(chain_root=root, repair_of=root, attempt=2 if case == "budget" else 1)
    else:
        ctx["body"]["command"] = "unexpected"
    response = ctx["client"].post(ROUTE, json=ctx["body"])
    assert response.status_code in (400, 401, 409, 422, 503), response.text[:160]
    if case == "revoked":
        assert response.status_code == 401
    assert len(ctx["proposals"]) == int(case in ("unchanged", "revoked"))
    assert not ctx["starts"]
    assert ctx["snapshot"]()["revision_id"] == before
