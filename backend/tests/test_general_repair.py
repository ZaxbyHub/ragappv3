from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from general_chat import repair
from general_chat.inference_client import InferenceUnauthorized


def _file_record(path: str, content: bytes) -> dict[str, object]:
    return {
        "path": path,
        "content": content,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def _record(*paths: str) -> dict[str, object]:
    return {
        "paths": list(paths),
        "profile": "local-checks",
        "checks": [{"id": "logic", "outcome": "failed"}],
    }


def test_repair_accepts_large_check_sets_but_limits_context() -> None:
    checks = [{"id": f"case.{i}", "outcome": "passed"} for i in range(460)]
    checks.extend({"id": f"failure.{i}", "outcome": "failed"} for i in range(40))
    assert repair._failed_check_ids(checks) == [f"failure.{i}" for i in range(32)]
    with pytest.raises(ValueError, match="malformed"):
        repair._failed_check_ids(checks + [checks[0]])


@pytest.mark.asyncio
async def test_oversized_repair_closes_model_stream_before_return(monkeypatch) -> None:
    closed = False

    async def oversized(**kwargs):
        nonlocal closed
        try:
            yield "x" * (repair._MAX_RESPONSE_BYTES + 1)
            pytest.fail("The stream must be closed on overflow")
        finally:
            closed = True

    monkeypatch.setattr(repair.engine, "_completion_deltas", oversized)
    path = "table.dml"
    with pytest.raises(ValueError, match="size limit"):
        await repair.propose_repair(
            model="local-model",
            model_url="http://127.0.0.1/v1",
            grant_digest="d" * 64,
            path=path,
            files=[_file_record(path, b"sample text\n")],
            record=_record(path),
        )
    assert closed


def _install_response(monkeypatch: pytest.MonkeyPatch, response: str) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    async def fake_deltas(**kwargs: object):
        calls.append(kwargs)
        yield response

    monkeypatch.setattr(repair.engine, "_completion_deltas", fake_deltas)
    return calls


def test_propose_repair_preserves_unfamiliar_utf8_source_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "src/odd.flow"
    source = "\ufeffMODULE Δ\r\nVAL ⟦α⟧ := 'old';\r\nKEEP this line;\r\n".encode("utf-8")
    search = "⟦α⟧ := 'old'"
    replacement = "⟦α⟧ := 'new'"
    response = json.dumps({"search": search, "replace": replacement})
    calls = _install_response(monkeypatch, response)

    unrelated = _file_record("private/other.flow", b"DO NOT INCLUDE THIS TEXT\n")
    result = asyncio.run(
        repair.propose_repair(
            model="local-model",
            model_url="http://127.0.0.1/v1",
            grant_digest="a" * 64,
            path=path,
            files=[_file_record(path, source), unrelated],
            record=_record(path, "private/other.flow"),
        )
    )

    expected = "\ufeffMODULE Δ\r\nVAL ⟦α⟧ := 'new';\r\nKEEP this line;\r\n".encode("utf-8")
    assert result == expected
    assert len(calls) == 1
    assert calls[0]["allow_local"] is True
    assert calls[0]["grant_digest"] == "a" * 64
    prompt = calls[0]["messages"]
    assert isinstance(prompt, list)
    assert "DO NOT INCLUDE THIS TEXT" not in prompt[1]["content"]


@pytest.mark.parametrize(
    "response",
    [
        "{not JSON",
        json.dumps({"search": "old", "replace": "new"}),
    ],
)
def test_propose_repair_rejects_malformed_or_non_unique_edit(
    monkeypatch: pytest.MonkeyPatch, response: str
) -> None:
    path = "src/target.txt"
    source = b"old value; old value;\n"
    _install_response(monkeypatch, response)

    with pytest.raises(ValueError):
        asyncio.run(
            repair.propose_repair(
                model="local-model",
                model_url="http://127.0.0.1/v1",
                grant_digest="b" * 64,
                path=path,
                files=[_file_record(path, source)],
                record=_record(path),
            )
        )


def test_propose_repair_preserves_inference_authorization_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "src/target.txt"

    async def unauthorized_deltas(**kwargs: object):
        raise InferenceUnauthorized("repair grant is not authorized")
        yield ""  # Keep this an async generator for the completion stream contract.

    monkeypatch.setattr(repair.engine, "_completion_deltas", unauthorized_deltas)

    with pytest.raises(InferenceUnauthorized):
        asyncio.run(
            repair.propose_repair(
                model="local-model",
                model_url="http://127.0.0.1/v1",
                grant_digest="c" * 64,
                path=path,
                files=[_file_record(path, b"old value;\n")],
                record=_record(path),
            )
        )
