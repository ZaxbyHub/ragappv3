"""Authenticated end-to-end checks for General Chat artifact fidelity."""

from __future__ import annotations

import base64
import hashlib
import json
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from general_chat import auth, context, main, run_client, run_router
from general_chat.config import settings
from general_chat.store import GeneralStore

CHAT = "/api/general"
MODEL_ALIASES = ("local-small", "local-large")
RESEARCH_MODES = ("auto", "deep")
RUN_PROFILE = {
    "id": "python",
    "label": "Python",
    "platform": "linux",
    "image": "fixture-image-v1",
    "fixture": "fixture-v1",
    "dependencies": "catalog-v1",
    "required_checks": ["logic"],
}


@pytest.fixture
def authenticated_service(monkeypatch, tmp_path):
    """Run the real API and SQLite stores under one synthetic owner."""
    monkeypatch.delenv("GENERAL_CHAT_EMBEDDED", raising=False)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "general-chat")
    monkeypatch.setattr(settings, "deletion_ledger_path", tmp_path / "ledger" / "ledger.db")
    monkeypatch.setattr(settings, "grant_dir", tmp_path / "grants")
    monkeypatch.setattr(settings, "models", MODEL_ALIASES)
    monkeypatch.setattr(settings, "model_url", "http://model.test/v1")
    monkeypatch.setattr(settings, "endpoints", ("http://research.test/mcp",))
    monkeypatch.setattr(GeneralStore, "_temporary_sessions", {})
    monkeypatch.setattr(GeneralStore, "_revoked_sessions", set())

    token = "a" * 43
    owner = "100"
    digest = hashlib.sha256(token.encode("ascii")).digest()
    grants = {digest: [owner, "http://research.test/mcp"]}
    monkeypatch.setattr(auth, "read_grant", grants.get)
    monkeypatch.setattr(main, "read_grant", grants.get)
    monkeypatch.setattr(run_router, "read_grant", grants.get)

    store = GeneralStore(settings.data_dir)
    monkeypatch.setattr(main, "request_store", lambda _request: store)
    monkeypatch.setattr(main, "saved_store", lambda: store)
    monkeypatch.setattr(context, "request_store", lambda _request: store)
    monkeypatch.setattr(context, "saved_store", lambda: store)

    model_calls: list[dict[str, object]] = []
    plan_calls: list[dict[str, object]] = []
    runner_starts: list[dict[str, object]] = []
    answer_parts: list[str] = []
    approved_plan = "Compare the selected source with the synthetic public reference."

    async def plan_turn(**kwargs):
        plan_calls.append(kwargs)
        return approved_plan

    async def stream_turn(**kwargs):
        model_calls.append(kwargs)
        yield {"type": "progress", "text": "Checking public documentation"}
        yield {"type": "query", "text": "language-neutral literal preservation"}
        yield {
            "type": "source",
            "title": "Synthetic reference",
            "id": 1,
            "url": "https://example.org/literal-preservation",
            "published_at": "2026-12-29",
            "passage": "A synthetic source confirms the test turn includes research material.",
            "location": "Test section",
        }
        for part in answer_parts:
            yield {"type": "delta", "text": part}

    stopped = set()

    async def runner_call(operation, **fields):
        if operation == "profiles":
            return [{**RUN_PROFILE, "qualified": True}]
        if operation == "reserve":
            return f"{len(runner_starts) + 1:032x}"
        if operation == "cancel_all":
            stopped.update(run["id"] for run in runner_starts)
            return {"cleanup_verified": True}
        if operation == "reconcile":
            return [{"id": item["id"], "owner": item["owner"], "project_id": item["project_id"],
                     "status": "settled" if item["id"] in stopped else "live"} for item in fields["intents"]]
        if operation == "start":
            runner_starts.append(fields)
            return {
                "id": fields["id"],
                "project_id": fields["project_id"],
                "revision_id": fields["revision_id"],
                "manifest_digest": fields["manifest_digest"],
                "state": "running",
                "exit_code": None,
                "cleanup_verified": False,
                "profile": fields["profile"],
                "paths": [item["path"] for item in fields["files"]],
                "checks": [],
                "chain_root": fields["chain_root"],
                "repair_of": fields["repair_of"],
                "attempt": fields["attempt"],
                "created_at": 1,
                "finished_at": None,
                "duration_ms": None,
            }
        raise AssertionError(f"unexpected local runner operation: {operation}")

    monkeypatch.setattr(main, "run_turn", stream_turn)
    monkeypatch.setattr(main, "make_plan", plan_turn)
    monkeypatch.setattr(run_client, "call", runner_call)

    with TestClient(main.app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield client, model_calls, plan_calls, runner_starts, answer_parts, approved_plan


def _events(response):
    assert response.status_code == 200, response.text[:300]
    return [json.loads(line) for line in response.text.splitlines()]


def _indexed_literals() -> list[tuple[str, bytes]]:
    fixtures = Path(__file__).resolve().parents[2] / "docs" / "general-chat-acceptance" / "fixtures"
    index = json.loads((fixtures / "literal-index.json").read_text(encoding="utf-8"))
    literals: list[tuple[str, bytes]] = []
    for sample in index["samples"]:
        data = (fixtures / sample["file"]).read_bytes()
        assert len(data) == sample["size_bytes"]
        assert hashlib.sha256(data).hexdigest() == sample["sha256"]
        assert sample["byte_boundaries"] == len(data) - 1
        literals.append((sample["language"], data))
    return literals


def _delta_parts(text: str) -> list[str]:
    """Split stream frames around CRLF, Markdown fences, brackets, and Unicode."""
    cuts: set[int] = set()
    for marker in ("\r\n", "```", "[", "雪", "π"):
        offset = 0
        while (found := text.find(marker, offset)) >= 0:
            cuts.add(found + 1)
            offset = found + 1
    parts: list[str] = []
    start = 0
    for end in sorted(cuts):
        if end > start:
            parts.append(text[start:end])
            start = end
    if start < len(text):
        parts.append(text[start:])
    return parts


def _extract_fenced_text(answer: str, language: str) -> str:
    opening = f"````{language}\r\n"
    start = answer.index(opening) + len(opening)
    end = answer.index("````", start)
    return answer[start:end]


@pytest.mark.parametrize("model_alias", MODEL_ALIASES)
@pytest.mark.parametrize("research_mode", RESEARCH_MODES)
def test_model_and_research_selections_preserve_fenced_artifacts_through_project_export_and_run(
    authenticated_service, model_alias, research_mode
):
    client, model_calls, plan_calls, runner_starts, answer_parts, approved_plan = authenticated_service
    literals = _indexed_literals()
    held_out = [
        (
            "rust",
            (
                'fn main() {\r\n'
                '    let markers = [0, 1, 99];\r\n'
                '    let note = "<script>literal only</script>";\r\n'
                '    println!("π 雪 {}", markers[1]);\r\n'
                '}\r\n'
            ).encode("utf-8"),
        ),
        (
            "sql",
            (
                "-- Keep CRLF, Unicode café 雪, and array[99] as ordinary text.\r\n"
                "SELECT 'literal[1]' AS sample, 'π' AS marker;\r\n"
            ).encode("utf-8"),
        ),
    ]
    all_literals = [*literals, *held_out]
    research_prose = (
        "The synthetic research result is [1]. These code samples are literal text; "
        "bracketed indexes and markup remain part of each fenced sample.\r\n"
    )
    # The Markdown fixture includes an inner three-backtick example.
    answer = research_prose + "".join(
        f"````{language}\r\n{data.decode('utf-8')}````\r\n" for language, data in all_literals
    )
    answer_parts.extend(_delta_parts(answer))

    project = client.post(CHAT + "/projects", json={"name": "Literal fidelity"}).json()
    project_url = f'{CHAT}/projects/{project["id"]}'
    original_language, original_bytes = literals[0]
    original_path = "src/original.py"
    initial = client.post(
        project_url + "/revisions",
        json={
            "expected_head": project["head"],
            "request_key": "fidelity-seed-revision-001",
            "instructions": "Keep the uploaded bytes exactly.",
            "files": [
                {
                    "path": original_path,
                    "content_base64": base64.b64encode(original_bytes).decode("ascii"),
                }
            ],
            "selected_paths": [original_path],
        },
    )
    assert initial.status_code == 200, initial.text[:300]
    initial_revision = initial.json()["revision_id"]

    thread = client.post(CHAT + "/threads", json={"project_id": project["id"]}).json()
    thread_url = f'{CHAT}/threads/{thread["id"]}'
    plan = ""
    if research_mode == "deep":
        planned = client.post(
            thread_url + "/plan",
            json={
                "message": "Compare the selected source with the synthetic public reference.",
                "mode": "deep",
                "model": model_alias,
                "project_revision": initial_revision,
                "selected_paths": [original_path],
            },
        )
        assert planned.status_code == 200, planned.text[:300]
        plan = planned.json()["plan"]
        assert plan == approved_plan
        assert len(plan_calls) == 1 and plan_calls[0]["model"] == model_alias

    turn_body = {
        "message": "Research the public reference and preserve the selected source literally.",
        "mode": research_mode,
        "model": model_alias,
        "plan": plan,
        "request_key": "fidelity-stream-request-001",
        "project_revision": initial_revision,
        "selected_paths": [original_path],
        "selection": {
            "path": original_path,
            "startLine": 1,
            "endLine": len(original_bytes.decode("utf-8").splitlines()),
            "text": original_bytes.decode("utf-8"),
        },
    }
    events = _events(client.post(thread_url + "/turn", json=turn_body))
    assert [event["type"] for event in events if event["type"] in {"progress", "query", "source"}] == [
        "progress",
        "query",
        "source",
    ]
    deltas = [event["text"] for event in events if event["type"] == "delta"]
    assert len(deltas) > 1
    assert "".join(deltas) == answer
    assert events[-1]["type"] == "done"
    source = next(event for event in events if event["type"] == "source")
    assert source["url"] == "https://example.org/literal-preservation"
    assert len(model_calls) == 1
    assert model_calls[0]["model"] == model_alias
    assert model_calls[0]["mode"] == research_mode
    assert model_calls[0]["plan"] == plan
    assert any(item["text"] == original_bytes.decode("utf-8") for item in model_calls[0]["files"])

    reloaded = client.get(thread_url)
    assert reloaded.status_code == 200
    messages = reloaded.json()["messages"]
    assert messages[-1]["sources"][0]["url"] == source["url"]
    assistant_text = messages[-1]["content"]
    assert assistant_text == answer
    for language, data in all_literals:
        assert _extract_fenced_text(assistant_text, language).encode("utf-8") == data

    selected_bytes = _extract_fenced_text(assistant_text, original_language).encode("utf-8")
    generated_path = "src/generated.py"
    committed = client.post(
        project_url + "/revisions",
        json={
            "expected_head": initial_revision,
            "request_key": "fidelity-generated-revision-001",
            "instructions": "Commit the selected generated block and retain its source.",
            "files": [
                {
                    "path": original_path,
                    "content_base64": base64.b64encode(original_bytes).decode("ascii"),
                },
                {
                    "path": generated_path,
                    "content_base64": base64.b64encode(selected_bytes).decode("ascii"),
                },
            ],
            "selected_paths": [generated_path],
        },
    )
    assert committed.status_code == 200, committed.text[:300]
    revision = committed.json()["revision_id"]
    revision_snapshot = client.get(f"{project_url}/revisions/{revision}")
    assert revision_snapshot.status_code == 200
    revision_snapshot_body = revision_snapshot.json()
    assert revision_snapshot_body["files"][0]["content_base64"]

    exported = client.post(project_url + "/export", json={"paths": [original_path, generated_path]})
    assert exported.status_code == 200
    assert exported.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(BytesIO(exported.content)) as archive:
        assert archive.read(original_path) == original_bytes
        assert archive.read(generated_path) == selected_bytes

    launched = client.post(
        CHAT + "/runs",
        json={
            "project_id": project["id"],
            "revision_id": revision,
            "profile": RUN_PROFILE["id"],
            "paths": [original_path, generated_path],
        },
    )
    assert launched.status_code == 200, launched.text[:300]
    assert len(runner_starts) == 1
    handoff = runner_starts[0]
    assert handoff["revision_id"] == revision
    snapshot_files = {
        item["path"]: base64.b64decode(item["content_base64"])
        for item in handoff["files"]
    }
    assert snapshot_files == {original_path: original_bytes, generated_path: selected_bytes}
    assert handoff["manifest_digest"] == revision_snapshot_body["manifest_digest"]
