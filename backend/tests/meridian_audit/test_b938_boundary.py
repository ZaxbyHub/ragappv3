"""Boundary matrix for evaluator no-think compatibility retry behavior."""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.services.llm_client import LLMClient, LLMError, _summarize_provider_body
from app.services.retrieval_evaluator import (
    _EVALUATOR_MAX_TOKENS,
    _EVALUATOR_RETRY_MAX_TOKENS,
    RetrievalEvaluator,
)
from app.services.telemetry import Telemetry


class _Rejected:
    def __init__(self, status: int = 400) -> None:
        self.status = status

    def raise_now(self) -> None:
        request = httpx.Request("POST", "http://provider.invalid/v1/chat/completions")
        response = httpx.Response(self.status, text='{"error":"bad enum"}', request=request)
        status_error = httpx.HTTPStatusError("rejected", request=request, response=response)
        raise LLMError(_summarize_provider_body(self.status, response.text)) from status_error


class _ScriptedClient:
    model = "llama3.1"

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def chat_completion(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append(dict(kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, _Rejected):
            outcome.raise_now()
        return outcome


def _telemetry(tmp_path):
    return Telemetry(enabled=True, registry_dir=tmp_path)


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
async def test_non_validation_status_never_enters_compatibility_arm(tmp_path, status):
    telemetry = _telemetry(tmp_path)
    client = _ScriptedClient([_Rejected(status)])
    with patch("app.services.telemetry._singleton", telemetry):
        assert await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}]) == "CONFIDENT"
    assert len(client.calls) == 1
    assert telemetry._evaluator_fail_opens == {"exception": 1}


@pytest.mark.parametrize(
    ("retry_outcome", "reason"),
    [
        (RuntimeError("retry failed"), "no_think_retry_exception"),
        ("", "no_think_retry_empty"),
        ("not a verdict", "no_think_retry_unexpected"),
    ],
)
async def test_retry_failure_outcomes_are_distinct(tmp_path, retry_outcome, reason):
    telemetry = _telemetry(tmp_path)
    client = _ScriptedClient([_Rejected(), retry_outcome])
    with patch("app.services.telemetry._singleton", telemetry):
        assert await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}]) == "CONFIDENT"
    assert telemetry._evaluator_fail_opens == {reason: 1}
    assert len(client.calls) == 2


async def test_retry_shares_deadline_and_call_bound(tmp_path):
    telemetry = _telemetry(tmp_path)
    client = _ScriptedClient([_Rejected(), "NO_MATCH"])
    deadlines = []

    async def fake_auxiliary(target, site, *args, deadline=None, **kwargs):
        deadlines.append(deadline)
        return await target.chat_completion(*args, **kwargs)

    with patch("app.services.telemetry._singleton", telemetry), patch(
        "app.services.retrieval_evaluator.auxiliary_chat_completion", fake_auxiliary
    ), patch(
        "app.services.retrieval_evaluator.auxiliary_deadline", return_value=123.0
    ):
        result = await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}])
    assert result == "NO_MATCH"
    assert len(client.calls) == 2
    assert deadlines == [123.0, 123.0]
    assert client.calls[0]["reasoning_effort"] == "none"
    assert client.calls[1]["reasoning_effort"] is None
    assert "chat_template_kwargs" not in client.calls[1]


async def test_exhaustion_keeps_no_think_control_on_each_call(tmp_path):
    telemetry = _telemetry(tmp_path)
    client = _ScriptedClient(["", ""])
    with patch("app.services.telemetry._singleton", telemetry):
        assert await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}]) == "CONFIDENT"
    assert len(client.calls) == 2
    assert all(call.get("reasoning_effort") == "none" for call in client.calls)
    assert all("chat_template_kwargs" not in call for call in client.calls)
    assert telemetry._evaluator_fail_opens == {"empty_response": 1}


async def test_real_payload_omits_both_controls_on_compat_retry(tmp_path, monkeypatch):
    payloads = []
    outcomes = iter([400, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content.decode("utf-8")))
        status = next(outcomes)
        if status == 400:
            return httpx.Response(status, json={"error": "enum rejected"}, request=request)
        return httpx.Response(
            status,
            json={"choices": [{"message": {"content": "NO_MATCH"}, "finish_reason": "stop"}]},
            request=request,
        )

    telemetry = _telemetry(tmp_path)
    # Local loopback + the documented SSRF opt-in (the shared LLMClient test
    # pattern, e.g. test_llm_client_per_instance_breaker.py).
    monkeypatch.setenv("ALLOW_LOCAL_SERVICES", "1")
    client = LLMClient(
        base_url="http://localhost:9999",
        model="qwen/qwen3.5",
        no_think_template_kwargs={"enable_thinking": False},
        chat_template_kwargs={"enable_thinking": False},
    )
    from app.services.ssrf_transport import SSRFSafeTransport

    client._client = httpx.AsyncClient(
        transport=SSRFSafeTransport(transport=httpx.MockTransport(handler))
    )
    try:
        with patch("app.services.telemetry._singleton", telemetry):
            result = await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}])
        assert result == "NO_MATCH"
        assert len(payloads) == 2
        assert payloads[0]["reasoning_effort"] == "none"
        assert payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}
        assert "reasoning_effort" not in payloads[1]
        assert "chat_template_kwargs" not in payloads[1]
    finally:
        await client.close()


