"""Frozen acceptance checks for the evaluator no-think compatibility arm (#1397).

RED at base, GREEN after the fix.

The checks drive the REAL ``RetrievalEvaluator.evaluate`` path through the
REAL ``auxiliary_chat_completion`` wrapper with a fake client that records
every call (its kwargs AND its ``max_tokens``). A provider rejection is
scripted with the EXACT shape ``LLMClient.chat_completion`` raises for a 4xx
(``LLMError(_summarize_provider_body(status, body))`` raised ``from`` an
``httpx.HTTPStatusError`` carrying a real 400 response), so the detection
seam the implementation must use is genuinely exercised.

The frozen contract these checks pin:

* a strict-enum 4xx on the ``reasoning_effort="none"`` control is retried ONCE
  without the no-think controls, and the retry's response supplies the verdict;
* a failed compatibility retry is counted under its own fail-open reason (a
  NEW reason, naming the retry outcome) instead of the generic ``exception``;
* the fail-open is counted on exactly one production counter - the telemetry
  family - and the write-only ``RetrievalEvaluator.fail_open_count`` class
  attribute is gone from production code;
* an endpoint that ACCEPTS the control keeps the first verdict and issues no
  compatibility retry;
* a pure budget exhaustion (empty responses) never engages the no-control
  compatibility arm and keeps the exhaustion-named fail-open reason.
"""

import ast
import os
import sys
import types
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

for _mod in ("lancedb", "pyarrow"):
    if _mod not in sys.modules:
        try:
            __import__(_mod)
        except ImportError:
            sys.modules[_mod] = types.ModuleType(_mod)

if "lancedb.index" not in sys.modules:
    _lancedb_index = types.ModuleType("lancedb.index")
    _lancedb_index.FTS = type("FTS", (), {})
    _lancedb_index.IvfPq = type("IvfPq", (), {})
    sys.modules["lancedb.index"] = _lancedb_index

from app.services.llm_client import LLMError, _summarize_provider_body  # noqa: E402
from app.services.retrieval_evaluator import RetrievalEvaluator  # noqa: E402
from app.services.telemetry import Telemetry  # noqa: E402

CSRF_TEST_POLICY = "naive"

#: The fail-open reasons that existed before the compatibility arm.
BASE_FAIL_OPEN_REASONS = frozenset({"exception", "empty_response", "unexpected_response"})


class _Provider4xx:
    """A scripted provider rejection with the exact production error shape.

    ``LLMClient.chat_completion`` wraps an ``httpx.HTTPStatusError`` as
    ``LLMError(_summarize_provider_body(status, body))`` raised ``from`` the
    status error, so only the status code survives into the raised message.
    """

    def __init__(
        self,
        status: int = 400,
        body: str = '{"error":"reasoning_effort must be one of low, medium, high"}',
    ) -> None:
        self.status = status
        self.body = body

    def raise_now(self) -> None:
        request = httpx.Request(
            "POST", "http://provider.invalid/v1/chat/completions"
        )
        response = httpx.Response(self.status, text=self.body, request=request)
        status_exc = httpx.HTTPStatusError(
            f"Client error '{self.status}' for url {request.url}",
            request=request,
            response=response,
        )
        raise LLMError(
            _summarize_provider_body(self.status, self.body)
        ) from status_exc


class _RecordingClient:
    """Records every chat_completion call (kwargs AND max_tokens).

    Each scripted outcome is either the response text or a ``_Provider4xx``
    that is raised with the production error shape.
    """

    def __init__(self, outcomes: List[Any], model: str = "llama3.1") -> None:
        self.outcomes = list(outcomes)
        self.calls: List[Dict[str, Any]] = []
        self.model = model

    async def chat_completion(
        self,
        messages: Any = None,
        max_tokens: Any = None,
        temperature: Any = None,
        **kwargs: Any,
    ) -> str:
        self.calls.append({**kwargs, "_max_tokens": max_tokens})
        outcome = self.outcomes.pop(0) if self.outcomes else ""
        if isinstance(outcome, _Provider4xx):
            outcome.raise_now()
        return outcome


def _production_counter_hits() -> List[str]:
    """Every production identifier that still names the retired fail-open counter."""
    app_dir = Path(__file__).resolve().parents[2] / "app"
    hits: List[str] = []
    for path in sorted(app_dir.rglob("*.py")):
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "fail_open_count":
                hits.append(f"{path.relative_to(app_dir)}:{node.lineno}")
            elif isinstance(node, ast.Attribute) and node.attr == "fail_open_count":
                hits.append(f"{path.relative_to(app_dir)}:{node.lineno}")
    return hits


async def test_b938_ac01(tmp_path: Path) -> None:
    """A strict-enum 4xx on the no-think control retries without the controls."""
    telemetry = Telemetry(enabled=True, registry_dir=tmp_path)
    client = _RecordingClient([_Provider4xx(), "NO_MATCH"])

    with patch("app.services.telemetry._singleton", telemetry):
        verdict = await RetrievalEvaluator(client).evaluate(
            "q", [{"text": "chunk"}]
        )

    assert verdict == "NO_MATCH", (
        "the evaluator must use the compatibility retry's response for the verdict "
        f"instead of failing open (got {verdict!r})"
    )
    assert len(client.calls) == 2, (
        "the rejected control must be retried exactly once without the controls "
        f"(calls={client.calls!r})"
    )
    first, retry = client.calls
    assert first.get("reasoning_effort") == "none", (
        f"the primary call must keep the no-think control (got {first!r})"
    )
    assert retry.get("reasoning_effort") != "none", (
        "the compatibility retry must drop the no-think control "
        f"(got {retry!r})"
    )
    assert "chat_template_kwargs" not in retry, (
        "the compatibility retry must drop the template-level no-think control "
        f"(got {retry!r})"
    )
    assert telemetry._evaluator_fail_opens == {}, (
        "a rejected control that the compatibility retry answers must not be "
        f"counted as a fail-open (got {telemetry._evaluator_fail_opens!r})"
    )


