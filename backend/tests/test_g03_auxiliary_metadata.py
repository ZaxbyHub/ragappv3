"""Auxiliary completion metadata and configuration regressions for #1156."""

import asyncio
import logging

import httpx
import pytest
from test_unified_topology import _FakeHTTP, _FakeResponse

from app.config import Settings
from app.services.llm_client import LLMClient, LLMError, auxiliary_chat_completion


@pytest.mark.asyncio
async def test_overlapping_auxiliary_attempts_keep_provider_metadata_separate(monkeypatch, caplog):
    monkeypatch.setattr("app.services.llm_client.assert_url_safe", lambda _url: None)
    client = LLMClient(base_url="http://provider.example", model="aux")
    both_entered = asyncio.Event()
    calls = 0

    class OverlappingProvider(_FakeHTTP):
        async def post(self, url, json=None):
            nonlocal calls
            calls += 1
            if calls == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=1)
            length = json["max_tokens"] == 11
            return _FakeResponse({
                "choices": [{
                    "message": {"content": " ", "reasoning_content": "hidden" if length else ""},
                    "finish_reason": "length" if length else "private provider detail",
                }],
            })

    client._client = OverlappingProvider()
    messages = [{"role": "user", "content": "private input"}]
    with caplog.at_level(logging.WARNING, logger="app.services.llm_client"):
        results = await asyncio.gather(
            auxiliary_chat_completion(client, "first_site", messages, max_tokens=11),
            auxiliary_chat_completion(client, "second_site", messages, max_tokens=12),
        )
        assert results == ["", ""]
        assert sorted(
            record.message
            for record in caplog.records
            if record.levelno == logging.WARNING
            and record.name == "app.services.llm_client"
        ) == [
            "Auxiliary model call first_site returned empty content (finish_reason=length, reasoning_present=True)",
            "Auxiliary model call second_site returned empty content (finish_reason=unknown, reasoning_present=False)",
        ]
        caplog.clear()
        await client.chat_completion(messages, max_tokens=11)
        warnings = [record.message for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "spent the whole" in warnings[0]


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), 86400.1])
def test_auxiliary_deadline_rejects_values_outside_supported_bounds(value):
    with pytest.raises(ValueError, match="auxiliary_request_timeout_seconds"):
        Settings(_env_file=None, auxiliary_request_timeout_seconds=value)


def test_auxiliary_deadline_loads_from_environment(monkeypatch):
    monkeypatch.setenv("AUXILIARY_REQUEST_TIMEOUT_SECONDS", "12.5")
    assert Settings(_env_file=None).auxiliary_request_timeout_seconds == 12.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            httpx.HTTPStatusError(
                "credential=secret",
                request=httpx.Request("POST", "https://private.invalid/path"),
                response=httpx.Response(503),
            ),
            "provider returned HTTP 503",
        ),
        (httpx.ReadTimeout("credential=secret at https://private.invalid/path"), "provider request timed out"),
        (LLMError("credential=secret at https://private.invalid/path"), "failed (LLMError)"),
        (RuntimeError("credential=secret at https://private.invalid/path"), "failed (RuntimeError)"),
    ],
)
async def test_auxiliary_failure_preserves_only_allowlisted_diagnostics(error, expected):
    class FailingClient:
        async def chat_completion(self, *_args, **_kwargs):
            if isinstance(error, httpx.HTTPError):
                raise LLMError("credential=secret at https://private.invalid/path") from error
            raise error

    with pytest.raises(LLMError) as exc_info:
        await auxiliary_chat_completion(FailingClient(), "metadata_test", messages=[])

    assert expected in str(exc_info.value)
    assert "private.invalid" not in str(exc_info.value)
    assert "credential=secret" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_auxiliary_diagnostic_treats_unhashable_finish_reason_as_unknown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("app.services.llm_client.assert_url_safe", lambda _url: None)
    client = LLMClient(base_url="http://provider.example", model="aux")
    client._client = _FakeHTTP(
        {"role": "assistant", "content": ""}, finish_reason=["length"]
    )

    with caplog.at_level(logging.WARNING):
        result = await auxiliary_chat_completion(
            client, "malformed_finish_reason", messages=[]
        )

    assert result == ""
    diagnostic = next(
        record.message
        for record in caplog.records
        if record.name == "app.services.llm_client"
        and "Auxiliary model call malformed_finish_reason returned empty content"
        in record.message
    )
    assert "finish_reason=unknown" in diagnostic
    assert "length" not in diagnostic