async def test_compat_retry_uses_the_widened_budget(tmp_path):
    # N-07: the control-free compatibility arm must carry the #712 widened
    # budget, not the 64-token primary budget — a reasoning provider burns
    # the primary budget on reasoning tokens, so a 64-token repair arm would
    # return empty content and fail open without producing a verdict.
    telemetry = _telemetry(tmp_path)
    client = _ScriptedClient([_Rejected(), "NO_MATCH"])
    with patch("app.services.telemetry._singleton", telemetry):
        result = await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}])
    assert result == "NO_MATCH"
    assert len(client.calls) == 2
    assert client.calls[0]["max_tokens"] == _EVALUATOR_MAX_TOKENS
    assert client.calls[1]["max_tokens"] == _EVALUATOR_RETRY_MAX_TOKENS, (
        f"compat retry budget must be the widened budget "
        f"({client.calls[1]['max_tokens']!r} != {_EVALUATOR_RETRY_MAX_TOKENS!r})"
    )


def test_no_think_retry_reasons_are_accepted_by_the_allowlist(tmp_path):
    # EXPL-09: the three compatibility-retry telemetry reasons must be
    # accepted by the recorder allowlist and render on /metrics — not only
    # exercised incidentally through the failure-path matrix above.
    telemetry = _telemetry(tmp_path)
    reasons = (
        "no_think_retry_exception",
        "no_think_retry_empty",
        "no_think_retry_unexpected",
    )
    for reason in reasons:
        telemetry.record_evaluator_fail_open(reason)
    assert telemetry._evaluator_fail_opens == {reason: 1 for reason in reasons}
    samples = set(telemetry.metrics_text().splitlines())
    for reason in reasons:
        assert (
            f'ragapp_retrieval_evaluator_fail_open_total{{reason="{reason}"}} 1'
            in samples
        ), reason


def test_original_fail_open_reasons_render_exact_metric_samples(tmp_path):
    # FB-014: require complete sample-line equality so counts such as 10 do not
    # satisfy a substring check for the expected count of 1.
    telemetry = _telemetry(tmp_path)
    reasons = ("exception", "empty_response", "unexpected_response")
    for reason in reasons:
        telemetry.record_evaluator_fail_open(reason)

    samples = telemetry.metrics_text().splitlines()
    for reason in reasons:
        expected = (
            f'ragapp_retrieval_evaluator_fail_open_total{{reason="{reason}"}} 1'
        )
        assert samples.count(expected) == 1, reason


async def test_evaluator_path_unexpected_response_fail_open_metric(tmp_path):
    telemetry = _telemetry(tmp_path)
    client = _ScriptedClient(["I have no idea"])

    with patch("app.services.telemetry._singleton", telemetry):
        result = await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}])

    assert result == "CONFIDENT"
    assert len(client.calls) == 1
    assert telemetry._evaluator_fail_opens == {"unexpected_response": 1}
    expected = (
        'ragapp_retrieval_evaluator_fail_open_total'
        '{reason="unexpected_response"} 1'
    )
    assert re.search(rf"^{re.escape(expected)}$", telemetry.metrics_text(), re.MULTILINE)


async def test_empty_response_retry_uses_the_exact_widened_budget(tmp_path):
    # Closeout finding: the frozen C07 check only asserts the empty-response
    # retry budget is GREATER than the primary budget, so a retry cut to 65
    # tokens would still pass it. Pin the exact widened budget on this arm too.
    telemetry = _telemetry(tmp_path)
    client = _ScriptedClient(["", "NO_MATCH"])
    with patch("app.services.telemetry._singleton", telemetry):
        result = await RetrievalEvaluator(client).evaluate("q", [{"text": "x"}])
    assert result == "NO_MATCH"
    assert len(client.calls) == 2
    assert client.calls[0]["max_tokens"] == _EVALUATOR_MAX_TOKENS
    assert client.calls[1]["max_tokens"] == _EVALUATOR_RETRY_MAX_TOKENS