async def test_b938_ac02(tmp_path: Path) -> None:
    """A failed compatibility retry is counted under a retry-named reason."""
    telemetry = Telemetry(enabled=True, registry_dir=tmp_path)
    client = _RecordingClient([_Provider4xx(), _Provider4xx()])

    with patch("app.services.telemetry._singleton", telemetry):
        verdict = await RetrievalEvaluator(client).evaluate(
            "q", [{"text": "chunk"}]
        )

    assert verdict == "CONFIDENT", (
        "the evaluator must still fail open when the compatibility retry fails "
        f"(got {verdict!r})"
    )
    reasons = set(telemetry._evaluator_fail_opens)
    assert reasons, "the failed compatibility retry must be counted"
    assert reasons != {"exception"}, (
        "the retry outcome must not be reported under the generic 'exception' "
        f"reason (got {telemetry._evaluator_fail_opens!r})"
    )
    assert reasons.isdisjoint(BASE_FAIL_OPEN_REASONS), (
        "the failed compatibility retry must be counted under its own reason "
        f"(got {telemetry._evaluator_fail_opens!r})"
    )
    assert any(
        ("retry" in reason) or ("control" in reason) for reason in reasons
    ), (
        "the fail-open reason must name the retry outcome "
        f"(got {telemetry._evaluator_fail_opens!r})"
    )
    assert len(client.calls) == 2, (
        "the compatibility arm is bounded to one retry "
        f"(calls={client.calls!r})"
    )


async def test_b938_ac03(tmp_path: Path) -> None:
    """One fail-open is counted once, on the telemetry family only."""

    class _Boom:
        async def chat_completion(self, *args: Any, **kwargs: Any) -> str:
            raise RuntimeError("llm down")

    telemetry = Telemetry(enabled=True, registry_dir=tmp_path)

    with patch("app.services.telemetry._singleton", telemetry):
        verdict = await RetrievalEvaluator(_Boom()).evaluate(
            "q", [{"text": "chunk"}]
        )

    assert verdict == "CONFIDENT", (
        f"the evaluator must fail open on a provider outage (got {verdict!r})"
    )
    assert not hasattr(RetrievalEvaluator, "fail_open_count"), (
        "the write-only fail-open class attribute must be gone from production code"
    )
    hits = _production_counter_hits()
    assert hits == [], (
        "the evaluator fail-open must be counted on exactly one production counter "
        f"(the telemetry family); retired counter references remain: {hits}"
    )
    assert telemetry._evaluator_fail_opens == {"exception": 1}, (
        "the fail-open must be counted exactly once on the telemetry family "
        f"(got {telemetry._evaluator_fail_opens!r})"
    )


async def test_b938_ac05(tmp_path: Path) -> None:
    """An endpoint that accepts the control keeps the first verdict, one call."""
    telemetry = Telemetry(enabled=True, registry_dir=tmp_path)
    client = _RecordingClient(["NO_MATCH", "AMBIGUOUS"])

    with patch("app.services.telemetry._singleton", telemetry):
        verdict = await RetrievalEvaluator(client).evaluate(
            "q", [{"text": "chunk"}]
        )

    assert verdict == "NO_MATCH", (
        "the first successful verdict must be kept (got {0!r})".format(verdict)
    )
    assert len(client.calls) == 1, (
        "an accepted no-think control must not trigger a compatibility retry "
        f"(calls={client.calls!r})"
    )
    assert client.calls[0].get("reasoning_effort") == "none", (
        "the primary call must carry the no-think control "
        f"(got {client.calls[0]!r})"
    )
    assert telemetry._evaluator_fail_opens == {}, (
        "an accepted control must not be counted as a fail-open "
        f"(got {telemetry._evaluator_fail_opens!r})"
    )


async def test_b938_ac06(tmp_path: Path) -> None:
    """Budget exhaustion never engages the no-control arm and keeps its reason."""
    telemetry = Telemetry(enabled=True, registry_dir=tmp_path)
    client = _RecordingClient(["", "", ""])

    with patch("app.services.telemetry._singleton", telemetry):
        verdict = await RetrievalEvaluator(client).evaluate(
            "q", [{"text": "chunk"}]
        )

    assert verdict == "CONFIDENT", (
        "a budget-exhausted evaluation must fail open (got {0!r})".format(verdict)
    )
    assert client.calls, "the evaluator must have called the provider"
    for index, call in enumerate(client.calls):
        assert call.get("reasoning_effort") == "none", (
            "budget exhaustion must not engage the no-control compatibility arm "
            f"(call {index}: {call!r})"
        )
        assert "chat_template_kwargs" not in call, (
            "budget exhaustion must not engage the no-control compatibility arm "
            f"(call {index}: {call!r})"
        )
    assert telemetry._evaluator_fail_opens == {"empty_response": 1}, (
        "a pure budget exhaustion must keep the exhaustion-named fail-open reason "
        f"(got {telemetry._evaluator_fail_opens!r})"
    )
